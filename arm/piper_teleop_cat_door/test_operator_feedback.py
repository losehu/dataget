"""Stop guidance, camera classification and cues. No window, speaker or device."""
from pathlib import Path
import queue
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

import sounds
import teleop
from operator_messages import camera_fault, stop_guide

CFG = dict(cameras=[dict(name='cam0', role='wrist'), dict(name='cam1', role='top_left'), dict(name='cam2', role='top_right')])
CAMERA = 'LubanCat 相机采集端异常：腕部相机（cam0，USB 7-1.1）采集进程已退出'


class GuideTests(unittest.TestCase):
    def test_every_reason_logged_on_the_three_hosts(self):
        for reason, title, check in (
                (CAMERA, '腕部相机掉线', 'USB'),
                ('LubanCat 已锁停：记录失败: 腕部相机（cam0，USB 7-1.1）采集进程已退出', '腕部相机掉线', 'USB'),
                ('LubanCat 相机状态未及时刷新：cam1（203 ms）', '左上相机掉线', 'USB'),
                ('can0 CAN 错误帧 [控制器状态 / 协议错误; mask=0xc; data=00]', '主臂通信断了', '主臂的 CAN 线'),
                ('can0 在线查询超过 500 ms 无回复，停止保护', '主臂通信断了', '主臂'),
                ('链路线程异常：从臂拒绝指令: CAN 总线错误帧', '从臂通信断了', '从臂的 CAN 线'),
                ('LubanCat 已锁停：CAN 总线错误帧', '从臂通信断了', '从臂的 CAN 线'),
                ('netcan0 末段 MOVE J 偏差 2.80° 超限（J5），停止保护', '从臂没有准确到位', '夹爪'),
                ('netcan0 轨迹结束后未满足 MOVE J 切换条件，J5 偏差 +3.87°，要求', '从臂没有准确到位', '手腕'),
                ('回零轨迹跟踪异常（可能碰到东西）：can1 J2 超出最近 120 ms 指令范围 13.1°，停止', '从臂可能碰到', '清开从臂'),
                ('can0 回位 5 秒无进展，停止保护（J1 误差 3.00°）', '主臂可能碰到', '清开主臂'),
                ('回零路径规划失败（从臂未启动，停止双臂）：找不到不碰撞的回待机路径', '从臂找不到', '抬离'),
                ('netcan0 驱动仍使能 J2，无法安全配置主臂安装方向', '还没准备好', '等几秒'),
                ('can0 恢复拖动后未取得新的初始姿态数据，已停止；未启动跟随', '主臂没有切换成功', '主臂供电'),
                ('主夹爪原始开度异常（映射后 -33.0 mm），停止保护', '主夹爪读数异常', '闭合'),
                ('链路线程异常：WiFi 跟随指令确认超时，停止保护', '采集板连接断了', 'WiFi'),
                ('LubanCat 本地采集状态未就绪', '采集板连接断了', '电源'),
                ('控制连接中断，本地录制已请求停止', '采集板连接断了', '网络'),
                ('看门狗：控制循环超时', '电脑卡顿', '其他程序'),
                ('something new', '已保护停止', '详情')):
            with self.subTest(reason=reason):
                guide = stop_guide(reason, CFG)
                self.assertIn(title, guide['title'])
                self.assertIn(check, guide['check'])
                self.assertIn('启动按钮', guide['next'])
                self.assertFalse(guide['operator'])
                self.assertNotRegex(' '.join(map(str, guide.values())), r'can\d|\{')

    def test_support_advice_follows_leader_power(self):
        self.assertIn('托住两臂', stop_guide(CAMERA, CFG, False)['next'])
        self.assertIn('没有断电', stop_guide(CAMERA, CFG, True)['next'])
        self.assertIn('画面恢复', stop_guide(CAMERA, CFG, True)['next'])

    def test_banner_says_what_is_missing_and_when_it_is_back(self):
        reason = '链路线程异常：从臂拒绝指令: CAN 总线错误帧'
        guide = stop_guide(reason, CFG, True, '从臂反馈还没连上，查从臂供电和 CAN 线')
        self.assertIn('现在还不能回位：从臂反馈', guide['next'])
        self.assertNotIn('启动按钮', guide['next'])
        self.assertFalse(stop_guide(reason, CFG, True, '等', restored=True)['restored'])
        guide = stop_guide(reason, CFG, True, None, True)
        self.assertIn('可以回位', guide['title'])
        self.assertIn('从臂通信断了', guide['check'])
        self.assertIn('托住从臂', guide['next'])
        self.assertIn('启动按钮', guide['next'])
        self.assertIn('已按 Esc 停止', stop_guide('操作员停止', CFG, True, None, True)['title'])

    def test_operator_stop_is_not_an_alarm(self):
        for reason in ('操作员停止', '操作员取消了回零轨迹，从臂未启动，停止双臂'):
            self.assertTrue(stop_guide(reason, CFG)['operator'])
        self.assertIn('从臂已急停', stop_guide('操作员停止', CFG, True)['check'])
        self.assertIn('两臂已急停', stop_guide('操作员停止', CFG, False)['check'])

    def test_only_camera_reasons_are_camera_faults(self):
        for text in (CAMERA, 'LubanCat 本地相机采集心跳超时：cam0（600 ms）'):
            self.assertTrue(camera_fault(text))
        for text in ('', None, '操作员停止', 'can0 CAN 错误帧', CAMERA + '；can0 CAN 错误帧', 'LubanCat 本地采集状态未就绪',
                     'LubanCat 保存失败：磁盘已满', '看门狗：控制链路超时'):
            self.assertFalse(camera_fault(text), text)


