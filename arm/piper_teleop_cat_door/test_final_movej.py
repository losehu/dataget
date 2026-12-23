"""Virtual time and fake buses only. No CAN, network or models required."""
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch
import numpy as np
import threading
import control as ctl


class FinalMoveJ(TestCase):
    def setUp(self):
        self.now = 100.
        self.target = ctl.startup_joint_target()
        self.duration = .8
        self.first_sample = self.switch = None
        self.modes = []
        self.residual = 1.991
        self.stuck = self.cancel = self.freeze = False
        self.excursion = lambda elapsed: None
        self.reader = NS(channel='netcan0', mode=None, vector=self.follower,
                         status=lambda: (bytes([1, 0, 1]), [True]*6))
        self.leader = NS(channel='can0', vector=lambda: (np.r_[self.target,0],self.stamps()),
                         status=self.reader.status)
        c = self.c = ctl.Controller.__new__(ctl.Controller)
        c.home_cfg = dict(ctl.HOME_PLAN_DEFAULTS, enabled=True, planner='standby', leader_speed_pct=15)
        c.cfg = dict(leader='can0', follower='netcan0', connection_profile='wifi',
                     max_joint_speed_deg_s=180., tracking_response_window_s=.12)
        c.follower, c.leader = self.reader, self.leader
        c.stop, c.command_lock, c.cameras = threading.Event(), threading.Lock(), None
        c.home_plan = NS(duration=self.duration, waypoints=np.array([self.pose(),self.target]),sample=self.sample)
        c.pause = self.pause

    def stamps(self):
        return np.full(4,self.now-.002)

    def pose(self):
        return self.target + np.radians([0,self.residual,1.885,0,0,0])

    def follower(self):
        q = self.pose()
        if self.switch is not None and not self.stuck:
            q = self.target + (q-self.target)*max(0., 1.-(self.now-self.switch)/.25)
        away = self.excursion(self.now-self.switch) if self.switch is not None else None
        if away is not None:
            q[1] = self.target[1] + np.radians(away)
        stamps = self.stamps()
        if self.freeze and self.now > 101.30:
            stamps[:] = 101.298
        return np.r_[q,0],stamps

    def pause(self, seconds):
        self.now += seconds

    def sample(self, elapsed):
        if self.first_sample is None:
            self.first_sample = self.now
        if self.cancel and elapsed >= self.duration:
            self.c.stop.set()
        return np.array([self.target if elapsed >= self.duration else self.pose()])

    def transmit(self, bus, cid, data):
        if bus is self.reader and cid == 0x151:
            self.modes.append(tuple(data))
            if not data[3] and self.switch is None:
                self.switch = self.now

    def exercise(self):
        with patch.object(ctl, 'time', NS(monotonic=lambda:self.now)), \
             patch.object(ctl, 'require_capture'), patch.object(ctl, 'transmit', self.transmit), \
             patch.object(ctl, 'command_joint_pose'):
            self.c.home_arms(self.reader,self.leader,NS(check=lambda:None))

    def test_corrects_observed_residual_only_after_endpoint_and_confirmation(self):
        self.exercise()
        self.assertGreaterEqual(self.switch-self.first_sample,self.duration+.12)
        self.assertGreaterEqual(self.now-self.switch,.5)
        self.assertEqual(self.modes[0][3],0xAD)
        self.assertTrue(all(m == (1,1,5,0,0,0,0,0) for m in self.modes[self.modes.index(ctl.FINAL_MOVEJ_MODE):]))

    def test_residual_observed_on_arm_can_finish_at_low_speed(self):
        self.residual = 2.61
        self.c.home_plan.waypoints[0] = self.pose()
        self.exercise()
        self.assertGreaterEqual(self.switch-self.first_sample, self.duration+.12)
        self.assertGreaterEqual(self.now-self.switch, .5)

    def test_too_far(self):
        self.residual = 2.76
        self.c.home_plan.waypoints[0] = self.pose()
        with self.assertRaisesRegex(RuntimeError,'切换条件'):
            self.exercise()
        self.assertIsNone(self.switch)

    def test_brief_rise_at_handoff_seen_on_arm_settles(self):
        self.residual = 2.666
        self.excursion = lambda t: 2.8*max(0., 1-(t-.02)/.3) if t >= .02 else None
        self.c.home_plan.waypoints[0] = self.pose()
        self.exercise()
        self.assertGreaterEqual(self.now-self.switch, .5)

    def test_large_or_lasting_excursion_after_handoff_still_stops(self):
        self.residual = 2.61
        self.c.home_plan.waypoints[0] = self.pose()
        for away, start, limit in ((3.6, .02, .1), (2.9, .02, 1.1), (2.9, 1.2, 1.3)):
            with self.subTest(away=away, start=start):
                self.now, self.switch, self.first_sample = 100., None, None
                self.excursion = lambda t: away if t >= start else 1. if start > 1 else None
                with self.assertRaisesRegex(RuntimeError, '末段 MOVE J 偏差.*超限（J2）'):
                    self.exercise()
                self.assertLess(self.now-self.switch, limit)

    def test_stall_after_handoff(self):
        self.stuck = True
        with self.assertRaisesRegex(RuntimeError,'5 秒无进展.*J2'):
            self.exercise()

    def test_cancel_before_handoff(self):
        self.cancel = True
        with self.assertRaisesRegex(RuntimeError,'已停止'):
            self.exercise()
        self.assertIsNone(self.switch)

    def test_frozen_feedback_cannot_authorize_handoff(self):
        self.freeze = True
        with self.assertRaisesRegex(RuntimeError,'过期'):
            self.exercise()
        self.assertIsNone(self.switch)

    def test_invalid_endpoint(self):
        self.c.home_plan.waypoints[-1,0] += .1
        with self.assertRaisesRegex(RuntimeError,'终点'):
            self.exercise()
        self.assertFalse(self.modes)
