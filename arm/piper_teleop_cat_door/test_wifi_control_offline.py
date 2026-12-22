"""Per-route control tests with deterministic clocks and a fake ACK channel."""
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import wired_client as client
from link_timing import feedback_max_age, timing, WIRED_TIMING, WIFI_TIMING


class LinkTests(unittest.TestCase):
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
            # Only WiFi keeps a good sample beyond one second.
            self.assertEqual(clock.estimate(11.1)[1] <= limits['clock_uncertainty'], good)
            self.assertEqual(clock.estimate(20.1)[1], float('inf'))

    def test_congested_wifi_keeps_the_last_good_clock_sample(self):
        # Three quick exchanges, then only 40 ms round trips. The clocks drift
        # by 100 ppm, several times the measured rate.
        def offset(at):
            return 2. + 1e-4*at

        def exchange(clock, start, rtt, uplink):
            t1 = start + rtt*uplink
            remote = t1 + offset(t1)
            clock.observe_pong(dict(raw_t0=start, raw_t1=remote, raw_t2=remote, t2=remote), start+rtt)

        for limits, survives in ((WIRED_TIMING, False), (WIFI_TIMING, True)):
            clock = client.LinkClock(limits)
            for i in range(3):
                exchange(clock, .05*i, .002, .5)
            usable = []
            for i in range(3, 180):
                exchange(clock, .05*i, .040, .8)
                now = .05*i + .045
                estimate, bound = clock.estimate(now)
                usable.append(bound <= limits['clock_uncertainty'])
                if usable[-1]:
                    self.assertLessEqual(abs(estimate - offset(now)), bound)
            self.assertEqual(all(usable), survives)
            self.assertTrue(usable[0])
            self.assertEqual(clock.estimate(10.2)[1], float('inf'))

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
