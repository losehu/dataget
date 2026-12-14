"""Offline catalog tests. All HDF5 files and mount tables are synthetic."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import h5py

import library
import storage


class CatalogTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.raw = self.root / 'raw'
        self.raw.mkdir()
        self.path = self.root / 'manifest.json'

    def open(self):
        lib = library.Library(self.root)
        self.addCleanup(lib.close)
        return lib

    def episode(self, idx, kind='pending', issues=()):
        path = self.raw / ('episode_%06d.%s.hdf5' % (idx, kind))
        with h5py.File(path, 'x') as f:
            f.attrs.update(episode_id=idx, complete=(kind == 'pending'))
            f.create_dataset('action', shape=(3, 7))
        return SimpleNamespace(path=path, episode_id=idx, frames=3, quality={'issues': list(issues)})

    def test_total_survives_archive_and_restart(self):
        lib = self.open()
        for kind, keep in [('pending', True), ('aborted', True), ('pending', False)]:
            entry = lib.pending(self.episode(lib.reserve(), kind))
            lib.decide(entry, keep)
        counts = lib.counts()
        self.assertEqual((counts['accepted'], counts['retained_issues'], counts['collected']), (1, 1, 2))
        lib.cancel(lib.reserve(), 'test')
        lib.pending(self.episode(lib.reserve()))
        for path in self.raw.glob('*.hdf5'):
            if '.pending.' not in path.name:
                path.unlink()  # simulate already-verified archive removal
        lib._publish(lib._scan_recordings())
        self.assertEqual(lib.counts(), dict(accepted=0, retained_issues=0, collected=2,
                                            pending=1, discarded=1))
        lib.close()
        again = self.open()
        self.assertEqual(again.counts()['collected'], 2)
        self.assertEqual(again.data['next_id'], 6)

    def test_orphan_not_reassigned_or_reused(self):
        p = self.episode(999001, 'aborted').path
        self.episode(1)
        lib = self.open()
        self.assertEqual(lib.reserve(), 2)
        self.assertEqual(len(lib.data['episodes']), 1)
        self.assertTrue(p.is_file())
        self.assertFalse(lib.pending_entries())

    def test_external_edit_is_not_overwritten(self):
        lib = self.open()
        idx = lib.reserve()
        entry = lib.pending(self.episode(idx))
        self.path.write_text('{"external":true}')
        with self.assertRaises(RuntimeError):
            lib.decide(entry, True)
        self.assertTrue((self.root / entry['file']).exists())
        with self.assertRaises(RuntimeError):
            lib.reserve()
        self.assertEqual(json.loads(self.path.read_text()), {'external': True})

    def test_attributes_failure_and_partial_do_not_move(self):
        lib = self.open()
        partial = self.episode(lib.reserve(), 'partial')
        entry = lib.pending(partial)
        self.assertEqual(entry['status'], 'quarantined')
        with self.assertRaises(RuntimeError):
            lib.decide(entry, True)
        self.assertTrue(partial.path.exists())
        ep = self.episode(lib.reserve())
        entry = lib.pending(ep)
        with patch.object(library.h5py, 'File', side_effect=OSError('disk')):
            with self.assertRaises(OSError):
                lib.decide(entry, True)
        self.assertEqual(entry['status'], 'pending')
        self.assertTrue(ep.path.exists())
        self.assertEqual(lib.counts()['collected'], 0)
        with h5py.File(ep.path, 'r+') as f:
            f.attrs['episode_id'] = 9
        with self.assertRaises(RuntimeError):
            lib.decide(entry, True)

    def test_review_preserves_cat_metrics_and_arm_failures(self):
        lib = self.open()
        for checked in (True, False):
            with self.subTest(checked=checked):
                issue = 'ARM 队列溢出' if checked else '报告读取失败'
                ep = self.episode(lib.reserve(), issues=[issue])
                ep.quality.update(quality_checked=checked, dropped_control_samples=3,
                                  arm_dropped_control_samples=3)
                cat = dict(issues=['相机掉帧'], cameras={'front': 17}, quality_checked=True,
                           dropped_control_samples=3, arm_dropped_control_samples=1)
                with h5py.File(ep.path, 'r+') as f:
                    f.attrs.update(quality_checked=True, quality_json=json.dumps(cat))
                result = lib.decide(lib.pending(ep), True)
                path = self.root / result['file']
                q = result['quality']
                self.assertEqual(result['status'], 'retained_issues')
                self.assertEqual(q['issues'], ['相机掉帧', issue])
                self.assertEqual(q['dropped_control_samples'], 5)
                self.assertEqual(q['arm_dropped_control_samples'], 3)
                self.assertEqual(q['cameras'], cat['cameras'])
                self.assertEqual(json.loads(path.with_suffix('.quality.json').read_text()), q)
                if lib.log_path.exists():
                    lines = map(json.loads, lib.log_path.read_text().splitlines())
                    committed = [row for row in lines if row.get('id') == result['id']][-1]
                else:
                    committed = json.loads(self.path.read_text())['episodes'][-1]
                self.assertEqual(committed['quality'], q)
                with h5py.File(path, 'r') as f:
                    self.assertTrue(f.attrs['retained_with_issues'])
                    self.assertEqual(f.attrs['quality_checked'], checked)
                    self.assertEqual(json.loads(f.attrs['quality_json']), q)
                    self.assertEqual(library._review_quality(f.attrs, ep.quality), q)

    def test_catalog_commit_failure_preserves_review(self):
        lib = self.open()
        entry = lib.pending(self.episode(lib.reserve()))
        with patch.object(lib, '_persist', side_effect=OSError('fsync')):
            with self.assertRaises(OSError):
                lib.decide(entry, True)
        self.assertEqual(lib.counts()['collected'], 0)
        self.assertEqual(lib.pending_entries(), [entry])
        lib.decide(entry, True)
        self.assertEqual(lib.counts()['collected'], 1)

    def test_stale_journal_rejected(self):
        snapshot = dict(next_id=2, episodes=[dict(id=1, status='accepted', file='raw/episode_000001.hdf5')])
        self.path.write_text(json.dumps(snapshot))
        (self.root / 'manifest.jsonl').write_text('{"id":1,"status":"discarded"}\n')
        with self.assertRaises(RuntimeError):
            self.open()
        self.assertEqual(snapshot, json.loads(self.path.read_text()))

    def test_stacked_mount_rejected_in_both_orders(self):
        table = self.root / 'table'
        expected = '10 1 0:1 / /mnt/piper_cat rw - fuse.sshfs expected rw\n'
        other = '11 10 0:2 / /mnt/piper_cat rw - tmpfs other rw\n'
        with patch.object(storage, 'storage_source', return_value='expected'):
            table.write_text(expected)
            storage.require_nvidia_path('/mnt/piper_cat/raw', table)
            for data in (other + expected, expected + other):
                table.write_text(data)
                with self.assertRaises(RuntimeError):
                    storage.require_nvidia_path('/mnt/piper_cat/raw', table)


if __name__ == '__main__':
    unittest.main()
