"""Desktop lamp state transitions without opening Tk or any device."""
from threading import Event
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import recording_lamp
from recording_lamp import BLUE, GREEN, ORANGE, RED, STATES, lamp_state


class RecordingLampTests(unittest.TestCase):
    def setUp(self):
        self.ctrl = NS(ready=True, stop=Event(), error=None, thread=NS(is_alive=lambda: True))
        self.ep = self.ctrl.episode = NS(controller=self.ctrl, preparing=False, frames=1,
                                        stop=Event(), done=Event(), error=None,
                                        discard_requested=False)
        self.app = NS(control=self.ctrl, diagnostic_seconds=0, episode=self.ep, last_ep=None,
                      pending_error=None, start_after_save=False, record_phase=None)

    def check(self, phase):
        self.assertEqual(lamp_state(self.app), phase)

    def test_palette(self):
        groups = {RED: ('未跟随', '已停止跟随', '录制失败'), BLUE: ('跟随中',), GREEN: ('录制中',),
                  ORANGE: ('回位中', '准备录制', '保存中', '下一条已排队', '正在作废', '等待审查')}
        self.assertEqual(len(groups), 4)
        self.assertEqual({label: colour for label, (colour, _) in STATES.items()},
                         {label: colour for colour, labels in groups.items() for label in labels})

    def test_no_controller_diagnostic_and_homing(self):
        self.app.control = None
        self.check('未跟随')
        self.app.control = self.ctrl
        self.app.diagnostic_seconds = 5
        self.check('未跟随')
        self.app.diagnostic_seconds = 0
        self.ctrl.ready = False
        self.check('回位中')

    def test_green_requires_first_frame_and_ready_recorder(self):
        self.ep.frames = 0
        self.check('准备录制')
        self.ep.preparing, self.ep.frames = True, 1
        self.check('准备录制')
        self.ep.preparing = False
        self.check('录制中')

    def test_stop_precedes_recording_save_and_review(self):
        self.ctrl.stop.set()
        self.check('已停止跟随')
        self.ep.stop.set()
        self.app.start_after_save = True
        self.check('已停止跟随')
        self.ctrl.stop.clear()
        self.ctrl.error = 'link lost'
        self.app.last_ep, self.app.record_phase = self.ep, '等待审查'
        self.check('已停止跟随')
        self.ctrl.error, self.ctrl.thread.is_alive = None, lambda: False
        self.check('已停止跟随')

    def test_save_queue_registration_and_commit(self):
        self.ep.stop.set()
        self.check('保存中')
        self.app.start_after_save = True
        self.check('下一条已排队')
        self.ep.done.set()
        self.check('下一条已排队')
        self.app.last_ep, self.app.record_phase = self.ep, '保存中'
        self.check('下一条已排队')
        self.app.start_after_save = False
        self.check('保存中')
        self.app.record_phase = None
        self.check('跟随中')

    def test_discard_and_failure_override_queue(self):
        self.app.start_after_save = True
        self.ep.stop.set()
        self.ep.discard_requested = True
        self.check('正在作废')
        self.ep.error = 'write failed'
        self.check('录制失败')

    def test_registration_failure_and_review(self):
        self.ep.done.set()
        self.check('保存中')
        self.app.pending_error, self.app.record_phase = self.ep, '录制失败'
        self.check('录制失败')
        self.app.pending_error = None
        self.app.last_ep, self.app.record_phase = self.ep, '等待审查'
        self.check('等待审查')

    def test_stale_or_detached_episode_cannot_light_green(self):
        self.ctrl.episode = None
        self.check('录制失败')
        self.ctrl.episode, self.ep.controller = self.ep, object()
        self.check('录制失败')
        self.app.last_ep = self.ep
        self.check('跟随中')
        self.app.record_phase = '准备录制'
        self.check('准备录制')


class FontRatioTests(unittest.TestCase):
    def ratio(self, **measure):
        with patch.object(recording_lamp.tkfont, 'Font') as font:
            font.return_value.measure.configure_mock(**measure)
            return recording_lamp.font_ratio(None)

    def test_desktop_scale_is_measured(self):
        self.assertEqual(self.ratio(return_value=100), 1)
        self.assertEqual(self.ratio(return_value=196), 1.96)

    def test_unusable_measurement_changes_nothing(self):
        for value in (0, 5000):
            self.assertEqual(self.ratio(return_value=value), 1)
        self.assertEqual(self.ratio(side_effect=recording_lamp.tk.TclError), 1)

    def test_requested_size_undoes_the_scale(self):
        for ratio, size in ((1, -98), (1.96, -50)):
            self.assertEqual(recording_lamp.RecordingLamp._font(NS(ratio=ratio), 98, 'bold')[1], size)


if __name__ == '__main__':
    unittest.main()
