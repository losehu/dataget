"""No sockets or robot commands. Drive the idle recovery worker and UI callbacks separately."""
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import device_recovery
import hardware
from device_recovery import DeviceRecovery
from operator_messages import explain
from wired_cameras import Cameras, CaptureNotReady


CFG = dict(cameras=[dict(name='cam0', role='wrist', usb_path='8-1.1'),
                    dict(name='cam1', role='top_left', usb_path='8-1.2'),
                    dict(name='cam2', role='top_right', usb_path='8-1.4')])


def device():
    d = Mock(closed=threading.Event(), errors={}, error=None)
    d.thread.is_alive.return_value = True
    return d


def frames(n):
    return {'cam%d' % i: {'number': n} for i in range(3)}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.
        self.tasks = []
        self.app = NS(cfg=CFG, closing=False, busy=False, config_pending=False,
                      switching_transport=False, switching_views=False, transport_failed=False,
                      diagnostic_seconds=0, control=None, episode=None, last_ep=None, io_action=None,
                      cameras=device(), leader=device(), follower=device(), cameras_ready=True,
                      transport_name='ethernet', log=Mock(), status=Mock(), start_button=Mock(),
                      camera_panes={'cam0': Mock()}, _clear_next_recording=Mock(), close=Mock(),
                      jobs=NS(submit=lambda f, done: self.tasks.append((f, done))))
        self.link = Mock()
        self.link.healthy.return_value = True
        self.recovery = DeviceRecovery()
        self.observe(self.app.cameras)
        self.lost = set()
        for p in (patch.object(hardware, 'reader_needs_reopen', side_effect=self.lost.__contains__),
                  patch('device_recovery.time.monotonic', side_effect=lambda: self.now)):
            p.start()
            self.addCleanup(p.stop)

    def observe(self, stream):
        self.assertFalse(self.recovery.observe(stream, frames(1), self.now))
        self.assertTrue(self.recovery.observe(stream, frames(2), self.now))

    def tick(self):
        self.recovery.poll(self.app, self.link, self.now)

    def finish(self):
        worker, done = self.tasks.pop()
        try:
            result = worker()
        except Exception as exc:
            done(None, exc)
        else:
            done(result, None)

    def test_replug_replaces_failed_stream_once_and_requires_all_new_frames(self):
        old = self.app.cameras
        old.errors['wired'] = '腕部相机（cam0，USB 8-1.1）未识别'
        self.recovery.observe(old, None, self.now)
        self.tick()
        self.tick()
        self.assertEqual(len(self.tasks), 1)
        self.app.camera_panes['cam0'].update_preview.assert_called_once_with(None)
        self.assertIn('腕部相机', self.app.status.set.call_args.args[0])
        new = device()
        with patch.object(hardware, 'Cameras', return_value=new):
            self.finish()
        old.close.assert_called_once()
        self.assertIs(self.app.cameras, new)
        self.assertFalse(self.recovery.observe(new, frames(1), self.now))
        self.assertFalse(self.recovery.observe(new, dict(frames(2), cam2={'number': 1}), self.now))
        self.tick()
        self.assertTrue(self.recovery.waiting)
        self.assertTrue(self.recovery.observe(new, frames(3), self.now))
        new.require_capture_ready.assert_called_once()
        self.app.cameras_ready = True
        self.tick()
        self.assertFalse(self.recovery.waiting)
        self.assertIn('未启动跟随', self.app.status.set.call_args.args[0])
        self.assertIsNone(self.app.control)

    def test_never_replace_while_busy_or_control_or_watchdog_alive(self):
        a = self.app
        a.cameras.errors['wired'] = 'EOF'
        for flag in ('busy', 'closing', 'config_pending', 'switching_views',
                     'switching_transport', 'diagnostic_seconds', 'transport_failed', 'io_action'):
            setattr(a, flag, True)
            self.tick()
            setattr(a, flag, False)
        a.control = Mock()
        self.tick()
        a.control.thread.is_alive.return_value = False
        self.tick()
        a.control.guard.is_alive.return_value = False
        a.episode = NS(done=threading.Event())
        self.tick()
        a.episode.done.set()
        self.tick()
        self.assertFalse(self.tasks)
        a.last_ep = a.episode
        self.tick()
        self.assertEqual(len(self.tasks), 1)

    def failed_registration(self):
        a = self.app
        a.episode = NS(done=threading.Event())
        a.episode.done.set()
        a.pending_error = a.episode
        return a

    def test_failed_registration_does_not_block_reconnect_and_is_repeated(self):
        """Ghn11, 12-22 and 12-23: the camera dropped while recording, five times."""
        a = self.failed_registration()
        a.cameras.errors['wired'] = '腕部相机（cam0，USB 1-1.2）采集进程已退出'
        a.cameras_ready = False
        self.recovery.observe(a.cameras, None, self.now)
        self.tick()
        self.assertEqual(len(self.tasks), 1)
        new = device()
        with patch.object(hardware, 'Cameras', return_value=new):
            self.finish()
        self.assertIs(a.pending_error, a.episode)          # not before the pictures are back
        self.observe(new)
        a.cameras_ready = True
        self.tick()
        self.assertTrue(self.recovery.restored)
        self.assertTrue(device_recovery.idle(a))           # homing is free already
        self.now += 1.1
        self.tick()
        self.tick()
        self.assertIsNone(a.pending_error)                 # tick() of the window repeats it once
        self.assertFalse(device_recovery.idle(a))
        a.last_ep = a.episode
        self.tick()
        self.assertEqual(self.recovery.register_tries, 0)

    def test_registration_is_repeated_a_few_times_only(self):
        a = self.failed_registration()
        repeated = 0
        for _ in range(60):
            self.now += 1
            self.recovery.last_frame_set = self.now
            self.tick()
            if a.pending_error is None:
                repeated += 1
                a.pending_error = a.episode                # it failed again
        self.assertEqual(repeated, device_recovery.REGISTER_TRIES)
        self.assertTrue(device_recovery.idle(a))
        self.link.healthy.return_value = False
        self.tick()
        self.assertFalse(self.recovery.restored)
        self.link.healthy.return_value = True
        self.tick()
        self.assertEqual(self.recovery.register_tries, 0)  # a new connection, new tries

    def test_camera_only_retries_after_link_return_and_backoff(self):
        a = self.app
        a.cameras.errors['wired'] = 'EOF'
        self.link.healthy.return_value = False
        self.tick()
        self.assertFalse(self.tasks)
        self.link.healthy.return_value = True
        self.tick()
        with patch.object(hardware, 'Cameras', side_effect=OSError('unplugged')):
            self.finish()
        self.tick()
        self.assertFalse(self.tasks)
        self.now += 1.1
        self.tick()
        self.assertEqual(len(self.tasks), 1)
        self.recovery.close_requested = True
        with patch.object(hardware, 'Cameras', return_value=device()):
            self.finish()
        self.app.close.assert_called_once()

    def test_silent_socket_reopens_but_missed_thumbnail_does_not(self):
        self.now += .4
        self.recovery.observe(self.app.cameras, None, self.now)
        self.tick()
        self.assertFalse(self.tasks)
        self.now += 3
        self.tick()
        self.assertEqual(len(self.tasks), 1)

    def test_preview_only_retry_preserves_capture_and_checks_new_frames(self):
        stream = self.app.cameras
        stream.split_preview = True
        stream.preview_generation = 1
        self.now += 10
        self.tick()
        self.assertFalse(self.tasks)
        self.assertFalse(self.recovery.waiting)
        self.assertFalse(self.recovery.observe(stream, frames(50), self.now))
        self.assertFalse(self.recovery.observe(stream, frames(50), self.now))
        self.assertTrue(self.recovery.observe(stream, frames(51), self.now))
        stream.errors['recording_connection'] = 'EOF'
        self.tick()
        self.assertEqual(len(self.tasks), 1)

    def test_arm_side_wire_needs_new_feedback_without_resetting_adapter(self):
        self.app.follower.status_frames.side_effect = hardware.FramesUnavailable('missing')
        self.tick()
        self.assertEqual(self.recovery.waiting, {'feedback'})
        self.assertIn('从臂反馈', self.app.status.set.call_args.args[0])
        self.app.follower.status_frames.side_effect = None
        self.tick()
        self.assertFalse(self.recovery.waiting)
        self.assertFalse(self.tasks)
        self.app.follower.close.assert_not_called()

    def test_can_retry_keeps_old_on_failure_and_never_issues_commands(self):
        a = self.app
        before = a.leader
        self.lost.add(before)
        self.tick()
        with patch.object(hardware, 'reopen_reader', side_effect=OSError('gone')):
            self.finish()
        self.assertIs(before, a.leader)
        before.close.assert_not_called()
        self.now += 1.5
        self.tick()
        replacement = device()
        with patch.object(hardware, 'reopen_reader', return_value=replacement):
            self.finish()
        self.tick()
        self.assertIs(a.leader, replacement)
        before.close.assert_called_once()
        a.cameras.close.assert_not_called()
        a.follower.close.assert_not_called()
        self.assertFalse(self.recovery.waiting)
        self.assertIsNone(a.control)