class SoundTests(unittest.TestCase):
    def test_cues_are_loud_short_and_distinct(self):
        clips = {name: sounds.render(notes) for name, notes in sounds.CUES.items()}
        for name, clip in clips.items():
            self.assertGreaterEqual(np.abs(clip).max(), 32700)
            self.assertLess(len(clip)/sounds.RATE, 2)
        self.assertEqual(len({len(c) for c in clips.values()}), 5)

    def make(self, folder):
        with patch.object(sounds.threading, 'Thread'), patch.object(sounds.shutil, 'which', lambda n: '/bin/' + n):
            return sounds.Sounds(Path(folder))

    def test_alarm_interrupts_and_is_not_doubled(self):
        with tempfile.TemporaryDirectory() as folder:
            s = self.make(folder)
            s.playing = Mock()
            s.play('saved'); s.play('start'); s.play('fault'); s.play('fault')
            s.playing.kill.assert_called_once()
            self.assertEqual(s.pending.get_nowait(), 'fault')
            self.assertRaises(queue.Empty, s.pending.get_nowait)

    def test_system_volume_is_untouched_and_failure_is_only_logged(self):
        with tempfile.TemporaryDirectory() as folder:
            s = self.make(folder)
            proc = Mock(returncode=1)
            proc.communicate.return_value = None, b'no speaker'
            s.pending = Mock(); s.pending.get.side_effect = ['saved', 'fault', SystemExit]
            with patch.object(sounds.subprocess, 'run') as run, patch.object(sounds.subprocess, 'Popen', return_value=proc) as play, \
                 patch('builtins.print') as log:
                with self.assertRaises(SystemExit):
                    s.run()
            run.assert_not_called()
            self.assertEqual([c.args[0] for c in play.call_args_list],
                             [('/bin/paplay', str(s.files[n])) for n in ('saved', 'fault')])
            log.assert_called_once()


class AppSoundTests(unittest.TestCase):
    def setUp(self):
        app = self.app = object.__new__(teleop.App)
        app.sounds, app.stop_banner, app.record_status, app.control = Mock(), Mock(), Mock(), None
        app.sound_phase = None

    def played(self):
        return [c.args[0] for c in self.app.sounds.play.call_args_list]

    def test_start_sounds_once_per_recording(self):
        with patch.object(teleop, 'lamp_state') as lamp:
            for lamp.return_value in ('跟随中', '准备录制', '录制中', '录制中', '保存中', '跟随中', '准备录制', '录制中'):
                self.app.sound_recording()
        self.assertEqual(self.played(), ['start', 'start'])

    def test_repeated_refusals_each_sound(self):
        self.app._record_notice('录制失败', '未开始录制')
        self.app._record_notice('录制失败', '未开始录制')
        with patch.object(teleop, 'lamp_state', return_value='录制失败'):
            self.app.sound_recording()
        self.assertEqual(self.played(), ['fault', 'fault'])

    def test_repaired_video_is_announced_once(self):
        app = self.app
        app.status, app.cfg = Mock(), dict(cameras=[dict(name='cam2', role='top_right')])
        app.episode = SimpleNamespace(video_notice=None)
        app.show_video_notice()
        app.status.set.assert_not_called()
        app.episode.video_notice = 'cam2 第 370 帧图像损坏，已用相邻的一帧代替，共 1 帧'
        app.show_video_notice()
        app.show_video_notice()
        app.status.set.assert_called_once()
        text = app.status.set.call_args.args[0]
        self.assertIn('录制继续', text)
        self.assertIn('第 370 帧图像损坏', text)
        self.assertNotIn('cam2', text)
        app.episode.video_notice = 'cam2 第 370、391 帧图像损坏，已用相邻的一帧代替，共 2 帧'
        app.show_video_notice()
        self.assertEqual(app.status.set.call_count, 2)
        app.episode = None
        app.show_video_notice()

    def test_operator_stop_shows_banner_silently(self):
        self.app.show_stop('操作员停止')
        self.app.stop_banner.show.assert_called_once_with('操作员停止', False)
        self.assertEqual(self.played(), [])
        self.app.show_stop(CAMERA)
        self.assertEqual(self.played(), ['fault'])


if __name__ == '__main__':
    unittest.main()
