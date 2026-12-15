"""Offline test of the archive protocol with artificial paths, no SSH or hardware."""
from pathlib import Path
import fcntl
import hashlib
import io
import json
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
        for peer, local in [('192.168.1.3','192.168.1.1'), ('192.168.56.1','192.168.56.100')]:
            rows.append(f'29 1 0:1 / {client.MOUNT} rw - fuse.sshfs cat@{peer}:/home/cat/data rw\n')
            with self.subTest(peer=peer), patch.object(Path, 'read_text', return_value=rows[-1]), \
                    patch.object(client.subprocess, 'Popen') as popen, \
                    patch.object(client.Remote, 'read', return_value=dict(t='hello')):
                remote = client.Remote(client.mounted_peer())
                remote.close()
                command = popen.call_args.args[0]
                self.assertIn('BindAddress='+local, command)
                self.assertEqual(command[-1], 'cat@'+peer)
        with patch.object(Path, 'read_text', return_value=''.join(rows)):
            self.assertIsNone(client.mounted_peer())

    def test_conflict_kept_in_place(self):
        (self.file.parent / 'episode_000001.aborted.hdf5').touch()
        snap = server.op_snapshot({})
        archiver = client.Archiver(Mock(archive_root=self.root / 'archive'))
        self.addCleanup(archiver.log.close)
        self.assertEqual(archiver.eligible(snap)[0], [])
        response = server.op_delete(dict(entry=self.entry, files=snap['groups']['1'], sha={}))
        self.assertEqual(response['phase'], 'precheck')
        self.assertTrue(self.file.exists())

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
