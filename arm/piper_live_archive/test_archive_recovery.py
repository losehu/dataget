"""Regression tests for retrying a move after a missing Cat deletion ACK."""
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import live_archive as live


class ArchiveRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        state = patch.object(live, 'STATE', root / 'state')
        state.start()
        self.addCleanup(state.stop)
        opts = SimpleNamespace(**dict(live.DEFAULTS, archive_root=root / 'archive',
                                      once=True, drain_when_parent_gone=False))
        self.client = live.Archiver(opts)
        self.addCleanup(self.client.log.close)
        self.client.verify_video = Mock(return_value='cat_hevc')
        self.batch = self.client.ensure_dest()
        self.video = 'raw/episode_001840.hdf5'
        self.sidecar = 'raw/episode_001840.quality.json'
        self.entry = dict(id=1840, file=self.video, status='accepted', frames=860)
        self.payloads = {self.video: b'camera data', self.sidecar: b'{"ok":1}'}
        self.files = {rel: [1, i, len(data), 1000000000, 2000000000]
                      for i, (rel, data) in enumerate(self.payloads.items())}
        self.sums = {rel: hashlib.sha256(data).hexdigest() for rel, data in self.payloads.items()}

    @staticmethod
    def session(payloads):
        peer = Mock(hello={})

        def send(*, rel, **kwargs):
            data = payloads[rel]
            peer.read_exact.return_value = data
            peer.read.side_effect = [dict(t='d', n=len(data)),
                                     dict(t='end', size=len(data), sha=hashlib.sha256(data).hexdigest())]

        peer.call.side_effect = send
        return peer

    def move(self, error=None):
        # Simulate a new SSH session each time. Cat requires fresh send hashes,
        # even when the on-disk files and the previous checksum list agree.
        self.peer = self.session(self.payloads)
        self.peer.rpc.side_effect = error
        self.peer.rpc.return_value = dict(t='deleted', id=1840, removed=list(self.files))
        self.client.move_episode(self.peer, '1840', self.entry, self.files, True)

    def check_copy(self, sidecar=None):
        for rel, payload in self.payloads.items():
            if sidecar is not None and rel == self.sidecar:
                payload = sidecar
            self.assertEqual((self.batch / rel).read_bytes(), payload)
        self.assertEqual(json.loads((self.batch / 'SHA256.json').read_text()), self.sums)
        self.assertEqual(json.loads((self.batch / 'manifest.json').read_text())['episodes'],
                         [self.entry])
        self.assertFalse(list(self.batch.rglob('*.copying')))

    def unconfirmed(self):
        self.move(live.RemoteError(dict(t='error', error='delete outcome unknown')))
        self.check_copy()
        self.assertEqual(self.client.status['unconfirmed'], [1840])
        self.assertEqual(self.client.status['moved'], 0)

    def test_retry_restores_missing_manifest_row_and_confirms_once(self):
        self.unconfirmed()
        # The old FileExistsError rollback dropped only the row on the first
        # retry. The verified files and their checksums were still present.
        self.client.rows.clear()
        self.client.write_meta()
        self.move()
        self.check_copy()
        self.assertEqual([c.kwargs['rel'] for c in self.peer.call.call_args_list], sorted(self.files))
        self.peer.rpc.assert_called_once_with(op='delete', entry=self.entry, files=self.files,
                                              sha=self.sums)
        self.assertEqual(self.client.verify_video.call_count, 2)
        status = self.client.status
        self.assertEqual((status['moved'], status['cat_hevc_verified']), (1, 1))
        self.assertEqual(status['bytes'], sum(map(len, self.payloads.values())))
        self.assertFalse(status['unconfirmed'])
        self.assertFalse(status['warning'])

    def test_same_size_conflicting_sidecar_does_not_replace_or_delete(self):
        self.unconfirmed()
        # A stale checksum list must not override the bytes actually on ARM.
        changed = b'{"ok":0}'
        (self.batch / self.sidecar).write_bytes(changed)
        with self.assertRaises(live.RemoteError):
            self.move()
        self.peer.rpc.assert_not_called()
        self.check_copy(sidecar=changed)
        self.assertEqual(self.client.status['moved'], 0)

    def test_restart_recovers_old_batch_and_preserves_other_rows(self):
        self.unconfirmed()
        other = dict(self.entry, id=1839, file='raw/episode_001839.hdf5')
        (self.batch / other['file']).write_bytes(b'old')
        self.client.rows.clear()
        self.client.record(other, {other['file']: hashlib.sha256(b'old').hexdigest()})
        self.client.status.pop('parent_pid')  # Initial upgrade from the old archiver.
        self.client.publish(force=True, state='stopped', peer='test-peer', moved=1)
        self.client.o.parent_pid = 700
        self.client = live.Archiver(self.client.o)
        self.addCleanup(self.client.log.close)
        self.client.verify_video = Mock(return_value='cat_hevc')
        self.client.resume_unconfirmed('different-peer')
        self.assertIsNone(self.client.dest)
        self.client.resume_unconfirmed('test-peer')
        self.assertEqual(self.client.dest, self.batch)
        self.move()
        self.assertEqual(self.client.rows, [other, self.entry])
        self.assertEqual(self.client.status['moved'], 2)
        self.assertFalse(self.client.status['unconfirmed'])
        self.assertEqual(json.loads((self.batch / 'SHA256.json').read_text())[other['file']],
                         hashlib.sha256(b'old').hexdigest())

    def test_retry_requires_current_remote_bytes_and_stable_local_copy(self):
        self.unconfirmed()
        self.payloads[self.sidecar] = b'{"ok":0}'
        with self.assertRaises(live.RemoteError):
            self.move()
        self.peer.rpc.assert_not_called()
        self.payloads[self.sidecar] = b'{"ok":1}'
        self.check_copy()
        def edit_during_verify(*_):
            (self.batch / self.sidecar).write_bytes(b'changed!')
            return 'cat_hevc'
        self.client.verify_video.side_effect = edit_during_verify
        with self.assertRaises(live.RemoteError):
            self.move()
        self.peer.rpc.assert_not_called()
        self.check_copy(sidecar=b'changed!')

    def test_partial_cat_deletion_never_confirms_a_smaller_file_set(self):
        self.unconfirmed()
        del self.files[self.sidecar]
        with self.assertRaises(live.RemoteError):
            self.move()
        self.peer.rpc.assert_not_called()
        self.check_copy()
        self.assertEqual(self.client.status['unconfirmed'], [1840])
        self.assertEqual(self.client.status['moved'], 0)

    def test_conflict_does_not_block_next_episode(self):
        self.unconfirmed()
        self.client.retry_after.clear()
        (self.batch / self.sidecar).write_bytes(b'{"ok":0}')
        next_video = 'raw/episode_001841.hdf5'
        peer = self.session({**self.payloads, next_video: b'next'})
        entries = {'1840': self.entry, '1841': dict(self.entry, id=1841, file=next_video)}
        groups = {'1840': self.files, '1841': {next_video: [1, 3, 4, 1000000000, 2000000000]}}
        deletions = []

        def rpc(*, op, **req):
            if peer.rpc.call_count > 6:
                raise KeyboardInterrupt  # Bound the test if a conflict enters a retry loop.
            if op == 'snapshot':
                return dict(entries=entries, groups=groups, recording=False, free=200, total=500)
            idx = req['entry']['id']
            deletions.append(idx)
            return dict(t='deleted', id=idx, removed=list(groups.pop(str(idx))))

        peer.rpc.side_effect = rpc
        with patch.object(live, 'mounted_peer', return_value=next(iter(live.LOCAL_FOR_PEER))), \
                patch.object(live, 'Remote', return_value=peer), \
                patch.object(live.time, 'sleep', side_effect=AssertionError('unexpected reconnect')):
            self.assertEqual(self.client.run(), 1)  # --once must still report the conflict.
        self.assertEqual(deletions, [1841])
        self.assertEqual((self.batch / next_video).read_bytes(), b'next')
        self.assertEqual(self.client.status['backlog_episodes'], 1)
        self.assertEqual(self.client.status['moved'], 1)

    def test_failed_reverification_keeps_previous_copy_and_index(self):
        self.unconfirmed()
        self.client.verify_video.side_effect = ValueError('decode failed')
        with self.assertRaises(live.RemoteError):
            self.move()
        self.peer.rpc.assert_not_called()
        self.check_copy()
        self.assertIn('1840', self.client.status['video_verify_errors'])
        self.assertEqual(self.client.status['unconfirmed'], [1840])

    def test_precheck_refusal_on_retry_does_not_roll_back_previous_copy(self):
        self.unconfirmed()
        with self.assertRaises(live.RemoteError):
            self.move(live.RemoteError(dict(t='error', phase='precheck', error='catalog changed')))
        self.check_copy()
        self.assertEqual(self.client.status['unconfirmed'], [1840])
        self.assertEqual(self.client.status['moved'], 0)


if __name__ == '__main__':
    unittest.main()
