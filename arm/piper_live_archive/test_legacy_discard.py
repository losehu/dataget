"""Exercise old operator discards with real HDF5 files and three JPEG streams."""
import errno
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import h5py
import numpy as np

import test_video_episode
import video_archive as packer
import video_episode as codec


class LegacyDiscardTest(unittest.TestCase):
    def setUp(self):
        fixture = test_video_episode.VideoEpisodeTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.batch = fixture.source.resolve().parent / 'LubanCat_live_20261215_163543'
        (self.batch / 'discarded').mkdir(parents=True)
        self.source = fixture.source.rename(self.batch / 'discarded' / fixture.source.name)
        self.job = self.batch / '.hevc' / (self.source.stem + '.job')
        self.skipped = self.job.with_suffix('.skipped')
        self.manifest = self.batch / 'manifest.json'
        self.sums = self.batch / 'SHA256.json'
        quality = dict(operator_discarded=True, fatal_error=None,
                       issues=['操作员按 Backspace 作废本条', '上次保存中断，请核对文件后审查'])
        self.entry = dict(id=1, file='discarded/' + self.source.name, status='discarded',
                          frames=fixture.n, quality=quality)
        with h5py.File(self.source, 'r+') as f:
            del f.attrs['quality_checked']
            f.attrs.update(review_status='discarded', operator_discarded=True,
                           complete=False, diagnostic=False, quality_json=json.dumps(quality))

    def enqueue(self):
        self.sha = packer.digest(self.source)
        self.manifest.write_text(json.dumps(dict(live_archive=True, episodes=[self.entry])))
        self.sums.write_text(json.dumps({self.entry['file']: self.sha}))
        packer.enqueue(self.batch, self.entry, self.sha)

    def test_skip_is_durable_and_keeps_original_bytes(self):
        self.enqueue()
        before = {p: p.read_bytes() for p in (self.source, self.manifest, self.sums)}
        result = packer.pack(self.job)
        self.assertTrue(result['skip_reason'])
        receipt = packer.read(self.skipped)
        self.assertEqual(receipt['original_sha256'], self.sha)
        self.assertEqual(receipt['skip_reason'], result['skip_reason'])
        packer.enqueue(self.batch, self.entry, self.sha)
        self.assertEqual(list(self.job.parent.iterdir()), [self.skipped])
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)

    def assert_rejected(self):
        before = self.source.read_bytes()
        with self.assertRaises(ValueError):
            packer.pack(self.job)
        self.assertTrue(self.job.is_file())
        self.assertFalse(self.skipped.exists())
        self.assertFalse(self.job.with_suffix('.done').exists())
        self.assertEqual(self.source.read_bytes(), before)

    def test_changed_source_is_an_error(self):
        self.enqueue()
        with self.source.open('ab') as stream:
            stream.write(b'changed')
        self.assert_rejected()

    def test_changed_review_is_an_error(self):
        self.enqueue()
        self.manifest.write_text(json.dumps(dict(episodes=[dict(self.entry, status='pending')])))
        self.assert_rejected()

    def test_skip_receipt_cannot_mask_a_replaced_source(self):
        self.enqueue()
        packer.pack(self.job)
        with self.source.open('r+b') as stream:
            stream.write(b'X')
        with self.assertRaisesRegex(ValueError, 'stale skip receipt'):
            packer.enqueue(self.batch, self.entry, self.sha)

    def test_receipt_write_interruption_is_recoverable(self):
        self.enqueue()
        replace = Path.replace
        def interrupted(path, target):
            if path == self.job:
                raise OSError('interrupted')
            return replace(path, target)
        with patch.object(Path, 'replace', interrupted):
            with self.assertRaises(OSError):
                packer.pack(self.job)
        self.assertEqual(packer.read(self.job)['skip_code'], packer.SKIP_CODE)
        self.assertFalse(self.skipped.exists())
        packer.pack(self.job)
        self.assertEqual(packer.digest(self.source), self.sha)
        self.assertTrue(self.skipped.exists())

    def test_conflicting_recovery_file_is_not_removed(self):
        self.enqueue()
        pending = self.job.with_suffix('.building')
        pending.write_bytes(b'staged')
        self.assert_rejected()
        self.assertEqual(pending.read_bytes(), b'staged')

    def test_diagnostic_is_never_a_normal_skip(self):
        with h5py.File(self.source, 'r+') as f:
            f.attrs['diagnostic'] = True
        self.enqueue()
        self.assert_rejected()

    def test_external_link_is_not_skipped(self):
        with h5py.File(self.source, 'r+') as f:
            f['untrusted'] = h5py.ExternalLink('outside.hdf5', '/action')
        self.enqueue()
        self.assert_rejected()

    def test_manifest_quality_conflict_requires_review(self):
        self.entry['quality']['quality_checked'] = False
        self.enqueue()
        self.assert_rejected()

    def test_failed_quality_check_is_not_a_missing_legacy_flag(self):
        with h5py.File(self.source, 'r+') as f:
            f.attrs['quality_checked'] = False
        self.enqueue()
        self.assert_rejected()

    def test_fatal_error_is_not_a_normal_discard(self):
        self.entry['quality']['fatal_error'] = 'write failed'
        with h5py.File(self.source, 'r+') as f:
            f.attrs['quality_json'] = json.dumps(self.entry['quality'])
        self.enqueue()
        self.assert_rejected()

    def test_corrupt_jpeg_with_matching_file_digest_is_an_error(self):
        with h5py.File(self.source, 'r+') as f:
            f['observations/images/cam2'][-1] = np.array([0xff, 0xd8, 0x12], dtype='u1')
        self.enqueue()
        self.assert_rejected()

    def checked(self):
        self.entry['quality'].update(quality_checked=True, issues=['操作员按 Backspace 作废本条'])
        with h5py.File(self.source, 'r+') as f:
            f.attrs.update(quality_checked=True, quality_json=json.dumps(self.entry['quality']))
        self.enqueue()

    def test_checked_backspace_still_compresses(self):
        self.checked()
        packer.pack(self.job)
        self.assertTrue(self.job.with_suffix('.done').is_file())
        self.assertFalse(self.skipped.exists())
        with h5py.File(self.source, 'r') as f:
            self.assertEqual(f.attrs['review_status'], 'discarded')
            self.assertFalse(f.attrs['complete'])
            self.assertEqual(f['observations/images/cam0'].attrs['video_codec'], 'hevc')

    def worker(self, expected=0):
        state = self.batch.parent / 'state'
        argv = ['video_archive.py', '--root', str(self.batch.parent), '--state-dir', str(state)]
        now = [0]
        def sleep(seconds):
            now[0] += seconds
            self.assertLess(now[0], 40)
        with (patch.object(sys, 'argv', argv), patch.object(packer, 'lower_self'),
              patch.object(packer.os, 'sched_getaffinity', return_value=set(), create=True),
              patch.object(packer.time, 'monotonic', side_effect=lambda: now[0]),
              patch.object(packer.time, 'sleep', side_effect=sleep)):
            self.assertEqual(packer.main(), expected)
        return packer.read(state / 'hevc-status.json'), now[0]

    def test_restart_does_not_retry_or_count_a_skip_as_compression(self):
        self.enqueue()
        stats, _ = self.worker()
        self.assertEqual((stats['skipped'], stats['done'], stats['failed'], stats['error']),
                         (1, 0, 0, None))
        with patch.object(packer, 'pack') as pack:
            again, _ = self.worker()
            pack.assert_not_called()
        self.assertEqual(again['queued'], 0)
        self.assertIsNone(again['error'])

    def test_transient_busy_then_recovery(self):
        self.checked()
        encode = codec._encode
        calls = []
        def busy_once(*args):
            if not calls:
                calls.append(True)
                raise OSError(errno.EBUSY, 'encoder busy')
            return encode(*args)
        with patch.object(codec, '_encode', side_effect=busy_once):
            stats, elapsed = self.worker()
        self.assertGreaterEqual(elapsed, packer.RETRY_DELAYS[0])
        self.assertEqual((stats['done'], stats['failed'], stats['retrying'], stats['error']),
                         (1, 0, 0, None))
        self.assertTrue(self.job.with_suffix('.done').exists())

    def test_retries_are_bounded_and_preserve_original(self):
        self.checked()
        with patch.object(codec, '_encode', side_effect=BlockingIOError(errno.EAGAIN, 'busy')) as enc:
            stats, elapsed = self.worker(1)
        self.assertEqual(enc.call_count, 1 + len(packer.RETRY_DELAYS))
        self.assertGreaterEqual(elapsed, sum(packer.RETRY_DELAYS))
        self.assertEqual(stats['failed'], 1)
        self.assertIn('busy', stats['error'])
        self.assertEqual(packer.digest(self.source), self.sha)
        self.assertTrue(self.job.exists())

    def test_disk_failure_is_immediately_visible(self):
        self.checked()
        with patch.object(codec, '_encode', side_effect=OSError(errno.ENOSPC, 'disk full')) as enc:
            stats, elapsed = self.worker(1)
        enc.assert_called_once()
        self.assertEqual(elapsed, 0)
        self.assertIn('disk full', stats['error'])
        self.assertTrue(self.job.exists())
        self.assertEqual(packer.digest(self.source), self.sha)


if __name__ == '__main__':
    unittest.main()
