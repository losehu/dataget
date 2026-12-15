"""Exercise review of a newly closed recording without a live SSHFS mount."""
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import DEFAULT, patch

import h5py

import library


TRUNCATED = ('Unable to synchronously open file (truncated file: eof = 21189382, '
             'sblock->base_addr = 0, stored_eof = 21195526)')


class ReviewRetryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lib = library.Library(self.root)
        self.addCleanup(self.lib.close)
        idx = self.lib.reserve()
        self.source = self.root / 'raw' / ('episode_%06d.pending.hdf5' % idx)
        self.source.parent.mkdir(exist_ok=True)
        self.target = self.source.with_name('episode_%06d.hdf5' % idx)
        with h5py.File(self.source, 'x') as f:
            f.attrs.update(episode_id=idx, complete=True)
            f.create_dataset('action', shape=(3, 7))
        self.entry = self.lib.pending(SimpleNamespace(
            episode_id=idx, path=self.source, frames=3, quality={'issues': []}))
        sleep = patch.object(library.time, 'sleep')
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def assertPending(self):
        self.assertTrue(self.source.is_file())
        self.assertFalse(self.target.exists())
        self.assertFalse(self.target.with_suffix('.quality.json').exists())
        self.assertEqual(self.lib.pending_entries(), [self.entry])
        self.assertEqual(self.entry['status'], 'pending')
        self.assertEqual(json.loads((self.root / 'manifest.json').read_bytes())['episodes'],
                         [self.entry])

    def test_stale_eof_then_success(self):
        with patch.object(h5py, 'File', wraps=h5py.File,
                          side_effect=[OSError(TRUNCATED), OSError(TRUNCATED), DEFAULT]):
            result = self.lib.decide(self.entry, True)
        self.assertEqual(result['status'], 'accepted')
        self.assertFalse(self.lib.pending_entries())
        self.assertFalse(self.source.exists())
        with h5py.File(self.target, 'r') as f:
            self.assertEqual(f.attrs['review_status'], 'accepted')
            self.assertEqual(len(f['action']), 3)

    def test_real_short_file_recovers_when_tail_becomes_visible(self):
        payload = self.source.read_bytes()
        self.source.write_bytes(payload[:-16])
        def reveal_tail(_):
            with self.source.open('ab') as f:
                f.write(payload[-16:])
        self.sleep.side_effect = reveal_tail
        result = self.lib.decide(self.entry, True)
        self.sleep.assert_called_once()
        self.assertEqual(result['status'], 'accepted')
        self.assertEqual(result['frames'], 3)

    def test_target_appearing_during_retry_is_preserved(self):
        self.sleep.side_effect = lambda _: self.target.write_bytes(b'previous')
        with patch.object(h5py, 'File', wraps=h5py.File, side_effect=[OSError(TRUNCATED), DEFAULT]):
            with self.assertRaises(FileExistsError):
                self.lib.decide(self.entry, True)
        self.assertEqual(self.target.read_bytes(), b'previous')
        self.assertEqual(self.entry['status'], 'pending')
        with h5py.File(self.source, 'r') as f:
            self.assertNotIn('review_status', f.attrs)

    def test_manifest_change_during_retry_cancels_review(self):
        index = self.root / 'manifest.json'
        self.sleep.side_effect = lambda _: index.write_text('{"external":true}')
        with patch.object(h5py, 'File', wraps=h5py.File, side_effect=[OSError(TRUNCATED), DEFAULT]):
            with self.assertRaisesRegex(RuntimeError, '外部修改'):
                self.lib.decide(self.entry, True)
        self.assertEqual(json.loads(index.read_text()), {'external':True})
        self.assertTrue(self.source.exists())
        self.assertFalse(self.target.exists())

    def test_persistent_truncation_has_bounded_retries(self):
        original = self.source.read_bytes()
        # Exhaustion raises StopIteration if a regression causes an unbounded loop.
        with patch.object(h5py, 'File', side_effect=[OSError(TRUNCATED) for _ in range(50)]) as op:
            with self.assertRaises((RuntimeError, OSError)):
                self.lib.decide(self.entry, True)
        self.assertGreater(op.call_count, 1)
        self.assertTrue(self.sleep.called)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertPending()

    def test_other_open_errors_are_not_retried(self):
        with patch.object(h5py, 'File', side_effect=OSError('I/O error')) as op:
            with self.assertRaises(OSError):
                self.lib.decide(self.entry, True)
        op.assert_called_once()
        self.assertPending()

    def test_write_failure_is_not_retried(self):
        with patch.object(h5py.AttributeManager, '__setitem__', side_effect=OSError(TRUNCATED)) as write:
            with self.assertRaises(OSError):
                self.lib.decide(self.entry, True)
        write.assert_called_once()
        self.assertPending()

    def test_close_failure_is_not_retried(self):
        real_open = h5py.File

        @contextmanager
        def fail_close(*args, **kwargs):
            with real_open(*args, **kwargs) as f:
                yield f
            raise OSError(TRUNCATED)

        with patch.object(h5py, 'File', side_effect=fail_close) as op:
            with self.assertRaises(OSError):
                self.lib.decide(self.entry, True)
        op.assert_called_once()
        self.assertPending()

    def test_replacement_during_retry_is_not_reviewed(self):
        replacement = self.root / 'other.hdf5'
        shutil.copyfile(self.source, replacement)
        self.sleep.side_effect = lambda _: replacement.replace(self.source)
        with patch.object(h5py, 'File', wraps=h5py.File, side_effect=[OSError(TRUNCATED), DEFAULT]):
            with self.assertRaises((RuntimeError, OSError)):
                self.lib.decide(self.entry, True)
        self.assertFalse(replacement.exists())
        with h5py.File(self.source, 'r') as f:
            self.assertNotIn('review_status', f.attrs)
        self.assertPending()


if __name__ == '__main__':
    unittest.main()
