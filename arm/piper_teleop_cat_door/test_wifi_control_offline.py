"""Per-route control tests with deterministic clocks and a fake ACK channel."""
import tempfile
import time
from pathlib import Path
from control_timing import ControlTiming
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import wired_client as client
import wired_common as common
from link_timing import feedback_max_age, timing, WIRED_TIMING, WIFI_TIMING


class TimingTests(unittest.TestCase):
    def test_writer_recovers_from_transient_disk_error(self):
        failed = threading.Event()
        original = Path.open

        def flaky(path, *args, **kwargs):
            if path.name == 'timing.jsonl' and not failed.is_set():
                failed.set()
                raise OSError('simulated disk error')
            return original(path, *args, **kwargs)

        with tempfile.TemporaryDirectory() as root, patch.object(Path, 'open', flaky):
            path = Path(root)/'timing.jsonl'
            timing = ControlTiming(120, path)
            try:
                timing.begin(1., 1)
                timing.begin(2., 1)
                self.assertTrue(failed.wait(2))
                limit = time.monotonic() + 2
                while timing.pending and time.monotonic() < limit:
                    time.sleep(.01)
                self.assertIn('control_timing_delay', path.read_text())
            finally:
                timing.close()


class LinkTests(unittest.TestCase):
    def test_feedback_round_trip_and_size(self):
        rows = [[0x2a5+i, 'ef'*8, 123456.789012+i*.001] for i in range(common.FRAME_BATCH)]
        rows[0][1] = '00ab'
        packet = common.encode(dict(type='FRAMES', boot='a'*32, seq=10**9,
                                    tx_raw=123456.78, packed=common.pack_feedback(rows)), bytes(32))
        self.assertLess(len(packet), 1400)
        packed = common.decode(packet, bytes(32))['packed']
        self.assertEqual(common.unpack_feedback(packed), rows)
        for bad in ('', '!?', packed[:-4], packed+packed):
            with self.assertRaises(ValueError):
                common.unpack_feedback(bad)

    def test_only_remote_wifi_uses_relaxed_limits(self):
        for name in ('ethernet', 'usb_rndis', None):
            self.assertIs(timing(name), WIRED_TIMING)
            self.assertEqual(feedback_max_age('netcan0', name), .15)
        self.assertEqual(feedback_max_age('can0', 'wifi'), .15)
        self.assertEqual(feedback_max_age('netcan0', 'wifi'), .30)
        self.assertEqual(WIRED_TIMING['control_gap'], .1)
        self.assertEqual(WIRED_TIMING['peer_timeout'], .12)
        self.assertEqual(WIRED_TIMING['miss_budget'], 0)

    def test_raw_clock_bounds_and_recovery(self):
        for limits, window, good in ((WIRED_TIMING, .07, False), (WIFI_TIMING, .2, True)):
            recovery = client.FollowClockRecovery('token', 20., limits)
            self.assertAlmostEqual(recovery.deadline, 20. + window)
            clock = recovery.clock
            for i in range(3):
                start = 10. + .02*i
                clock.observe_pong(dict(raw_t0=start, raw_t1=start+2.005,
                                        raw_t2=start+2.005, t2=start+2.205), start+.01)
            self.assertEqual(clock.estimate(10.051)[1] <= limits['clock_uncertainty'], good)
            ttl = limits['clock_sample_ttl']
            if good:
                # Within the TTL the bound grows only by the drift budget. The
                # route cap ends the sample before the TTL on WiFi.
                self.assertAlmostEqual(clock.estimate(10.05 + ttl*.9)[1],
                                       .005 + ttl*.9*common.CLOCK_RELATIVE_DRIFT
                                       + common.CLOCK_MEASUREMENT_MARGIN)
                self.assertGreater(clock.estimate(10.05 + ttl*.9)[1], limits['clock_uncertainty'])
            self.assertEqual(clock.estimate(10.05 + ttl + .01)[1], float('inf'))

    def setUp(self):
        self.link = link = object.__new__(client.Link)
        link.pending = {}
        link.lock = threading.Lock()
        link.clock_recovery = None
        link.timing = WIFI_TIMING
        link.last_follow_ok = 99.9
        link.actor = (None, None, None, threading.Event())
        self.frames = [(i, bytes(8).hex()) for i in (0x155, 0x156, 0x157)]
        self.stop = link.actor[3]
        self.now = 100.
        clock = patch.object(client, 'time', NS(monotonic=lambda: self.now))
        clock.start()
        self.addCleanup(clock.stop)

    def rpc(self, reply, follow=True, frames=None):
        done = Mock()
        done.wait.return_value = reply is not None
        def send(kind, request, **fields):
            if reply:
                self.link.pending[request][1].update(reply)
            return self.now-.001, {}
        self.link.send = Mock(side_effect=send)
        self.done = done
        with patch.object(client.threading, 'Event', return_value=done), patch('builtins.print'):
            return self.link.rpc('CMD', follow=follow, frames=frames or self.frames)

    def test_wired_miss_stops_immediately(self):
        self.link.timing = WIRED_TIMING
        with self.assertRaisesRegex(RuntimeError, '40 ms'):
            self.rpc(None)
        self.assertTrue(self.stop.is_set())
        self.done.wait.assert_called_once_with(.04)
        self.assertFalse(self.link.pending)

    def test_wifi_drops_late_targets_without_replay_until_budget_expires(self):
        self.assertIsNone(self.rpc(None))
        self.done.wait.assert_called_once_with(.075)
        self.link.send.assert_called_once()
        self.assertIsNone(self.rpc(dict(ok=False, retry='stale_skip')))
        self.assertEqual(self.link.last_follow_ok, 99.9)
        self.assertFalse(self.stop.is_set())
        self.now = 100.14
        self.assertIsNone(self.rpc(None))
        self.assertAlmostEqual(self.done.wait.call_args.args[0], .010)
        self.now = 100.151
        with self.assertRaisesRegex(RuntimeError, '确认超时'):
            self.rpc(None)
        self.link.send.assert_not_called()
        self.assertTrue(self.stop.is_set())
        self.assertFalse(self.link.pending)

    def test_nonfollow_and_unconfirmed_first_target_cannot_skip(self):
        with self.assertRaises(RuntimeError):
            self.rpc(None, follow=False)
        self.stop.clear()
        self.link.last_follow_ok = float('-inf')
        self.rpc(dict(ok=True), frames=[(0x151, bytes(8).hex())])
        with self.assertRaises(RuntimeError):
            self.rpc(None)
        self.assertTrue(self.stop.is_set())

    def test_only_fresh_target_ack_renews_budget(self):
        self.assertIsNone(self.rpc(None))
        self.assertIsNotNone(self.link.follow_deadline)
        self.rpc(dict(ok=True))
        self.assertEqual(self.link.last_follow_ok, self.now)
        self.assertIsNone(self.link.follow_deadline)
        self.now += .1
        with self.assertRaisesRegex(RuntimeError, 'latched'):
            self.rpc(dict(ok=False, stop_reason='latched'))
        self.assertEqual(self.link.last_follow_ok, 100.)
        self.assertFalse(self.link.follow_miss('CMD', True, object(), 'ack_timeout'))

    def test_clock_fit_restarts_on_session_change(self):
        self.link.clock_recovery = object()
        self.stop.set()
        self.link.metadata = {}
        self.link.healthy = Mock(return_value=True)
        self.link.require_ready()
        self.assertEqual(self.link.clock.max_uncertainty, .008)
        self.assertEqual(self.link.clock.samples, [])
        self.link.rpc = Mock()
        self.link.begin_control(None, None, None, threading.Event())
        self.assertEqual(self.link.last_follow_ok, float('-inf'))


if __name__ == '__main__':
    unittest.main()
