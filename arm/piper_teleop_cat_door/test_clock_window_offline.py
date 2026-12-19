"""Clock fit window (#1): longer WiFi sample life, unchanged command gate. No devices."""
import collections
import random
import threading
import unittest
from unittest.mock import patch

import wired_client as client
import wired_common as common
from link_timing import WIFI_TIMING, WIRED_TIMING


def simulate(rho, seed, ttl, quiet_until=1.0, end=4.6, cap=WIFI_TIMING['clock_uncertainty']):
    """Cat raw = 1000 + t*(1+rho). Low RTT until quiet_until, then only
    asymmetric 18-80 ms RTT PONGs that can never qualify as samples."""
    rng = random.Random(seed)
    clock = common.ClockMap(common.CLOCK_STABLE_SAMPLES, cap, ttl)
    cat = lambda t: 1000. + t*(1 + rho)
    pings = []
    t = 0.
    while t < end:
        if t < quiet_until:
            d1, d2 = rng.uniform(.0003, .003), rng.uniform(.0003, .003)
        else:
            d1, d2 = rng.uniform(.009, .040), rng.uniform(.009, .040)
        proc = rng.uniform(0, .0005)
        pings.append((t + d1 + proc + d2, (t, cat(t + d1), cat(t + d1 + proc), t + d1 + proc + d2)))
        t += .05
    pings.sort()
    return clock, cat, pings


class ClockWindowTests(unittest.TestCase):
    def test_route_ttls(self):
        self.assertEqual(WIRED_TIMING['clock_sample_ttl'], common.CLOCK_SAMPLE_TTL)
        self.assertEqual(WIFI_TIMING['clock_sample_ttl'], 5.)
        # The drift budget alone ends any realistic WiFi sample (RTT >= 1 ms)
        # within the TTL; the TTL only backstops near-zero RTT.
        life = lambda rtt: ((WIFI_TIMING['clock_uncertainty'] - rtt/2 - common.CLOCK_MEASUREMENT_MARGIN)
                            / common.CLOCK_RELATIVE_DRIFT)
        self.assertLess(life(.001), WIFI_TIMING['clock_sample_ttl'])
        self.assertLess(life(0.), WIFI_TIMING['clock_sample_ttl'] * 1.1)
        self.assertEqual(client.LinkClock.for_timing(WIFI_TIMING).sample_ttl, 5.)
        self.assertEqual(client.LinkClock.for_timing(WIRED_TIMING).sample_ttl, 1.)
        for bad in (0, -1, float('nan'), common.CLOCK_SAMPLE_TTL_MAX + 1):
            with self.assertRaises(ValueError):
                common.ClockMap(sample_ttl=bad)

    def test_bounds_hold_and_gate_unchanged_under_drift_and_high_rtt(self):
        limit, cap = WIFI_TIMING['command_age'], WIFI_TIMING['clock_uncertainty']
        budget = common.CLOCK_RELATIVE_DRIFT
        for rho in (-budget, -budget/3, 0., budget/2, budget):
            for seed in range(4):
                clock, cat, pings = simulate(rho, seed, WIFI_TIMING['clock_sample_ttl'])
                rng = random.Random(seed + 100)
                checked = accepted = 0
                index = 0
                last_finite = None
                t = .3
                while t < 4.6:
                    while index < len(pings) and pings[index][0] <= t:
                        clock.observe(*pings[index][1])
                        index += 1
                    offset, uncertainty = clock.estimate(t)
                    if uncertainty <= cap:
                        last_finite = t
                        truth = cat(t) - t
                        self.assertLessEqual(abs(offset - truth), uncertainty + 1e-9, (rho, seed, t))
                        # The Cat checks the packet at a random true age.
                        for true_age in (rng.uniform(0, .09), limit + uncertainty + .0002):
                            now = cat(t + true_age)
                            reason = common.age_rejection(now, t, offset, uncertainty, limit, cap)
                            checked += 1
                            if reason is None:
                                accepted += 1
                                self.assertLessEqual(true_age, limit + uncertainty + 1e-6)
                    else:
                        self.assertGreater(t, 1.0)
                    t += .01
                self.assertGreater(accepted, 0)
                self.assertGreater(checked, accepted)
                # A 2.4 s high-RTT stretch keeps the earlier fit (old TTL: 1 s).
                self.assertGreater(last_finite, 3.4, (rho, seed))
                # Drift, not the TTL, retires it before 1 + 5 s.
                self.assertEqual(clock.estimate(6.1)[1], float('inf'))

    def test_wired_keeps_one_second_ttl(self):
        clock, cat, pings = simulate(0., 1, WIRED_TIMING['clock_sample_ttl'],
                                     cap=WIRED_TIMING['clock_uncertainty'])
        for at, sample in pings:
            if at < 1.0:
                clock.observe(*sample)
        self.assertLessEqual(clock.estimate(1.0)[1], WIRED_TIMING['clock_uncertainty'])
        self.assertEqual(clock.estimate(2.01)[1], float('inf'))

    def test_inconsistent_group_fails_closed(self):
        clock = common.ClockMap(3, .008, 5.)
        for i in range(3):
            t = 10 + .05*i
            clock.observe(t, t + 2., t + 2., t + .002)
        self.assertLessEqual(clock.estimate(10.11)[1], .008)
        # Bounds of about 1 ms that cannot all contain one offset.
        clock.observe(10.15, 12.02, 12.02, 10.152)
        self.assertEqual(clock.estimate(10.16)[1], float('inf'))
        for i in range(4, 7):
            t = 10 + .05*i
            clock.observe(t, t + 2., t + 2., t + .002)
        self.assertLessEqual(clock.estimate(10.31)[1], .008)

    def test_sample_list_is_bounded(self):
        clock = common.ClockMap(3, .008, 5.)
        for i in range(1000):
            t = 10 + .004*i
            clock.observe(t, t + 2., t + 2., t + .001)
        self.assertEqual(len(clock.samples), common.CLOCK_MAX_SAMPLES)
        self.assertLessEqual(clock.estimate(14.)[1], .008)


