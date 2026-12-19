"""WiFi outage watchdog (#2): ride through short gaps, latch on long ones,
resume only through a fresh CLAIM. Fake clock, CAN and transport only."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import wired_common as common
import wired_node as node
from link_timing import WIFI_TIMING
from test_async_target_offline import Endpoint, MODE, target

TICK = 1/120


def stream(start, end, first, hb_every=3):
    """Fresh 120 Hz targets with a heartbeat every hb_every ticks."""
    batches, n, t = [], first, start
    while t < end - 1e-9:
        batch = [dict(type='HB')] if (n - first) % hb_every == 0 else []
        batches.append((round(t, 6), batch + [target(n)]))
        n += 1
        t += TICK
    return batches, n


def idle(start, end, step=.01):
    """The real select loop wakes up without datagrams during an outage."""
    out, t = [], start
    while t < end - 1e-9:
        out.append((round(t, 6), []))
        t += step
    return out


def outage(gap, tail=.3):
    head, n = stream(.01, .5, 1)
    resume, last = stream(.5 + gap, .5 + gap + tail, n)
    return head + idle(.5, .5 + gap) + resume, n, last


class WatchdogOutageTests(unittest.TestCase):
    def test_budgets_order(self):
        # A short gap must be strictly shorter than every deadline it crosses.
        self.assertLess(WIFI_TIMING['miss_budget'], WIFI_TIMING['peer_lease'])
        self.assertLessEqual(WIFI_TIMING['peer_lease'], WIFI_TIMING['control_lease'])

    def test_short_gap_rides_through(self):
        for gap in (.05, .15, .22):
            with self.subTest(gap=gap):
                batches, resume_at, last = outage(gap)
                e = Endpoint(batches)
                self.assertFalse(e.reason)
                # Only the orderly shutdown of the armed endpoint damps.
                self.assertEqual(e.stop.call_count, 1)
                self.assertEqual(e.applied, list(range(1, last)))

    def test_long_gap_latches_and_never_self_recovers(self):
        for gap in (.26, .5, 1.):
            with self.subTest(gap=gap):
                # Fresh targets and heartbeats for 1 s after the link returns.
                batches, resume_at, last = outage(gap, tail=1.)
                e = Endpoint(batches)
                self.assertIn('跟随目标', e.reason)
                self.assertTrue(e.stop.called)
                self.assertEqual(e.applied, list(range(1, resume_at)))
                # Nothing after the latch reached CAN: the init CMD, then
                # exactly one write per target accepted before the gap.
                self.assertEqual(len(e.writes), 1 + resume_at - 1)
                self.assertEqual(len(e.rows), resume_at - 1)
                late = [a for a in e.acks if a['target_seq'] >= resume_at]
                self.assertTrue(late)
                self.assertFalse(any(a['ok'] for a in late))

    def test_only_fresh_claim_resumes(self):
        batches, resume_at, last = outage(.4, tail=.2)
        n = last
        # Reusing the latched operation, or targets without a CLAIM, never move.
        batches.append((1.11, [dict(type='CLAIM'), dict(type='CMD', frames=MODE), target(n)]))
        batches.append((1.12, [dict(type='CLAIM', operation='new'),
                               dict(type='CMD', operation='new', frames=MODE),
                               dict(type='HB', operation='new'),
                               target(1, operation='new')]))
        follow = [(round(1.12 + i*TICK, 6), ([dict(type='HB', operation='new')] if i % 3 == 0 else [])
                   + [target(i + 1, operation='new')]) for i in range(1, 24)]
        e = Endpoint(batches + follow)
        self.assertEqual(e.applied[:resume_at - 1], list(range(1, resume_at)))
        self.assertNotIn(n, e.applied)
        self.assertEqual(e.applied[resume_at - 1:], list(range(1, 25)))
        self.assertFalse(e.reason)
        self.assertEqual(e.acks[-1]['operation'], 'new')


class IndependentGuardTests(unittest.TestCase):
    """The separate guard process latches on its own clock, without packets."""
    def setUp(self):
        self.now = 100.
        self.state = node.GuardState(node.mp.get_context('spawn'))
        self.state.armed.value = True
        self.recovery = node.FollowClockRecovery(WIFI_TIMING)
        clock = patch.object(node, 'time', SimpleNamespace(monotonic=lambda: self.now))
        raw = patch.object(node, 'raw_time', side_effect=lambda: self.now + 900.)
        for p in (clock, raw):
            p.start()
            self.addCleanup(p.stop)
        # As a successful CLAIM leaves it; a late HB never revives a lease.
        self.state.progress.value = self.now
        for name in ('peer', 'control', 'ui'):
            getattr(self.state, name + '_until').value = self.now + WIFI_TIMING[name + '_lease']
        self.renew()
        self.assertAlmostEqual(self.state.peer_until.value, 100. + WIFI_TIMING['peer_lease'] - .001)

    def renew(self):
        """One fresh HB plus one applied TARGET at self.now."""
        hb = dict(clock_domain=common.RAW_CLOCK, raw_sent=self.now + 900., raw_offset=0.,
                  uncertainty=.001, control_age=0., ui_age=0.)
        node.renew_wifi_heartbeat(self.state, self.recovery, hb, WIFI_TIMING)
        if not self.state.latched.value:
            self.state.target_until.value = self.now + WIFI_TIMING['miss_budget']

    def run_guard(self, until, step=.005, on_tick=None):
        stops = []
        def wait(period):
            self.now = round(self.now + period, 6)
            # The endpoint loop keeps reporting progress while select idles.
            self.state.progress.value = self.now
            if on_tick:
                on_tick(self.now)
            return self.now > until
        self.state.closed = SimpleNamespace(wait=wait)
        with patch.object(node, 'can_socket', return_value=Mock()), \
                patch.object(node, 'os', SimpleNamespace(getppid=lambda: 7)), \
                patch.object(node, 'damping_stop', side_effect=lambda bus: stops.append(self.now)), \
                patch.object(node, 'print'):
            node.guard_process(7, 'mock', self.state)
        return stops

    def test_gap_below_budget_never_damps(self):
        self.assertEqual(self.run_guard(100.24), [])
        self.renew()
        self.assertEqual(self.run_guard(100.48), [])
        self.assertFalse(self.state.latched.value)

    def test_gap_at_budget_damps_once_per_period_and_stays_latched(self):
        renewals = []
        def keep_renewing(now):
            # Fresh traffic returns right after the deadline. It may not unlatch.
            if now > 100.26:
                self.renew()
                renewals.append(now)
        stops = self.run_guard(100.8, on_tick=keep_renewing)
        self.assertAlmostEqual(stops[0], 100. + WIFI_TIMING['miss_budget'])
        self.assertTrue(renewals)
        self.assertTrue(self.state.latched.value)
        self.assertIn('跟随目标', self.state.stop_reason.value.decode())
        # Damping repeats while armed and latched, never faster than 50 ms.
        self.assertGreater(len(stops), 8)
        self.assertTrue(all(b - a >= .05 - 1e-9 for a, b in zip(stops, stops[1:])))

    def test_peer_lease_latches_without_heartbeat_even_with_targets(self):
        def targets_only(now):
            self.state.target_until.value = now + WIFI_TIMING['miss_budget']
        deadline = self.state.peer_until.value  # HB transit already deducted
        stops = self.run_guard(100.4, on_tick=targets_only)
        self.assertGreater(stops[0], deadline)
        self.assertLessEqual(stops[0], deadline + .006)
        self.assertEqual(self.state.stop_reason.value, b'Transport peer heartbeat expired')


if __name__ == '__main__':
    unittest.main()
