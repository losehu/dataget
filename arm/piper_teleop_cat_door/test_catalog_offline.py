"""Offline catalog tests. All HDF5 files and mount tables are synthetic."""
import json
from pathlib import Path
import shutil
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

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

    def test_direct_link_snapshot_spaces_chunks_even_after_a_stall(self):
        for profile in ('ethernet', 'usb_rndis', 'wifi'):
            with self.subTest(profile=profile):
                self.check_pacing(profile)

    def check_pacing(self, profile):
        payload = b'a' * 32768 + b'b' * 32768 + b'tail'
        now = 0
        writes = []

        def advance(seconds):
            nonlocal now
            now += seconds

        def flush():
            if len(writes) == 1:
                advance(.2)  # SSHFS blocked much longer than a chunk interval

        temp = Mock()
        temp.write.side_effect = lambda block: writes.append((now, bytes(block)))
        temp.flush.side_effect = flush
        with patch.object(library, 'current_profile', return_value=profile), \
                patch.object(library, 'time', SimpleNamespace(sleep=advance)):
            library._write_payload(temp, Path(storage.MOUNT) / 'batch/manifest.json', payload)
        self.assertEqual([len(data) for _, data in writes], [32768, 32768, 4])
        self.assertEqual(b''.join(data for _, data in writes), payload)
        self.assertEqual(temp.flush.call_count, 3)
        interval = 32768 / (3_000_000 if profile == 'wifi' else 12_000_000)
        self.assertEqual(writes[0][0], 0)
        self.assertAlmostEqual(writes[1][0], .2 + interval)
        self.assertAlmostEqual(writes[2][0], .2 + 2 * interval)
        self.assertEqual(now, writes[-1][0])

    def test_only_large_direct_mount_snapshots_are_paced(self):
        root = Path(storage.MOUNT)
        for path, profile, size in (
            (root / 'manifest.json', 'ethernet', 32768),
            (root / 'manifest.json', 'unknown', 65536),
            (root / 'manifest.json', 'usb_rndis', 32768),
            (root / 'raw/episode_000001.quality.json', 'usb_rndis', 65536),
            (self.path, 'usb_rndis', 65536),
            (Path(storage.MOUNT + '_other/manifest.json'), 'usb_rndis', 65536),
        ):
            with self.subTest(path=path, profile=profile, size=size), \
                    patch.object(library, 'current_profile', return_value=profile), \
                    patch.object(library, 'time') as clock:
                temp = Mock()
                payload = b'x' * size
                library._write_payload(temp, path, payload)
                temp.write.assert_called_once_with(payload)
                temp.flush.assert_called_once()
                clock.sleep.assert_not_called()

    def test_interrupted_rndis_snapshot_is_private_and_retryable(self):
        original = json.dumps(dict(next_id=1, episodes=[], note='a' * 70000)).encode()
        self.path.write_bytes(original)
        lib = self.open()

        def interrupt(_):
            self.assertEqual(self.path.read_bytes(), original)
            partial, = self.root.glob('.catalog-*')
            self.assertEqual(partial.stat().st_size, 32768)
            raise OSError('interrupted')

        with patch.object(library, 'MOUNT', self.root), \
                patch.object(library, 'current_profile', return_value='usb_rndis'), \
                patch.object(library, 'time') as clock, \
                patch.object(library.os, 'fsync', wraps=library.os.fsync) as fsync:
            clock.sleep.side_effect = interrupt
            with self.assertRaisesRegex(OSError, 'interrupted'):
                lib.reserve()
            fsync.assert_not_called()
            self.assertEqual(self.path.read_bytes(), original)
            self.assertFalse(list(self.root.glob('.catalog-*')))
            self.assertEqual(lib.data['next_id'], 1)
            clock.sleep.side_effect = None
            self.assertEqual(lib.reserve(), 1)
            fsync.assert_called_once()
            self.assertEqual(json.loads(self.path.read_bytes()), lib.data)
            self.assertFalse(list(self.root.glob('.catalog-*')))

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
        counts = lib.counts()
        self.assertEqual(library.collected_today(counts), 2)
        del counts['collected_by_day'], counts['swing_by_day']
        self.assertEqual(counts, dict(accepted=0, retained_issues=0, collected=2,
                                      pending=1, discarded=1))
        lib.close()
        again = self.open()
        self.assertEqual(again.counts()['collected'], 2)
        self.assertEqual(library.collected_today(again.counts()), 2)
        self.assertEqual(again.data['next_id'], 6)

    def test_today_counts_only_retained_rows_reserved_today(self):
        lib = self.open()
        for kind, keep in [('pending', True), ('aborted', True), ('pending', False)]:
            lib.decide(lib.pending(self.episode(lib.reserve(), kind)), keep)
        lib.cancel(lib.reserve(), 'test')
        lib.pending(self.episode(lib.reserve()))  # awaiting review: not counted yet
        # Two rows from yesterday, one expressed in UTC, and one undated row.
        yesterday = library.datetime.date.today() - library.datetime.timedelta(days=1)
        old = library.datetime.datetime.combine(yesterday, library.datetime.time(9, 30)).astimezone()
        rows = [dict(lib.data['episodes'][0], id=90, created=old.isoformat()),
                dict(lib.data['episodes'][0], id=91, created=(old + library.datetime.timedelta(
                    hours=1)).astimezone(library.datetime.timezone.utc).isoformat()),
                {k: v for k, v in dict(lib.data['episodes'][0], id=92).items() if k != 'created'}]
        lib.data = dict(lib.data, episodes=lib.data['episodes'] + rows)
        lib._publish(lib._scan_recordings())
        counts = lib.counts()
        self.assertEqual(counts['collected'], 5)
        self.assertEqual(library.collected_today(counts), 2)
        self.assertEqual(library.collected_today(counts, yesterday), 2)
        # After midnight the same snapshot reads 0 without any new publish.
        tomorrow = library.datetime.date.today() + library.datetime.timedelta(days=1)
        self.assertEqual(library.collected_today(counts, tomorrow), 0)
        self.assertEqual(library.collected_today({}), 0)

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
        with patch.object(library, '_run_review', side_effect=OSError('disk')):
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
                # The index keeps the decision fields; the full report lives in
                # the sidecar and the HDF5 attrs checked above and below.
                self.assertEqual(committed['quality'], library._index_row(result)['quality'])
                self.assertNotIn('cameras', committed['quality'])
                self.assertEqual(committed['quality']['issues'], q['issues'])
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

    def wait(self, condition, timeout=5):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, 'timed out')
            time.sleep(.01)

    def test_write_behind_does_not_wait_for_disk(self):
        lib = library.Library(self.root, write_behind=True)
        self.addCleanup(lib.close)
        gate, real = threading.Event(), library._write_payload

        def slow(temp, path, payload):
            gate.wait(5)
            real(temp, path, payload)
        with patch.object(library, '_write_payload', slow):
            started = time.monotonic()
            idx = lib.reserve()
            entry = lib.pending(self.episode(idx))
            gate.set()  # let the review sidecar through; the index stays behind
            result = lib.decide(entry, True)
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(lib.counts()['collected'], 1)
            lib.flush()
        rows = json.loads(self.path.read_text())['episodes']
        self.assertEqual([(r['id'], r['status']) for r in rows], [(idx, result['status'])])
        self.assertFalse(list(self.root.glob('.catalog-*')))

    def test_write_behind_reserve_returns_while_disk_is_blocked(self):
        lib = library.Library(self.root, write_behind=True)
        self.addCleanup(lib.close)
        gate, real = threading.Event(), library._write_payload

        def blocked(temp, path, payload):
            gate.wait(5)
            real(temp, path, payload)
        with patch.object(library, '_write_payload', blocked):
            started = time.monotonic()
            ids = [lib.reserve() for _ in range(3)]
            self.assertLess(time.monotonic() - started, .5)
            gate.set()
            lib.flush()
        self.assertEqual([r['id'] for r in json.loads(self.path.read_text())['episodes']], ids)

    def test_write_behind_close_flushes_latest(self):
        lib = library.Library(self.root, write_behind=True)
        ids = [lib.reserve() for _ in range(5)]
        lib.cancel(ids[-1], 'test')
        lib.close()
        rows = json.loads(self.path.read_text())['episodes']
        self.assertEqual([r['id'] for r in rows], ids)
        self.assertEqual(rows[-1]['status'], 'cancelled')
        self.assertEqual(self.open().data['next_id'], ids[-1] + 1)

    def test_write_behind_failure_blocks_start_then_recovers(self):
        lib = library.Library(self.root, write_behind=True)
        self.addCleanup(lib.close)
        real, broken = lib._write_index, [True]

        def flaky(payload):
            if broken[0]:
                raise OSError('link down')
            real(payload)
        with patch.object(library, 'WRITER_RETRY', (.05,)), patch.object(lib, '_write_index', flaky):
            idx = lib.reserve()
            self.wait(lambda: lib.persist_error)
            with self.assertRaisesRegex(RuntimeError, 'link down'):
                lib.reserve()
            broken[0] = False
            self.wait(lambda: lib.persist_error is None)
        lib.flush()
        self.assertEqual([r['id'] for r in json.loads(self.path.read_text())['episodes']], [idx])
        self.assertEqual(lib.reserve(), idx + 1)

    def test_external_edit_still_refused_in_write_behind(self):
        lib = library.Library(self.root, write_behind=True)
        self.addCleanup(lib.close)
        lib.reserve()
        lib.flush()
        self.path.write_text('{"external":true}')
        with patch.object(library, 'WRITER_RETRY', (.05,)):
            lib.reserve()
            self.wait(lambda: lib.persist_error)
        self.assertIn('外部修改', lib.persist_error)
        self.assertEqual(json.loads(self.path.read_text()), {'external': True})

    def test_deleted_index_and_folders_are_recreated(self):
        lib = self.open()
        first = lib.reserve()
        self.path.unlink()
        shutil.rmtree(self.raw)
        second = lib.reserve()
        self.assertTrue(self.raw.is_dir() and (self.root / 'discarded').is_dir())
        rows = json.loads(self.path.read_text())['episodes']
        self.assertEqual([r['id'] for r in rows], [first, second])
        # A real replacement is still never overwritten.
        self.path.write_text('{"external":true}')
        with self.assertRaises(RuntimeError):
            lib.reserve()

    def test_old_full_index_is_slimmed_once_with_backup(self):
        full = dict(issues=['相机掉帧'], cameras={'front': 17}, quality_checked=True,
                    camera_pair_skew_ms=dict(max=40), warnings=[], dropped_control_samples=0)
        rows = [dict(id=1, status='accepted', file='raw/episode_000001.hdf5', frames=3, quality=full),
                dict(id=2, status='discarded', file='discarded/episode_000002.hdf5', frames=3,
                     quality=dict(full, operator_discarded=True)),
                dict(id=3, status='quarantined', file='', frames=0, quality=full)]
        original = json.dumps(dict(next_id=4, episodes=rows))
        self.path.write_text(original)
        lib = self.open()
        self.assertEqual(lib.data['episodes'][0]['quality'], full)  # memory stays complete
        saved = {r['id']: r for r in json.loads(self.path.read_text())['episodes']}
        self.assertEqual(saved[1]['quality'], dict(issues=['相机掉帧'], quality_checked=True))
        self.assertEqual(saved[2]['quality'], dict(issues=['相机掉帧'], quality_checked=True,
                                                   operator_discarded=True))
        self.assertEqual(saved[3]['quality'], full)  # unfinished rows keep everything
        backups = list(self.root.glob('manifest.json.full-*'))
        self.assertEqual([b.read_text() for b in backups], [original])
        lib.close()
        self.open().close()
        self.assertEqual(len(list(self.root.glob('manifest.json.full-*'))), 1)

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
