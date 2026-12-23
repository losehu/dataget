"""Validate fixed right-side mounting and homing without opening CAN."""
import threading
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import numpy as np
import control
from hardware import CanReader, FramesUnavailable


class MountTests(TestCase):
    def setUp(self):
        self.cfg = dict(leader='can0', follower='netcan0',
                        adapter_serials={'can0': 'leader-id', 'netcan0': 'follower-id'})

    def test_accepts_deployed_adapter_names(self):
        for channel in ('can0', 'can2', 'piper_leader'):
            control.validate_leader_binding(dict(self.cfg, leader=channel,
                adapter_serials={channel: 'local', 'netcan0': 'remote'}))

    def test_invalid_bindings_block_before_control_begins(self):
        for change in (dict(follower='can0'), dict(leader='netcan0'), dict(leader=''),
                       dict(adapter_serials=None), dict(adapter_serials={'can0': 'local'}),
                       dict(adapter_serials={'can0': ' ', 'netcan0': 'remote'}),
                       dict(adapter_serials={'can0': 'same', 'netcan0': 'same'})):
            with self.subTest(change=change), patch.object(control, 'get_link') as link:
                with self.assertRaisesRegex(ValueError, 'CAN'):
                    control.Controller(dict(self.cfg, **change), None, None, None)
                link.assert_not_called()

    def test_homing_never_sets_installation(self):
        c = object.__new__(control.Controller)
        c.cfg, c.home_plan = self.cfg, None
        c.leader, c.follower = Mock(), Mock()
        c.leader.vector.return_value = c.follower.vector.return_value = (np.zeros(7), np.zeros(4))
        c.send = Mock()
        c.pause = Mock(side_effect=InterruptedError)
        with patch.object(control, 'HomingFeedbackGuard'), self.assertRaises(InterruptedError):
            c.home_arms('remote', 'local', None)
        msgs = [call.args[1:] for call in c.send.call_args_list
                if call.args[0] is control.transmit and call.args[2] == 0x151]
        self.assertEqual(msgs, [('local', 0x151, [1,1,5,0,0,0,0,0]),
                                ('remote', 0x151, [1,1,5,0,0,0,0,0])])