class LivenessVersusTimelinessTests(unittest.TestCase):
    """PONG keeps the peer lease without a clock fit; timed traffic needs one."""
    def setUp(self):
        link = self.link = object.__new__(client.Link)
        link.cfg = {'connection_profile': 'wifi'}
        link.metadata = {'wifi_order_v1': True}
        link.timing = WIFI_TIMING
        link.remote_sequence = 3
        link.feedback_seq = dict.fromkeys(('HELLO', 'FRAMES', 'STATUS', 'PONG'), 3)
        link.can_progress = {}
        link.clock = client.LinkClock.for_timing(WIFI_TIMING)  # no fit at all
        link.clock_recovery = None
        link.boot, link.operation = 'boot', 'op'
        link.lock = threading.RLock()
        link.pending = {}
        link.stream = None
        link.wifi_pings = collections.deque(maxlen=32)

    def test_pong_accepted_and_timed_feedback_rejected_without_fit(self):
        link = self.link
        link.wifi_pings.append(('boot', 'op', 50., 70.))
        pong = dict(type='PONG', seq=4, tx_raw=900., clock_domain=common.RAW_CLOCK,
                    t0=50., t2=1.2, raw_t0=70., raw_t1=900., raw_t2=900.0001)
        self.assertEqual(link.clock.uncertainty, float('inf'))
        with patch.object(client, 'raw_time', return_value=70.03):
            self.assertTrue(link._accept_reply(pong, 50.03))
            self.assertFalse(link._accept_reply(dict(type='STATUS', seq=5, tx_raw=900.), 50.03))
            self.assertTrue(link._accept_reply(dict(type='STATUS', seq=6, tx_raw=900., latched=True), 50.03))
        self.assertFalse(link.healthy())

    def fit(self):
        for i in range(3):
            t = 69.9 + .01*i
            self.link.clock.observe(t, t + 2., t + 2., t + .002)
        self.assertLessEqual(self.link.clock.estimate(70.)[1], .002)

    def test_reply_age_is_explicit_and_not_widened_on_wifi(self):
        self.assertEqual(WIFI_TIMING['reply_age'], WIRED_TIMING['reply_age'])
        self.assertLessEqual(WIFI_TIMING['reply_age'], WIFI_TIMING['peer_lease'])
        self.fit()
        link = self.link
        seq = iter(range(5, 100))
        def status(age, **extra):
            return link._accept_reply(dict(type='STATUS', seq=next(seq), tx_raw=72. - age, **extra), 50.)
        with patch.object(client, 'raw_time', return_value=70.):
            self.assertTrue(status(.10))
            self.assertFalse(status(.13))
            self.assertTrue(status(5., latched=True))
            self.assertFalse(link._accept_reply(dict(type='FRAMES', seq=next(seq), tx_raw=71.87,
                                                     frames=[[0x2A5, '00', 1.]]), 50.))
            self.assertTrue(link._accept_reply(dict(type='FRAMES', seq=next(seq), tx_raw=71.9,
                                                    frames=[[0x2A5, '00', 1.]]), 50.))


if __name__ == '__main__':
    unittest.main()
