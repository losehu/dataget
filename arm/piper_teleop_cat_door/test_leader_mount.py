"""Validate mount selection and the first homing frames without opening CAN."""
import json
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
import numpy as np
import control
from hardware import CanReader, FramesUnavailable


class MountTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cfg = dict(leader='can0', follower='netcan0',
                        adapter_serials={'can0': 'leader-id', 'netcan0': 'follower-id'})

    def setup_file(self, position, adapter='leader-id', filename='leader_mount.json'):
        (self.root / filename).write_text(json.dumps(
            dict(adapter_serial=adapter, position=position)))

    def test_defaults_and_pending_are_passive(self):
        self.assertEqual(control.read_leader_mount(self.root, self.cfg), 0)
        self.setup_file('right', filename='leader_mount.pending.json')
        self.assertEqual(control.read_leader_mount(self.root, self.cfg), 0)

    def test_selection(self):
        for name, code in (('right', 3), ('left', 2), ('upright', 1), ('inverted', 4)):
            self.setup_file(name)
            self.assertEqual(control.read_leader_mount(self.root, self.cfg), code)

    def test_bad_configuration_blocks_start(self):
        for value in (None, 3, True, 'up', '', 'RIGHT'):
            self.setup_file(value)
            with self.assertRaises(ValueError):
                control.read_leader_mount(self.root, self.cfg)
        self.setup_file('right', adapter='follower-id')
        with self.assertRaises(ValueError):
            control.read_leader_mount(self.root, self.cfg)
        self.setup_file('right')
        with self.assertRaises(ValueError):
            control.read_leader_mount(self.root, dict(self.cfg, follower='can0'))

    def test_homing_never_sets_installation(self):
        for mount in (0, 3):
            c = object.__new__(control.Controller)
            c.cfg, c.home_plan = self.cfg, None
            c.leader_mount = mount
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
        c.leader_mount = 3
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

    def test_no_mount_does_not_touch_either_arm(self):
        self.c.leader_mount = 0
        self.run_setup()
        self.c.send.assert_not_called()
        self.c.follower.status.assert_not_called()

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
        c.leader_mount, c.mount_check = 3, None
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

    def test_no_installation_keeps_original_start_sequence(self):
        c = self.c
        c.leader_mount = 0
        self.on_update = lambda: c.follower.frames.update({0x262:(bytes(5)+b'\x40\0\0',self.now)})
        with self.assertRaisesRegex(InterruptedError,'reached home'):
            self.prepare()
        self.assertEqual(self.sent(),[(False,0x150),(True,0x470),(False,0x470)])
        self.assertIsNone(c.mount_check)
        self.assertLess(self.now-10,.1)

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
