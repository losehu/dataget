"""Offline feed diagnostics with deterministic source and receipt times."""
import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import base_feed


class FeedTimingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        self.feed = base_feed.Feed(dict(
            status_path=folder / 'private' / 'status.json', shm_path=folder / 'shm',
            expected_hz=50, max_age_s=.3, source_command=['mock', 'PRIVATE_COMMAND']))
        self.addCleanup(self.feed.close)
        self.timing = self.feed.timing
        self.path = folder / 'private' / 'base-timing.jsonl'
        self.start = time.monotonic()

    def sample(self, source, arrival):
        return self.feed.accept(f'{100 + source},0.125,-0.123456,0', self.start + arrival)

    def rows(self):
        return [json.loads(line) for line in self.path.read_text().splitlines()]

    def test_healthy_feed_is_silent(self):
        for i in range(25):
            self.sample(i * .02, i * .02)
        self.timing.flush(self.start + .5)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.feed.shm.read()['counter'], 25)
        self.assertAlmostEqual(self.timing.warn, .06)

    def test_default_path_stays_in_status_directory(self):
        home = self.path.parent.parent
        with mock.patch.dict(os.environ, HOME=str(home)):
            feed = base_feed.Feed(dict(shm_path=home / 'default.shm'))
            self.addCleanup(feed.close)
            feed.accept('bad', self.start)
            feed.timing.flush(self.start)
            self.assertTrue((home / '.cache/piper-base-feed/base-timing.jsonl').exists())

    def test_delayed_delivery_between_polls(self):
        self.sample(0, 0)
        self.sample(.02, .36)
        self.sample(.04, .361)
        self.sample(.06, .362)
        self.timing.flush(self.start + .4)
        rows = {r['event']: r for r in self.rows()}
        self.assertEqual(set(rows), {'arrival_gap', 'latency', 'stale'})
        row = rows['arrival_gap']
        self.assertEqual(row['source_gap_ms'], 20)
        self.assertEqual(row['arrival_gap_ms'], 360)
        self.assertEqual(row['latency_ms'], 340)
        self.assertEqual(rows['latency']['count'], 3)
        self.assertEqual(rows['latency']['arrival_gap_ms'], 360)
        self.assertEqual(row['monotonic'], self.start + .36)
        self.assertIsNotNone(datetime.datetime.fromisoformat(row['time']).tzinfo)
        self.assertEqual(rows['stale']['limit_ms'], 300)
        self.assertEqual(rows['stale']['age_ms'], 360)
        self.assertAlmostEqual(self.feed.shm.read()['local_t'], self.start + .06)
        self.assertNotIn('-0.123456', self.path.read_text())

    def test_source_pause_and_blocked_read(self):
        self.sample(0, 0)
        self.timing.flush(self.start + .299)
        self.assertFalse(self.path.exists())
        self.timing.flush(self.start + .301)
        self.timing.flush(self.start + .5)
        self.assertEqual([r['event'] for r in self.rows()], ['stale'])
        self.sample(.6, .6)
        self.timing.flush(self.start + .61)
        self.assertCountEqual([r['event'] for r in self.rows()], ['stale', 'source_gap', 'arrival_gap'])
        self.assertEqual(self.rows()[-1]['latency_ms'], 0)

    def test_parse_errors_are_aggregated_and_reset_is_not_a_gap(self):
        self.sample(0, 0)
        for _ in range(30):
            self.feed.accept('PRIVATE_LINE', self.start + .01)
        self.feed.accept('101,nan,0,0', self.start + .02)
        self.sample(0, .03)
        self.sample(-90, .04)
        self.timing.flush(self.start + .05)
        counts = {r['event']: r['count'] for r in self.rows()}
        self.assertEqual(counts, dict(invalid_format=30, invalid_value=1, out_of_order=1, clock_reset=1))
        self.assertEqual(self.feed.rejected, 32)
        self.assertNotIn('PRIVATE', self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o077, 0)

    def test_reconnect_record_does_not_leak_command_or_error(self):
        def pump():
            if not self.feed.restarts:
                self.sample(0, 0)
                raise OSError('PRIVATE_ERROR')
            self.feed.accept('5000,0,0,0', time.monotonic())
            self.feed.stop.set()

        with mock.patch.object(self.feed, 'pump', pump), mock.patch.object(self.feed.stop, 'wait'):
            self.feed.run()
        self.assertEqual([r['event'] for r in self.rows()], ['reconnect', 'reconnected'])
        self.assertEqual(self.rows()[0]['last_arrival'], self.start)
        self.assertGreaterEqual(self.rows()[1]['reconnect_ms'], 0)
        self.assertNotIn('PRIVATE', self.path.read_text())
        self.assertEqual(self.feed.restarts, 1)

    def test_logging_error_does_not_interrupt_publication(self):
        self.path.mkdir()
        self.feed.accept('bad', self.start)
        self.timing.stop.set()
        self.timing.run()  # Final flush fails on the directory.
        self.sample(0, .02)
        self.assertEqual(self.feed.shm.read()['counter'], 1)
        self.assertEqual(self.feed.restarts, 0)

    def test_rotation_keeps_one_backup(self):
        self.timing.MAX_BYTES = 360
        for i in range(10):
            self.feed.accept('bad', self.start + i)
            self.timing.flush(self.start + i)
        paths = list(self.path.parent.glob('base-timing*'))
        self.assertCountEqual(paths, [self.path, self.path.with_suffix('.jsonl.1')])
        self.assertTrue(all(p.stat().st_size <= self.timing.MAX_BYTES for p in paths))
        self.assertEqual(self.rows()[-1]['monotonic'], self.start + 9)

    def test_overflow_does_not_fabricate_gaps(self):
        size = self.timing.pending.maxlen
        for i in range(size):
            self.sample(i * .02, i * .02)
        self.timing.flush(self.start + size * .02)
        self.assertFalse(self.path.exists())
        for i in range(size, 2 * size + 10):
            self.sample(i * .02, i * .02)
        self.timing.flush(self.start + (2 * size + 10) * .02)
        self.assertEqual([r['event'] for r in self.rows()], ['diagnostic_overflow'])
        self.assertEqual(self.rows()[0]['dropped'], 10)


if __name__ == '__main__':
    unittest.main()
