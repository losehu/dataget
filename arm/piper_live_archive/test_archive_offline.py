"""Offline test of the archive protocol with artificial paths, no SSH or hardware."""
from pathlib import Path
import fcntl
import hashlib
import io
import json
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import live_archive as client

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'cat/piper_archive'))
import archive_serve as server


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.patch(server, 'ROOT', self.root)
        self.patch(server, '_catalog_cache', None)
        self.patch(client, 'STATE', self.root)
        self.patch(client, 'NETWORK', self.root / 'arm-network.json')
        self.patch(server, 'NETWORK', self.root / 'cat-network.json')
        self.entry = dict(id=1, status='accepted', file='raw/episode_000001.hdf5')
        self.file = self.root / self.entry['file']
        self.file.parent.mkdir()
        self.file.write_bytes(b'original')
        (self.root / 'manifest.json').write_text(json.dumps(dict(next_id=2, episodes=[self.entry])))

    def patch(self, obj, name, value):
        active = patch.object(obj, name, value)
        active.start()
        self.addCleanup(active.stop)

    def test_archive_ssh_follows_the_single_mounted_link(self):
        rows = []
        for peer, local in [('192.168.1.3','192.168.1.1'), ('192.168.56.1','192.168.56.100'),
                            ('192.168.57.2','192.168.57.1')]:
            rows.append(f'29 1 0:1 / {client.MOUNT} rw - fuse.sshfs cat@{peer}:/home/cat/data rw\n')
            with self.subTest(peer=peer), patch.object(Path, 'read_text', return_value=rows[-1]), \
                    patch.object(client.subprocess, 'Popen') as popen, \
                    patch.object(client.Remote, 'read', return_value=dict(t='hello')):
                remote = client.Remote(client.mounted_peer())
                self.assertEqual(remote.peer, peer)
                remote.close()
                command = popen.call_args.args[0]
                self.assertIn('BindAddress='+local, command)
                self.assertEqual(command[-1], 'cat@'+peer)
        with patch.object(Path, 'read_text', return_value=''.join(rows)):
            self.assertIsNone(client.mounted_peer())

    def test_archive_reconnects_when_both_routes_remain_available(self):
        opts = Mock(archive_root=self.root/'archive', once=False, drain_when_parent_gone=False, poll_s=1)
        archiver = client.Archiver(opts)
        self.addCleanup(archiver.log.close)
        old, new = '192.168.1.3', '192.168.57.2'
        peers = [Mock(peer=p, hello={}) for p in (old, new)]
        for remote in peers:
            remote.rpc.return_value = dict(recording=False, entries={}, groups={}, free=1, total=2)
        with patch.object(client, 'mounted_peer', side_effect=[old, old, new]), \
                patch.object(client, 'Remote', side_effect=peers) as connect, \
                patch.object(client.time, 'sleep', side_effect=[None, KeyboardInterrupt]), \
                patch.object(archiver, 'maintain_compressor'):
            self.assertEqual(archiver.run(), 0)
        self.assertEqual([call.args[0] for call in connect.call_args_list], [old, new])
        for remote in peers:
            remote.close.assert_called_once()
            remote.rpc.assert_called_once_with(op='snapshot')

    def test_stalled_transfer_notices_new_mount_and_preserves_source(self):
        archive = client.Archiver(Mock(archive_root=self.root/'archive', rate_mb_s=12,
                                       rate_recording_mb_s=0, quiet_s=5))
        self.addCleanup(archive.log.close)
        remote = object.__new__(client.Remote)
        remote.peer, remote.next_mount_check = '192.168.1.3', 0.
        remote.buf, remote.call, remote.rpc = b'', Mock(), Mock()
        files = {self.entry['file']:server.sig(self.file)}
        with patch.object(client, 'mounted_peer', return_value='192.168.57.2'), \
                self.assertRaises(client.MountChanged):
            archive.move_episode(remote, '1', self.entry, files, True)
        remote.rpc.assert_not_called()
        self.assertFalse(list(archive.dest.rglob('episode*')))
        self.assertEqual(self.file.read_bytes(), b'original')

    def ap80_pair(self):
        base = dict(wifi_ap80=True, paired_profiles=['ethernet', 'wifi'])
        client.NETWORK.write_text(json.dumps(dict(base, connection_profile='wifi',
                                                  local_ip='192.168.57.1', peer_ip='192.168.57.2')))
        server.NETWORK.write_text(json.dumps(dict(base, connection_profile='ethernet',
                                                  local_ip='192.168.1.3', peer_ip='192.168.1.1')))

    def test_wifi_limits_transfer_but_preserves_pauses_and_lower_limits(self):
        payload = self.file.read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        for index, (peer, fast, rate, recording, wifi_cap, expected) in enumerate((
                ('192.168.57.2', False, 12, 0, None, (3, 0)),
                ('192.168.57.2', False, 12, 9, None, (3, 3)),
                ('192.168.57.2', False, 2, 1, None, (2, 1)),
                ('192.168.57.2', True, 12, 0, None, (5, 0)),
                ('192.168.57.2', True, 12, 9, None, (5, 3)),
                ('192.168.57.2', True, 4, 1, None, (4, 1)),
                ('192.168.1.3', True, 12, 9, None, (12, 9)),
                ('192.168.56.1', True, 12, 0, None, (12, 0)),
                ('192.168.57.2', True, 12, 0, 5, (5, 0)),
                ('192.168.57.2', True, 12, 0, 10, (5, 0)),
                ('192.168.57.2', False, 12, 0, 5, (3, 0)),
                ('192.168.57.2', True, 4, 1, 5, (4, 1)),
                ('192.168.57.2', True, 12, 9, 2, (2, 2)),
                ('192.168.1.3', True, 12, 9, 5, (12, 9)),
                ('192.168.56.1', True, 12, 0, 5, (12, 0)))):
            with self.subTest(peer=peer, fast=fast, rate=rate, recording=recording, wifi_cap=wifi_cap):
                if fast:
                    self.ap80_pair()
                else:
                    client.NETWORK.unlink(missing_ok=True)
                    server.NETWORK.unlink(missing_ok=True)
                opts = Mock(archive_root=self.root/str(index), rate_mb_s=rate,
                            rate_recording_mb_s=recording, quiet_s=5)
                if wifi_cap is not None:
                    opts.wifi_rate_mb_s = wifi_cap
                archive = client.Archiver(opts)
                self.addCleanup(archive.log.close)
                remote = Mock(peer=peer)
                remote.read.side_effect = [dict(t='d', n=len(payload)),
                                           dict(t='end', size=len(payload), sha=digest)]
                remote.read_exact.return_value = payload
                self.assertEqual(archive.fetch(remote, self.entry['file'], server.sig(self.file)), digest)
                req = remote.call.call_args.kwargs
                expected_bytes = tuple(v*1e6 for v in expected)
                self.assertEqual((req['rate'], req['rate_recording']), expected_bytes)
                connection = f'{client.LOCAL_FOR_PEER[peer]} 34567 {peer} 22'
                with patch.dict(server.os.environ, SSH_CONNECTION=connection):
                    pacer = server.Pacer(req)
                    self.assertEqual((pacer.rate, pacer.rate_rec), expected_bytes)
                    if wifi_cap is None:  # Cat also enforces its own limits on uncapped requests.
                        raw = server.Pacer(dict(rate=rate*1e6, rate_recording=recording*1e6))
                        self.assertEqual((raw.rate, raw.rate_rec), expected_bytes)

    def test_invalid_wifi_limit_does_not_override_the_wired_rate(self):
        for value in (None, True, '5', 0, .09, float('nan'), float('inf')):
            with self.subTest(value=value):
                opts = Mock(rate_mb_s=12, rate_recording_mb_s=0, wifi_rate_mb_s=value)
                with self.assertRaisesRegex(ValueError, 'wifi_rate_mb_s'):
                    client.transfer_rates(opts, client.WIFI_PEER)
                self.assertEqual(client.transfer_rates(opts, '192.168.1.3'), (12, 0))

    def test_unverified_ap80_uses_ordinary_wifi_limits(self):
        for data in (b'{}', b'[]', b'{', b'\xff', b'{"wifi_ap80":true,"paired_profiles":"wifi"}',
                     b'{"wifi_ap80":true,"paired_profiles":["ethernet"]}',
                     b'{"wifi_ap80":true}'):
            with self.subTest(data=data):
                client.NETWORK.write_bytes(data)
                server.NETWORK.write_bytes(data)
                self.assertEqual(client.wifi_rate_mb_s(), 3)
                self.assertEqual(server.wifi_rate(), 3_000_000)
        for marker in (None, False, 1, 'true'):
            with self.subTest(marker=marker):
                self.ap80_pair()
                for path in (client.NETWORK, server.NETWORK):
                    cfg = json.loads(path.read_text())
                    cfg['wifi_ap80'] = marker
                    path.write_text(json.dumps(cfg))
                self.assertEqual(client.wifi_rate_mb_s(), 3)
                self.assertEqual(server.wifi_rate(), 3_000_000)

    def test_ap80_rechecks_both_pairings_on_each_file(self):
        self.ap80_pair()
        cfg = json.loads(client.NETWORK.read_text())
        self.assertEqual(client.wifi_rate_mb_s(), 5)
        for change in (dict(connection_profile='ethernet'), dict(local_ip='192.168.1.1'),
                       dict(peer_ip='192.168.1.3')):
            client.NETWORK.write_text(json.dumps(dict(cfg, **change)))
            self.assertEqual(client.wifi_rate_mb_s(), 3)
        self.ap80_pair()
        with patch.dict(server.os.environ, SSH_CONNECTION='192.168.57.1 34567 192.168.57.2 22'):
            req = dict(rate=client.wifi_rate_mb_s()*1e6, wifi_ap80=True)
            self.assertEqual(server.Pacer(req).rate, 5_000_000)
            server.NETWORK.unlink()
            self.assertEqual(server.Pacer(req).rate, 3_000_000)
            self.ap80_pair()
            client.NETWORK.unlink()
            self.assertEqual(server.Pacer(dict(rate=client.wifi_rate_mb_s()*1e6)).rate, 3_000_000)

    def test_conflict_kept_in_place(self):
        (self.file.parent / 'episode_000001.aborted.hdf5').touch()
        snap = server.op_snapshot({})
        archiver = client.Archiver(Mock(archive_root=self.root / 'archive'))
        self.addCleanup(archiver.log.close)
        self.assertEqual(archiver.eligible(snap)[0], [])
        response = server.op_delete(dict(entry=self.entry, files=snap['groups']['1'], sha={}))
        self.assertEqual(response['phase'], 'precheck')
        self.assertTrue(self.file.exists())

    def test_deleted_batch_folder_starts_a_fresh_batch(self):
        archiver = client.Archiver(Mock(archive_root=self.root / 'archive'))
        self.addCleanup(archiver.log.close)
        first = archiver.ensure_dest()
        archiver.rows = [dict(self.entry)]
        archiver.status['unconfirmed'] = [1]
        shutil.rmtree(first)
        second = archiver.ensure_dest()
        self.assertTrue(all((second / sub).is_dir() for sub in client.FOLDERS))
        self.assertEqual((archiver.rows, archiver.status['unconfirmed']), ([], []))
        archiver.record(dict(self.entry), {'raw/episode_000001.hdf5': '0' * 64})
        self.assertEqual(json.loads((second / 'manifest.json').read_text())['episodes'], [self.entry])
        # A plain reopen keeps the current batch.
        self.assertEqual(archiver.ensure_dest(), second)

    def test_replaced_batch_subfolder_is_refused_then_a_fresh_batch(self):
        archiver = client.Archiver(Mock(archive_root=self.root / 'archive'))
        self.addCleanup(archiver.log.close)
        first = archiver.ensure_dest()
        archiver.require_batch()
        archiver.status['unconfirmed'] = [1]
        # Same path, different directory: an in-flight copy must not publish into it.
        (first / 'raw').rename(first / 'raw.old')
        (first / 'raw').mkdir()
        stray = first / 'raw' / 'keep.bin'
        stray.write_bytes(b'x')
        self.assertFalse(archiver.same_batch())
        with self.assertRaises(FileNotFoundError):
            archiver.require_batch()
        archiver.rollback(self.entry, {'raw/keep.bin': '0' * 64})
        self.assertTrue(stray.exists())  # never touch a folder that is no longer ours
        second = archiver.ensure_dest()
        self.assertNotEqual(second, first)
        self.assertEqual(archiver.status['unconfirmed'], [])
        archiver.require_batch()

    def test_archive_server_recreates_missing_root(self):
        missing = self.root / 'gone'
        self.patch(server, 'ROOT', missing)
        empty = open('/dev/null', 'rb')
        self.addCleanup(empty.close)
        self.patch(server.sys, 'stdin', empty)
        replies = []
        self.patch(server, 'reply', replies.append)
        self.patch(server, 'lower_session', dict)
        server.main()
        self.assertTrue(missing.is_dir())
        self.assertEqual(replies[0]['t'], 'hello')

    def test_only_closed_stable_quarantine_releases_pause(self):
        self.patch(server, '_partials', {})
        clock = Mock(return_value=0)
        self.patch(server.time, 'monotonic', clock)
        part = self.file.parent / 'episode_000002.partial.hdf5'
        part.touch()
        self.assertTrue(server.recording())
        clock.return_value += server.QUARANTINE_IDLE_S
        self.assertTrue(server.recording())  # unknown file
        row = dict(id=2, file=str(part.relative_to(self.root)), status='quarantined')
        (self.root / 'manifest.json').write_text(json.dumps(dict(next_id=3, episodes=[self.entry, row])))
        with part.open('rb') as writer:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(server.recording())
        snap = server.op_snapshot({})
        self.assertFalse(snap['recording'])
        archiver = client.Archiver(Mock(archive_root=self.root / 'archive'))
        self.addCleanup(archiver.log.close)
        work, _ = archiver.eligible(snap)
        self.assertEqual(len(work), 1)
        self.assertEqual(server.op_delete(dict(entry=row, files=snap['groups']['2'], sha={}))['phase'],
                         'precheck')
        self.assertTrue(part.exists())
        part.write_bytes(b'new data')
        self.assertTrue(server.recording())
        clock.return_value += server.QUARANTINE_IDLE_S
        self.assertFalse(server.recording())
        (self.file.parent / 'episode_000003.partial.hdf5').touch()
        self.assertTrue(server.recording())

    def test_cache_detects_changed_index(self):
        before = server.manifest()
        self.assertIs(before, server.manifest())
        changed = dict(self.entry, status='pending')
        tmp = self.root / 'tmp'
        tmp.write_text(json.dumps(dict(next_id=2, episodes=[changed])))
        tmp.replace(self.root / 'manifest.json')
        self.assertEqual(server.manifest()[1]['status'], 'pending')
        log = self.root / 'manifest.jsonl'
        log.write_text(json.dumps(self.entry) + '\n')
        self.assertEqual(server.manifest()[1]['status'], 'accepted')
        log.write_text('{"_next_id": 1}\n')
        with self.assertRaises(ValueError):
            server.manifest()

    def test_delete_index_race_rechecks_review_and_never_unlinks(self):
        snap = server.op_snapshot({})
        files = snap['groups']['1']
        digest = hashlib.sha256(self.file.read_bytes()).hexdigest()
        self.patch(server, 'hashes', {(rel, tuple(sig)): digest for rel, sig in files.items()})
        req = dict(entry=self.entry, files=files, sha={rel: digest for rel in files})
        for outcome in (server.CatalogChanged(), {1: dict(self.entry, status='pending')}):
            with patch.object(server, '_read_manifest', side_effect=[server.CatalogChanged(), outcome]) as read:
                self.assertEqual(server.op_delete(req)['phase'], 'precheck')
                self.assertEqual(read.call_count, 2)
                self.assertTrue(self.file.exists())

    def test_snapshot_retries_a_racing_publication_once(self):
        with patch.object(server, '_version', side_effect=[1, None, 2, None, 2, None, 2, None]):
            self.assertEqual(server.manifest(), {1: self.entry})
            self.assertEqual(server._catalog_cache[0], (2, None))

    def test_pause_space_is_fresh(self):
        pacer = server.Pacer({})
        self.patch(server, 'free_bytes', Mock(side_effect=[1000, 0]))
        self.assertEqual(pacer.space(), {'free': 1000})
        self.assertEqual(pacer.space(), {})
        pacer.next_space = 0
        self.assertEqual(pacer.space(), {'free': 0})
        payload = self.file.read_bytes()
        archiver = client.Archiver(Mock(archive_root=self.root / 'archive', rate_mb_s=12,
                                      rate_recording_mb_s=0, quiet_s=5))
        self.addCleanup(archiver.log.close)
        peer = Mock(peer='192.168.56.1')
        digest = hashlib.sha256(payload).hexdigest()
        peer.read.side_effect = [dict(t='pause', free=500, recording=True),
                                 dict(t='d', n=len(payload), free=123),
                                 dict(t='end', size=len(payload), sha=digest)]
        peer.read_exact.return_value = payload
        self.assertEqual(archiver.fetch(peer, self.entry['file'], server.sig(self.file)), digest)
        self.assertEqual(archiver.status['cat_free'], 123)
        for head, state in ((dict(recording=True, following=True), 'paused_recording'),
                            (dict(recording=False, following=True), 'paused_follow'),
                            (dict(recording=False, following=False), 'paused_quiet')):
            (archiver.dest / self.entry['file']).unlink()
            peer.read.side_effect = [dict(t='pause', **head), dict(t='d', n=len(payload)),
                                     dict(t='end', size=len(payload), sha=digest)]
            with patch.object(archiver, 'publish') as publish:
                archiver.fetch(peer, self.entry['file'], server.sig(self.file))
            self.assertEqual(publish.call_args_list[0].kwargs['state'], state)
        self.assertLess(time.time() - archiver.status['free_updated'], 2)

    def test_closed_stderr(self):
        remote = object.__new__(client.Remote)
        remote.errors = self.root / 'error'
        remote.errors.write_text('transport error')
        remote.errlog = io.BytesIO()
        remote.errlog.close()
        self.assertEqual(remote.stderr_tail(), 'transport error')


if __name__ == '__main__':
    unittest.main()