class OperatorMessageTests(unittest.TestCase):
    def test_feedback_errors(self):
        text = explain('netcan0 报文缺失/超时: 0x2a1,0x261,0x262,0x263,0x264,0x265,0x266,0x2a8', CFG)
        for key in ('从臂', '整臂状态', '全部关节驱动状态', '夹爪状态'):
            self.assertIn(key, text)
        self.assertNotIn('can0', text)
        self.assertIn('主臂', explain('can0 CAN 错误帧 [发送无应答 ACK]', CFG))
        self.assertIn('从臂回位', explain('netcan0 启动反馈 2 秒内未连续稳定，停止保护', CFG))

    def test_camera_detail_and_no_unfounded_diagnosis(self):
        self.assertIn('腕部相机', explain("LubanCat 本地相机异常：{'cam0': 'V4L2 camera capture ended before the next frame'}", CFG))
        self.assertIn('左上相机（203 ms）', explain('LubanCat 相机状态未及时刷新：cam1（203 ms）', CFG))
        self.assertIn('尚未确定', explain('有线视频连接断开', CFG))
        self.assertNotIn('腕部', explain('WiFi视频连接断开', CFG))
        stream = object.__new__(Cameras)
        stream.cfg = {'record_on_nvidia': True}
        detail = '右上相机（cam2，USB 8-1.4）尚未收到首帧'
        link = NS(cfg={}, healthy=lambda: True, last_status={'acquisition': {
            'profile': 'ethernet', 'error': 'LubanCat 本地相机尚未就绪或采集超时',
            'camera_detail': detail}})
        with patch('wired_cameras.get_link', return_value=link), self.assertRaises(CaptureNotReady) as exc:
            stream.capture_snapshot()
        self.assertEqual(explain(exc.exception, CFG), '右上相机（USB 8-1.4）尚未收到首帧')


if __name__ == '__main__':
    unittest.main()
