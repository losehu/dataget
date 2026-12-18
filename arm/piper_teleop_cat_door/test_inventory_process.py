"""Offline inventory tests. No live catalog, SSH connection or hardware."""
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import library


class InventoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.raw = self.root / 'raw'
        self.raw.mkdir()
        self.stop = threading.Event()

    def scan(self):
        worker = library.InventoryWorker(self.root)
        try:
            return worker.read(self.stop)
        finally:
            worker.close()

    def test_child_only_returns_regular_files(self):
        expected = {self.raw / 'episode_000001.hdf5',
                    self.raw / 'episode_000002.pending.hdf5',
                    self.raw / 'episode_000003.partial.hdf5',
                    self.raw / 'episode_000004.aborted.hdf5',
                    self.root / 'discarded/episode_000005.hdf5'}
        (self.root / 'discarded').mkdir()
        for path in expected:
            path.touch()
        (self.raw / 'episode_000006.hdf5').symlink_to(next(iter(expected)))
        (self.raw / 'episode_000007.hdf5').mkdir()
        (self.raw / 'episode_000008.hdf5.copying').touch()
        os.mkfifo(self.raw / 'episode_000009.hdf5')
        with patch.object(library, '_inventory_files', side_effect=AssertionError('in-process scan')):
            self.assertEqual(self.scan(), expected)
        self.assertFalse((self.root / 'manifest.json').exists())

    def test_file_disappears_during_scan(self):
        keep = self.raw / 'episode_000001.hdf5'
        gone = self.raw / 'episode_000002.hdf5'
        keep.touch()
        gone.touch()
        real = os.lstat
        def check(path):
            if path == gone:
                raise FileNotFoundError()
            return real(path)
        with patch.object(library.os, 'lstat', side_effect=check):
            self.assertEqual(library._inventory_files(self.root), [['raw', keep.name]])

    def test_failure_does_not_publish_partial_counts(self):
        (self.root / 'discarded').touch()
        with self.assertRaises(RuntimeError):
            self.scan()
        (self.root / 'discarded').unlink()
        self.assertEqual(self.scan(), set())

    def test_timeout_and_cancellation_reap_scanner(self):
        helper = self.root / 'slow.py'
        helper.write_text('import time\ntime.sleep(10)\n')
        original, children = subprocess.Popen, []
        def launch(*a, **kw):
            children.append(original(*a, **kw))
            return children[-1]
        with patch.object(library, '__file__', str(helper)), \
                patch.object(library.subprocess, 'Popen', side_effect=launch), \
                patch.object(library, 'INVENTORY_TIMEOUT', .45):
            with self.assertRaises(TimeoutError):
                self.scan()
            self.stop.set()
            with self.assertRaises(InterruptedError):
                self.scan()
        self.assertTrue(all(p.poll() is not None for p in children))

    def test_slow_child_leaves_heartbeat_free(self):
        helper = self.root / 'slow.py'
        helper.write_text('import time\ntime.sleep(.78)\nprint(' + repr('{"files":[]}') + ')\n')
        ticks = []
        def beat():
            while not self.stop.wait(.02):
                ticks.append(time.monotonic())
        thread = threading.Thread(target=beat)
        thread.start()
        try:
            with patch.object(library, '__file__', str(helper)):
                start = time.monotonic()
                self.assertEqual(self.scan(), set())
                end = time.monotonic()
        finally:
            self.stop.set()
            thread.join()
        self.assertGreater(end - start, .7)
        self.assertGreater(len(ticks), 10)
        self.assertLess(max(b-a for a, b in zip([start]+ticks, ticks+[end])), .6)

    def test_same_pid_for_every_live_scan(self):
        lib = library.Library(self.root)
        self.addCleanup(lib.close)
        pid = lib._scanner.proc.pid
        with patch.object(library.subprocess, 'Popen', side_effect=AssertionError('live spawn')):
            for i in range(8):
                f = self.raw / ('episode_%06d.hdf5' % i)
                f.touch()
                self.assertIn(f, lib._scan_recordings())
                self.assertEqual(pid, lib._scanner.proc.pid)

    def test_dead_reader_recovers_and_close_is_final(self):
        worker = library.InventoryWorker(self.root)
        self.addCleanup(worker.close)
        old = worker.proc
        old.kill()
        old.wait(timeout=3)
        path = self.raw / 'episode_000001.hdf5'
        path.touch()
        self.assertEqual(worker.read(self.stop), {path})
        self.assertIsNot(old, worker.proc)
        self.assertTrue(old.stdout.closed and old.stdin.closed)
        worker.close()
        with self.assertRaises(InterruptedError):
            worker.read(self.stop)

    def test_large_response_does_not_truncate(self):
        helper = self.root / 'large.py'
        helper.write_text("""import sys,json
for line in sys.stdin:
    print(json.dumps(dict(files=[['raw',str(i)] for i in range(9000)])),flush=True)
""")
        with patch.object(library, '__file__', str(helper)):
            worker = library.InventoryWorker(self.root)
        self.addCleanup(worker.close)
        for _ in range(2):
            self.assertEqual(len(worker.read(self.stop)), 9000)

    def test_timed_out_reply_is_never_reused(self):
        helper = self.root / 'delayed.py'
        helper.write_text("""import sys,time,json
for i,_ in enumerate(sys.stdin):
    if i == 0: time.sleep(.2)
    print(json.dumps(dict(files=[['raw',str(i)]])),flush=True)
""")
        with patch.object(library, '__file__', str(helper)):
            worker = library.InventoryWorker(self.root)
        self.addCleanup(worker.close)
        with patch.object(library, 'INVENTORY_TIMEOUT', .05), self.assertRaises(TimeoutError):
            worker.read(self.stop)
        self.assertEqual(worker.read(self.stop), {self.raw / '1'})

    def test_late_result_cannot_undo_a_commit(self):
        lib = library.Library(self.root)
        self.addCleanup(lib.close)
        generation = lib._inventory_generation
        lib.reserve()
        before = lib._recording_files
        lib._publish({self.raw / 'episode_999999.hdf5'}, generation)
        self.assertIs(lib._recording_files, before)

    def test_refresh_retries_after_timeout(self):
        lib = Mock(_inventory_lock=threading.Lock(), _inventory_generation=1, _recording_files={'old'})
        lib._inventory_stop.wait.side_effect = [False, False, True]
        lib._inventory_stop.is_set.return_value = False
        lib._scan_recordings.side_effect = [TimeoutError(), {'new'}]
        library.Library._refresh_inventory(lib)
        lib._publish.assert_called_once_with({'new'}, 1)


if __name__ == '__main__':
    unittest.main()