class MountSequenceTests(TestCase):
    def setUp(self):
        c = self.c = object.__new__(control.Controller)
        c.cameras = Mock()
        c.send = Mock()
        c.follower = Mock(channel='netcan0')
        c.follower.status.return_value = (bytes(8), [False] * 6)
        self.probe = Mock()
        self.now = 10.
        clock = patch('time.monotonic', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.ids = [0x2a1, 0x2a5, 0x2a6, 0x2a7, 0x2a8] + list(range(0x261, 0x267))
        reader = c.leader = object.__new__(CanReader)
        reader.channel, reader.error, reader.lock = 'can0', None, threading.Lock()
        reader.frames = {i: (bytes(8), self.now-.01) for i in self.ids}
        self.withheld = lambda i, elapsed: False
        def advance(seconds):
            self.now += seconds
            for i in self.ids:
                if not self.withheld(i, self.now-10):
                    old, ts = reader.frames[i]
                    if i >= 0x2a1 or self.now-ts >= .05:
                        reader.frames[i] = (old, self.now)
        c.pause = advance

    def run_setup(self):
        self.c.prepare_leader_mount('local', self.probe)

    def test_only_one_setting_then_wait_for_all_driver_reports(self):
        self.withheld = lambda i, t: i in (0x261, 0x266) and .08 < t < .41
        self.run_setup()
        self.c.send.assert_called_once_with(control.transmit, 'local', 0x151, [1,1,0,0,0,3,0,0])
        self.assertGreater(self.now-10, .91)
        self.assertLess(self.now-10, 1.3)
        self.assertIn('0x261', self.c.mount_check['last_missing'])
        self.assertGreater(self.c.mount_check['max_gap_ms'], 300)

    def test_old_frames_and_stuck_driver_never_allow_homing(self):
        self.withheld = lambda i, t: i == 0x265
        with self.assertRaisesRegex(RuntimeError, '未启动回位'):
            self.run_setup()
        self.assertLess(self.now-10, 3.05)
        self.assertEqual(self.c.send.call_count, 1)
        with self.assertRaisesRegex(FramesUnavailable, '0x265'):
            self.c.leader.status()

    def test_unchanged_motion_timeout(self):
        self.run_setup()
        data, _ = self.c.leader.frames[0x264]
        self.c.leader.frames[0x264] = (data, self.now-.251)
        with self.assertRaisesRegex(FramesUnavailable, '0x264'):
            self.c.leader.status()

    def test_prepare_stops_before_home_if_feedback_never_returns(self):
        c = self.c
        c.stop, c.armed, c.heartbeat = threading.Event(), threading.Event(), Mock()
        c.home_cfg, c.cfg = {}, dict(leader='can0')
        c.follower.lock, c.follower.frames = threading.Lock(), {}
        c.follower.max_age = .15
        c.follower.get.side_effect = lambda ids, **kw: [(bytes(8), self.now)] * len(ids)
        c.home_arms = Mock()
        c.restore_leader_after_pose = Mock()
        self.withheld = lambda i, t: i == 0x266 and t > .08
        with patch.object(control, 'open_bus') as bus:
            with self.assertRaisesRegex(RuntimeError, '未启动回位'):
                c.prepare('remote', self.probe)
            local = bus.return_value.__enter__.return_value
            self.assertEqual(c.send.call_args.args, (control.transmit, local, 0x151, [1,1,0,0,0,3,0,0]))
        c.home_arms.assert_not_called()
        c.restore_leader_after_pose.assert_not_called()

    def test_enabled_or_faulted_leader_blocks_setting(self):
        for status in (0x40, 0x01):
            self.c.leader.frames[0x261] = (bytes(5) + bytes([status,0,0]), self.now)
            with self.assertRaisesRegex(RuntimeError, '使能|保护/故障'):
                self.run_setup()
        self.c.send.assert_not_called()

    def test_enabled_follower_blocks_setting(self):
        self.c.follower.status.return_value = (bytes(8), [True] * 6)
        with self.assertRaisesRegex(RuntimeError, '使能'):
            self.run_setup()
        self.c.send.assert_not_called()

    def test_does_not_ignore_stop_or_lost_heartbeat(self):
        self.probe.check.side_effect = [None, RuntimeError('lost heartbeat')]
        with self.assertRaisesRegex(RuntimeError, 'lost heartbeat'):
            self.run_setup()
        self.assertEqual(self.c.send.call_count, 1)
        self.probe.check.side_effect = None
        self.c.pause = Mock(side_effect=RuntimeError('启动已中止'))
        with self.assertRaisesRegex(RuntimeError, '启动已中止'):
            self.run_setup()

    def test_camera_startup_wait_is_bounded_and_specific(self):
        cold = control.CaptureNotReady('cold')
        with patch.object(control, 'require_capture', side_effect=[cold, None]):
            self.c.wait_startup_capture()
        with patch.object(control, 'require_capture', side_effect=RuntimeError('identity')) as check:
            with self.assertRaisesRegex(RuntimeError, 'identity'):
                self.c.wait_startup_capture()
            check.assert_called_once()
        with patch.object(control, 'require_capture', side_effect=cold):
            with self.assertRaises(control.CaptureNotReady):
                self.c.wait_startup_capture()
        self.assertLess(self.now-10, 1.6)
        self.c.send.assert_not_called()


class BeforeMountTests(TestCase):
    """Exercise the real preparation sequence with a simulated clock and two in-memory readers."""
    def setUp(self):
        self.now = 10.
        clock = patch('time.monotonic', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.ids = [0x2a1, 0x2a5, 0x2a6, 0x2a7, 0x2a8] + list(range(0x261, 0x267))
        self.probe = Mock()
        c = self.c = object.__new__(control.Controller)
        c.stop, c.armed, c.heartbeat = threading.Event(), threading.Event(), Mock()
        c.home_cfg, c.cfg = {}, dict(leader='can0')
        c.mount_check = None
        c.leader, c.follower = self.reader('can0'), self.reader('netcan0')
        c.cameras, c.send = Mock(), Mock()
        c.home_arms = Mock(side_effect=InterruptedError('reached home'))
        self.on_update = lambda: None
        c.pause = self.advance

    def reader(self, channel):
        reader = object.__new__(CanReader)
        reader.channel, reader.error, reader.lock = channel, None, threading.Lock()
        reader.frames = {i:(bytes(8), self.now) for i in self.ids}
        return reader

    def advance(self, seconds):
        self.now += seconds
        for reader in (self.c.follower, self.c.leader):
            for i in self.ids:
                reader.frames[i] = (bytes(8), self.now)
        self.on_update()

    def prepare(self):
        with patch.object(control, 'open_bus'):
            self.c.prepare('remote', self.probe)

    def sent(self):
        return [(args.args[1]=='remote', args.args[2]) for args in self.c.send.call_args_list]

    def test_waits_until_both_disabled_and_does_not_repeat_commands(self):
        c = self.c
        c.follower.frames[0x2a1] = (bytes([0,1])+bytes(6), self.now)
        def update():
            if self.now < 10.2:
                c.follower.frames[0x263] = (bytes(5)+b'\x40\0\0', self.now)
            if 10.1 < self.now < 10.38:
                c.leader.frames[0x265] = (bytes(5)+b'\x40\0\0', self.now)
                self.assertNotIn((False,0x151),self.sent())
        self.on_update = update
        with self.assertRaisesRegex(InterruptedError,'reached home'):
            self.prepare()
        self.assertEqual(self.sent(), [(False,0x150),(True,0x150),(True,0x470),(False,0x470),(False,0x151)])
        self.assertTrue(c.mount_check['follower_reset_sent'])
        self.assertEqual(c.mount_check['netcan0_enabled_seen'],[3])
        self.assertEqual(c.mount_check['can0_enabled_seen'],[5])
        self.assertGreaterEqual(c.mount_check['disabled_wait_ms'],350)
        c.home_arms.assert_called_once()

    def test_still_enabled_times_out_without_mount_or_home(self):
        c = self.c
        self.on_update = lambda: c.follower.frames.update({0x262:(bytes(5)+b'\x40\0\0', self.now)})
        with self.assertRaisesRegex(RuntimeError,'netcan0.*仍使能.*J2'):
            self.prepare()
        self.assertEqual(self.sent(), [(False,0x150),(True,0x470),(False,0x470)])
        self.assertFalse(c.mount_check['follower_reset_sent'])
        self.assertEqual(c.mount_check['disabled_wait_ms'],3000)
        self.assertEqual(c.mount_check['netcan0_enabled_seen'],[2])
        c.home_arms.assert_not_called()

    def test_no_mount_file_or_legacy_value_can_skip_right_side_setup(self):
        c = self.c
        for value in (0, 1, 2, 4):
            with self.subTest(value=value):
                c.cfg['leader_mount'] = value
                c.send.reset_mock()
                with self.assertRaisesRegex(InterruptedError,'reached home'):
                    self.prepare()
                self.assertEqual(self.sent(),[(False,0x150),(True,0x470),(False,0x470),(False,0x151)])
                self.assertEqual(c.send.call_args.args[-1], [1,1,0,0,0,3,0,0])
                self.assertEqual(c.mount_check['position'],3)
                self.assertGreaterEqual(c.mount_check['wait_ms'],500)

    def test_cancel_and_heartbeat_fail_before_mount(self):
        c = self.c
        def cancelled(seconds):
            if self.now-10 > .08:
                raise RuntimeError('启动已中止')
            self.advance(seconds)
        self.on_update = lambda: c.follower.frames.update({0x262:(bytes(5)+b'\x40\0\0',self.now)})
        c.pause = cancelled
        with self.assertRaisesRegex(RuntimeError,'启动已中止'):
            self.prepare()
        self.assertEqual(len(self.sent()),3)
        c.pause, c.send = self.advance, Mock()
        self.probe.check.side_effect = [None,None,None,RuntimeError('lost heartbeat')]
        with self.assertRaisesRegex(RuntimeError,'lost heartbeat'):
            self.prepare()
        self.assertEqual(len(self.sent()),3)
        c.home_arms.assert_not_called()

    def test_reenabled_during_mount_still_stops(self):
        def update():
            if (False,0x151) in self.sent():
                self.c.follower.frames[0x266] = (bytes(5)+b'\x40\0\0',self.now)
        self.on_update = update
        with self.assertRaisesRegex(RuntimeError,'netcan0.*仍使能.*J6'):
            self.prepare()
        self.assertEqual(self.sent().count((False,0x151)),1)
        self.c.home_arms.assert_not_called()

    def test_reports_queued_during_reset_or_role_ack_cannot_pass(self):
        for command in (0x150,0x470):
            with self.subTest(command=command):
                c = self.c
                c.send.reset_mock()
                self.on_update = lambda: None
                self.advance(0)
                c.follower.frames[0x2a1] = (bytes([0,1])+bytes(6),self.now)
                cutoff = None
                def ack(fn,bus,cid,payload):
                    nonlocal cutoff
                    if bus=='remote' and cid==command:
                        self.now += .05
                        cutoff = self.now
                c.send.side_effect = ack
                def update():
                    if cutoff:
                        # Fresh per max_age, but just before or equal to ACK.
                        c.follower.frames[0x266] = (bytes(8),cutoff)
                self.on_update = update
                with self.assertRaisesRegex(RuntimeError,'0x266'):
                    self.prepare()
                self.assertEqual(len(self.sent()), 2 if command==0x150 else 4)
                c.home_arms.assert_not_called()

    def test_fault_or_estop_while_other_arm_waits_fails_immediately(self):
        for cid, data in [(0x261,bytes(5)+b'\x01\0\0'),(0x2a1,bytes([0,1])+bytes(6))]:
            with self.subTest(cid=cid):
                c = self.c
                c.send.reset_mock()
                self.on_update = lambda: None
                self.advance(0)
                start = self.now
                def update():
                    c.follower.frames[0x262] = (bytes(5)+b'\x40\0\0',self.now)
                    if self.now-start > .13:
                        c.leader.frames[cid] = (data,self.now)
                self.on_update = update
                with self.assertRaisesRegex(RuntimeError,'can0 保护/故障'):
                    self.prepare()
                self.assertLess(self.now-start,.17)
                self.assertEqual(len(self.sent()),3)
                c.home_arms.assert_not_called()


class PoweredLeaderTests(TestCase):
    """The leader was left in drag mode by Esc: take it over without cutting its power."""
    def setUp(self):
        import struct
        self.now, self.log, self.sim = 10., [], dict(role='drag', on=True, status=0, silent=False, enable_works=True)
        clock = patch('time.monotonic', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.pose = np.radians([-60., 45., -30., 10., 20., 5.])
        c = self.c = object.__new__(control.Controller)
        c.stop, c.armed, c.heartbeat = threading.Event(), threading.Event(), Mock()
        c._reason_lock, c.error, c.episode, c.watchdog_code = threading.Lock(), None, None, Mock(value=0)
        c.command_lock = threading.RLock()
        c.home_cfg = dict(control.HOME_PLAN_DEFAULTS, enabled=True, planner='standby', leader_first=True)
        c.cfg = dict(leader='can0', follower='netcan0')
        c.leader, c.follower, c.cameras = self.reader('can0'), self.reader('netcan0'), Mock()
        c.leader.ifindex = 7
        c.owner = SimpleNamespace(leader_rest=7, spare_leader=True, episode_id=None, assert_live=lambda: None)
        c.leader_resting = threading.Event()
        c.leader_resting.set()
        c.home_arms = Mock(side_effect=InterruptedError('reached home'))
        c.pause = self.advance
        self.struct = struct
        self.on_send = lambda *a: None
        self.advance(0)

    def reader(self, channel):
        reader = object.__new__(CanReader)
        reader.channel, reader.error, reader.lock, reader.frames = channel, None, threading.Lock(), {}
        return reader

    def pack(self, q):
        q = np.rint(np.degrees(q)*1000).astype(int)
        return [self.struct.pack('>ii', *map(int, q[i:i+2])) for i in (0, 2, 4)]

    def advance(self, seconds):
        if self.c.stop.is_set():
            raise RuntimeError('启动已中止')
        self.now += seconds
        self.c.follower.frames.update({i: (bytes(8), self.now) for i in [0x2a1, *range(0x2a5, 0x2a9), *range(0x261, 0x267)]})
        s = self.sim
        if s['role'] == 'output' and not s['silent']:
            frames = self.c.leader.frames
            frames[0x2a1] = (bytes([1, s['status'], 1])+bytes(5), self.now)
            frames.update({0x2a5+i: (d, self.now) for i, d in enumerate(self.pack(self.pose))})
            frames[0x2a8] = (bytes(8), self.now)
            frames.update({i: (bytes(5)+bytes([0x40*s['on'], 0, 0]), self.now) for i in range(0x261, 0x267)})

    def transmit(self, bus, cid, data):
        self.log.append((bus == 'remote', cid, bytes(data)))
        if bus != 'remote':
            if cid == 0x470:
                self.sim['role'] = 'output' if data[0] == 0xFC else 'drag'
            elif cid == 0x150 and data[0] == 2:
                self.sim.update(on=False, status=0, silent=False)
            elif cid == 0x471 and self.sim['enable_works']:
                self.sim['on'] = True
        self.on_send(bus, cid, data)

    def prepare(self):
        with patch.object(control, 'open_bus') as bus, patch.object(control, 'transmit', self.transmit), \
             patch.object(control, 'require_capture'), \
             patch.object(control, 'command_joint_pose', lambda bus, q: self.log.append((bus == 'remote', 'pose', np.array(q)))):
            bus.return_value.__enter__.return_value = 'local'
            self.c.prepare('remote', Mock())

    def local(self):
        return [m[1] for m in self.log if not m[0]]

    def test_holds_measured_pose_first_and_never_resets(self):
        with self.assertRaisesRegex(InterruptedError, 'reached home'):
            self.prepare()
        self.assertEqual(self.local()[:4], [0x470, 0x151, 'pose', 0x471])
        self.assertNotIn(0x150, self.local())
        first = next(m for m in self.log if m[1] == 'pose')
        np.testing.assert_allclose(first[2], self.pose, atol=1e-4)
        self.assertEqual(next(m[2] for m in self.log if m[1] == 0x151), bytes([1,1,5,0,0,0,0,0]))
        self.assertIs(self.c.home_arms.call_args.kwargs['leader_held'], True)
        self.assertFalse(self.c.mount_check['leader_reset_sent'])
        self.assertLess(self.c.mount_check['leader_hold_ms'], 50)
        # It is driven now, so any stop includes it.
        self.assertEqual(self.c.stop_channels(), ('can0', 'netcan0'))
        self.assertEqual(self.c.owner.leader_rest, 0)

    def test_catches_leader_if_firmware_drops_power_at_role_change(self):
        self.on_send = lambda bus, cid, data: self.sim.update(on=False) if bus != 'remote' and cid == 0x470 else None
        with self.assertRaisesRegex(InterruptedError, 'reached home'):
            self.prepare()
        self.assertNotIn(0x150, self.local())
        self.assertTrue(self.sim['on'])
        self.assertEqual(set(self.c.mount_check['leader_drivers_before_hold'].values()), {False})

    def test_unhealthy_or_silent_leader_uses_full_reset(self):
        for change, note in ((dict(status=1), 'status_1_0'), (dict(silent=True), 'no_feedback')):
            with self.subTest(change=change):
                self.log.clear()
                self.sim.update(role='drag', on=True, status=0, silent=False)
                self.sim.update(change)
                self.c.leader.frames.clear()
                self.c.leader_resting.set()
                self.c.home_arms.reset_mock()
                with self.assertRaisesRegex(InterruptedError, 'reached home'):
                    self.prepare()
                self.assertEqual(self.local(), [0x470, 0x150, 0x470, 0x151])
                self.assertEqual(self.c.mount_check['leader_hold'], note)
                self.assertNotIn('leader_held', self.c.home_arms.call_args.kwargs)

    def test_unknown_history_or_other_home_mode_uses_full_reset(self):
        for case in ('unknown', 'mode'):
            with self.subTest(case=case):
                self.log.clear()
                self.sim.update(role='drag', on=True)
                self.c.leader.frames.clear()
                (self.c.leader_resting.clear if case == 'unknown' else self.c.leader_resting.set)()
                if case == 'mode':
                    self.c.home_cfg.update(leader_first=False)
                    self.c.plan_follower_home = Mock()
                with self.assertRaisesRegex(InterruptedError, 'reached home'):
                    self.prepare()
                self.assertEqual(self.local(), [0x150, 0x470, 0x151])

    def test_not_enabled_or_moving_away_stops(self):
        self.sim['enable_works'] = False
        self.on_send = lambda bus, cid, data: self.sim.update(on=False) if bus != 'remote' and cid == 0x470 else None
        with self.assertRaisesRegex(RuntimeError, '未确认保持'):
            self.prepare()
        self.c.home_arms.assert_not_called()
        self.log.clear()
        self.sim.update(role='drag', on=True)
        self.c.leader.frames.clear()
        self.c.leader_resting.set()
        def fall(bus, cid, data):
            if bus != 'remote' and cid == 0x471:
                self.sim['on'] = False
                self.pose[1] -= np.radians(6)
        self.on_send = fall
        with self.assertRaisesRegex(RuntimeError, '偏离原姿态'):
            self.prepare()
        self.c.home_arms.assert_not_called()

    def test_escape_before_takeover_leaves_leader_alone(self):
        def esc(bus, cid, data):
            if bus == 'remote' and cid == 0x470:
                self.c.stop_async('操作员停止')
        self.on_send = esc
        with self.assertRaisesRegex(RuntimeError, '中止'):
            self.prepare()
        self.assertEqual(self.local(), [])
        self.assertEqual(self.c.stop_channels(), ('netcan0',))

    def test_escape_or_camera_loss_during_takeover_stops_both(self):
        for reason in ('操作员停止', 'LubanCat 相机采集端异常：腕部相机（cam0）采集进程已退出'):
            with self.subTest(reason=reason):
                self.c.stop.clear()
                self.c.error = None
                self.sim.update(role='drag', on=True)
                self.c.leader.frames.clear()
                self.c.leader_resting.set()
                self.on_send = lambda bus, cid, data: (self.c.stop_async(reason)
                                                       if bus != 'remote' and cid == 0x470 else None)
                with self.assertRaisesRegex(RuntimeError, '中止'):
                    self.prepare()
                self.assertEqual(self.c.stop_channels(), ('can0', 'netcan0'))

    def test_only_operator_stop_spares_leader(self):
        c = self.c
        for armed, reason, spare, guard, expected in (
                (True, '操作员停止', True, 0, ('netcan0',)),
                (True, '操作员停止', False, 0, ('can0', 'netcan0')),   # e.g. recorder failure
                (True, '采集窗口关闭', True, 0, ('can0', 'netcan0')),
                (True, 'LubanCat 相机采集端异常：腕部相机（cam0，USB 7-1.1）采集进程已退出', False, 0, ('netcan0',)),
                (True, 'LubanCat 已锁停：记录失败: 腕部相机（cam0，USB 7-1.1）采集进程已退出', False, 0, ('netcan0',)),
                (True, '链路线程异常：从臂拒绝指令: CAN 总线错误帧', False, 0, ('can0', 'netcan0')),
                (True, 'LubanCat 本地采集状态未就绪', False, 0, ('can0', 'netcan0')),
                (True, 'LubanCat 相机采集端异常：腕部相机（cam0）采集进程已退出', False, 3, ('can0', 'netcan0')),
                (True, 'can0 CAN 错误帧', True, 0, ('can0', 'netcan0')),
                (True, '操作员停止', True, 2, ('can0', 'netcan0')),
                (False, '相机未就绪', False, 0, ('netcan0',))):          # nothing was sent
            with self.subTest(reason=reason, armed=armed, guard=guard):
                c.error, c.watchdog_code.value, c.owner.spare_leader = None, guard, spare
                c.stop.clear()
                c.leader_resting.set()
                (c.armed.set if armed else c.armed.clear)()
                c.stop_async(reason)
                c.stop_async('停止事件已触发，来源未报告')
                self.assertEqual(c.stop_channels(), expected)

    def test_watchdog_spares_only_resting_leader_after_a_stop(self):
        import hardware
        import os
        for stopped, resting, late, expected in ((True, True, False, ('netcan0',)), (True, False, False, ('can0', 'netcan0')),
                                                 (False, True, True, ('can0', 'netcan0'))):
            with self.subTest(stopped=stopped, resting=resting):
                armed, stop, flag = (threading.Event() for _ in range(3))
                closed = Mock()
                closed.wait.return_value = False
                armed.set()
                if stopped: stop.set()
                if resting: flag.set()
                beat = Mock(value=self.now-(1 if late else 0))
                sent = []
                with patch.object(hardware, 'emergency', side_effect=sent.append), patch.object(hardware.wifi_trace, 'notify'):
                    hardware.watchdog(os.getppid(), beat, Mock(value=self.now), armed, stop, closed,
                                      ('can0', 'netcan0'), None, Mock(value=0), None, flag)
                self.assertEqual({tuple(x) for x in sent}, {expected})


if __name__ == '__main__':
    import unittest
    unittest.main()
