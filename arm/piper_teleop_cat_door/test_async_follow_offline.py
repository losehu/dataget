"""Host stream accounting and fail-closed deadlines. No hardware or sockets."""
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import numpy as np

import wired_client as w
from control import FollowSamples
from link_timing import WIFI_TIMING
from mit_assist import MitAssist, decode_mit


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.
        self.link = l = w.Link.__new__(w.Link)
        l.lock = threading.RLock()
        l.cfg = dict(connection_profile='wifi')
        l.metadata = dict(async_follow_v1=True, follow_mode_with_target=True)
        l.timing, l.operation, l.clock_recovery = WIFI_TIMING, 'op', None
        l.actor = (None, None, None, threading.Event())
        l.clock = NS(uncertainty=.0001)
        l.send = Mock(side_effect=lambda *a, **kw: (
            self.now, dict(target_offset=100., target_uncertainty=.0001)))
        l.rpc = Mock(side_effect=AssertionError('synchronous motion RPC'))
        changes = patch.object(w, 'time', NS(monotonic=lambda: self.now))
        changes.start()
        self.addCleanup(changes.stop)

    def submit(self):
        number = self.link.submit_target([(0x155, bytes(8))])
        return dict(target_seq=number, request=self.link.send.call_args.kwargs['request'],
                    operation='op', ok=True, sent=self.now+100.,
                    applied=[[number, self.now+100.]])

    def test_planning_uses_confirmed_elapsed_and_respects_reversal(self):
        stream = FollowSamples(np.zeros(7), 0.)
        cfg = dict(max_joint_speed_deg_s=100., max_gripper_speed_m_s=.1)
        stream.confirmed_at = 10.
        first = stream.plan(np.ones(7), cfg, 10.008, 0., .008)
        self.assertAlmostEqual(first[-1], .0008)
        stream.stage(1, dict(action=first), np.ones(6), None)
        self.assertAlmostEqual(stream.plan(-np.ones(7), cfg, 10.016, 0., .008)[-1], 0.)
        self.assertAlmostEqual(stream.plan(np.ones(7), cfg, 10.1, 0., .03)[-1], .003)

    def test_wired_and_legacy_do_not_negotiate(self):
        for profile in ('usb_rndis', 'ethernet'):
            self.link.cfg['connection_profile'] = profile
            self.assertFalse(self.link.start_async_follow())
        self.link.cfg['connection_profile'] = 'wifi'
        self.link.metadata.pop('async_follow_v1')
        self.assertFalse(self.link.start_async_follow())
        self.assertIsNone(self.link.stream)

    def test_no_receipts_exact_deadline_even_when_peer_is_alive(self):
        self.link.start_async_follow()
        for tick in range(30):
            self.now = 10 + tick / 120
            self.link.peer_seen = NS(value=self.now)
            self.submit()
            self.assertEqual(self.link.drain_targets(), [])
        self.now = 10.25
        with self.assertRaisesRegex(RuntimeError, '确认超时'):
            self.submit()
        self.assertEqual(self.link.send.call_count, 30)

    def test_delayed_receipt_older_operation_and_stale_skip_never_buy_time(self):
        self.link.start_async_follow()
        a = self.submit()
        self.now += .10
        b = self.submit()
        s = self.link.stream
        for bad in (dict(b, operation='old'), dict(b, request='unrelated'),
                    dict(b, ok=False, retry='stale_skip')):
            s.acknowledge(self.link, bad, 10.11)
        self.assertEqual(s.deadline, 10.25)
        s.acknowledge(self.link, a, 10.19)
        self.assertEqual(s.deadline, 10.25)
        self.assertEqual([r.seq for r in self.link.drain_targets()], [1])
        with self.assertRaisesRegex(RuntimeError, '确认超时'):
            s.acknowledge(self.link, b, 10.25)

    def test_bad_receipt_is_atomic(self):
        self.link.start_async_follow()
        a, b = self.submit(), self.submit()
        b['applied'] = [a['applied'][0], b['applied'][0]]  # same board time twice
        with self.assertRaisesRegex(RuntimeError, '顺序异常'):
            self.link.stream.acknowledge(self.link, b, 10.01)
        self.assertFalse(self.link.drain_targets())
        self.assertEqual(self.link.stream.confirmed, 0)

    def test_rejection_and_stop_cancel_future_targets(self):
        self.link.start_async_follow()
        a = dict(self.submit(), ok=False, stop_reason='CAN 总线错误帧')
        with self.assertRaisesRegex(RuntimeError, 'CAN 总线错误帧'):
            self.link.stream.acknowledge(self.link, a, 10.01)
        self.link.actor[3].set()
        with self.assertRaisesRegex(RuntimeError, '会话已结束'):
            self.submit()
        self.assertEqual(self.link.send.call_count, 1)

    def test_only_actual_writes_reach_telemetry_and_control_history(self):
        stream = FollowSamples(np.zeros(7), 0.)
        mit = NS(_confirm=Mock(), ramp=None, last={})
        confirmation = mit._confirm
        c = NS(mit=mit, tracking=Mock(), telemetry=Mock(), publish_sample=Mock())
        for seq in (1, 2, 3):
            mit.last['sent_tau'] = np.full(6, seq)
            sample = dict(action=np.full(7, seq), state=np.zeros(7), t=seq/120,
                          base_cmd_t=seq/120-.01)
            stream.stage(seq, sample, np.ones(6), mit)
        self.assertFalse(c.publish_sample.called)
        self.assertFalse(confirmation.called)
        stream.accept(c, [w.TargetReceipt(n, 100+n/120, n/120, 8., .1, 100., n == 1)
                          for n in (1, 3)])
        confirmation.assert_called_once_with()
        self.assertEqual(c.tracking.record.call_count, 2)
        self.assertFalse(stream.pending)
        for n, publish, tele in zip((1, 3), c.publish_sample.call_args_list,
                                     c.telemetry.add.call_args_list):
            self.assertEqual(publish.args[0]['cat_sent'], 100+n/120)
            self.assertEqual(publish.args[0]['base_cmd_t'], n/120-.01)
            self.assertTrue(np.all(tele.args[4] == n))

    def test_recovered_targets_are_recorded_but_never_become_follower_state(self):
        stream = FollowSamples(np.zeros(7), 0.)
        mit = NS(_confirm=Mock(), ramp=None, last={})
        confirmation = mit._confirm
        c = NS(mit=mit, tracking=Mock(), telemetry=Mock(), publish_sample=Mock())
        for seq in (1, 2, 3):
            mit.last['sent_tau'] = np.full(6, seq)
            stream.stage(seq, dict(action=np.full(7, seq), state=np.zeros(7), t=seq/120,
                                   target_backfilled=False), np.ones(6), mit)
        stream.accept(c, [w.TargetReceipt(1, 101., 1., 8., .1, 100., False),
                          w.TargetReceipt(2, 102., 2., 8., .1, 100., False, True)])
        # #2 was never written to CAN: recorded, but the follower is still at #1.
        self.assertEqual([call.args[0]['target_backfilled'] for call in c.publish_sample.call_args_list],
                         [False, True])
        self.assertEqual(c.publish_sample.call_args_list[1].args[0]['cat_sent'], 102.)
        self.assertTrue(np.all(stream.confirmed == 1))
        self.assertEqual(c.tracking.record.call_count, 1)
        self.assertEqual(c.telemetry.add.call_count, 1)
        confirmation.assert_called_once_with()  # only by the real write #1

    def test_missed_targets_and_reversal_preserve_position_and_torque_limits(self):
        c = dict(max_joint_speed_deg_s=100., max_gripper_speed_m_s=.1,
                 gripper_effort=500, mit_assist=dict(kp=4, kd=.4, gain_nm_per_deg=1.,
                 deadband_deg=0, max_torque_nm=2, slew_nm_per_s=10))
        mit, z = MitAssist(c), np.zeros(7)
        stream = FollowSamples(z, 0.)
        bus = NS(async_enabled=True, send_batch=Mock(return_value=True))
        confirm = mit._confirm = Mock()
        actual = []
        for tick in range(24):
            q = z.copy()
            q[:6] = -.05 if tick < 12 else .05
            desired = np.full(7, .03 if tick < 12 else -.03)
            desired[-1] = .04 if tick < 12 else 0
            ref = stream.constrain(desired, c, mit)
            pos = mit.command(bus, ref, q, tick/120, c, follow=True)
            torque = decode_mit(bus.send_batch.call_args.args[0][0][1])[4]
            actual.append((pos[0], pos[-1], torque))
            stream.stage(tick+1, dict(action=pos), np.ones(6), mit)
        span = np.ptp(np.asarray(actual), axis=0)
        self.assertLessEqual(span[0], np.radians(3)+25/65535)
        self.assertLessEqual(span[1], .003001)
        self.assertLessEqual(span[2], .3+32/4095)
        self.assertGreater(span[2], .2)
        confirm.assert_not_called()
