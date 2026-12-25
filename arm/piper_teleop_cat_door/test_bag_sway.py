"""Live swing: level, gating, alarm, saved report and failure isolation. No camera, arm or window."""
import json
import math
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

import bag_sway
import board_catalog
import collector_layout
import library
import sounds
import teleop

QUIET = (sys.executable, '-c', 'import sys; print(\'{"ready": true}\', flush=True); sys.stdin.buffer.read()')


def episode(started=0.):
    return SimpleNamespace(started=started, stop=threading.Event(), quality={'issues': []},
                           episode_id=7, start_rejected=False, request='r')


class Base(unittest.TestCase):
    def monitor(self, command=QUIET, **kwargs):
        self.now = 0.
        monitor = bag_sway.SwayMonitor('cam0', command=command, clock=lambda: self.now, **kwargs)
        self.addCleanup(monitor.close)
        return monitor

    def grab(self, monitor, ep=None, at=1.):
        for later, gripper in ((0., .0), (.1, .06), (.2, 0.), (1.2, 0.)):
            self.now = at + later
            monitor.update(True, gripper, ep, True)

    def result(self, monitor, level, held=True):
        monitor.results.append(dict(t=self.now, grasp=monitor.grasp, level=level, held=held))


class LevelTest(unittest.TestCase):
    def peak(self, hertz, degrees, times):
        meter = bag_sway.Level()
        levels = [meter.add(t, (degrees*math.sin(2*math.pi*hertz*t), 0.)) for t in times]
        return max(level for level in levels[45:] if level is not None)

    def test_reports_the_amplitude_of_a_steady_swing(self):
        steady = np.arange(0, 8, 1/15)
        uneven = np.sort(steady + np.random.default_rng(1).uniform(-.012, .012, len(steady)))
        for times in (steady, uneven, np.delete(steady, slice(20, None, 17)), np.arange(0, 8, .1)):
            for hertz in (1.2, 2.):
                self.assertAlmostEqual(self.peak(hertz, 12., times), 12., delta=1.5)

    def test_slow_turning_is_not_swing(self):
        self.assertLess(self.peak(.1, 40., np.arange(0, 8, 1/15)), 2.)

    def test_one_jump_needs_time_to_settle(self):
        meter = bag_sway.Level()
        self.assertEqual([meter.add(i/15, (0., 0.)) for i in range(9)], [None]*9)
        self.assertEqual(meter.add(9/15, (0., 0.)), 0.)


class HeldTest(unittest.TestCase):
    def tracker(self):
        tracker = bag_sway.Tracker.__new__(bag_sway.Tracker)
        import cv2
        tracker.cv2, tracker.np = cv2, np
        tracker.motion = lambda *a: [9., 0.]
        tracker.grasp()
        self.t = 0.
        return tracker

    def feed(self, tracker, bags):
        held = []
        for bag in bags:
            self.t += 1/15
            tracker.segment = lambda picture: np.full((216, 384), bag, np.uint8)
            held.append(tracker.feed(self.t, np.zeros((216, 384, 3), np.uint8)))
        return held

    def test_an_empty_gripper_gives_no_number(self):
        tracker = self.tracker()
        for level, held in self.feed(tracker, ([1]*5 + [0]*7)*6):
            self.assertIsNone(level)
            self.assertFalse(held)

    def test_a_held_bag_stays_held_until_the_gripper_opens(self):
        tracker = self.tracker()
        self.assertTrue(self.feed(tracker, [1]*12)[-1][1])
        self.assertIsNotNone(self.feed(tracker, [1]*8)[-1][0])
        self.assertTrue(self.feed(tracker, [0]*30)[-1][1])
        tracker.grasp()
        self.assertFalse(self.feed(tracker, [0]*30)[-1][1])


class GateTest(Base):
    def test_only_while_following_and_after_the_gripper_was_open(self):
        monitor, ep = self.monitor(), episode()
        for following, gripper, holding in ((True, 0., False), (False, .06, False), (True, 0., False),
                                            (True, .06, False), (True, .01, True), (True, None, True),
                                            (True, .025, False), (True, .06, False), (True, 0., True),
                                            (False, 0., False), (True, 0., False)):
            self.now += .1
            monitor.update(following, gripper, ep, True)
            self.assertEqual(monitor.holding, holding, (following, gripper))

    def test_closed_gripper_from_the_last_recording_is_not_a_grasp(self):
        monitor, first, second = self.monitor(), episode(), episode()
        self.grab(monitor, first)
        self.assertTrue(monitor.holding)
        for ep in (second, second, None, second):       # still closed while the next one starts
            self.now += .1
            monitor.update(True, 0., ep, True)
            self.assertFalse(monitor.holding)
        first.stop.set()
        for gripper in (.06, 0.):                       # moved between two recordings
            self.now += .1
            monitor.update(True, gripper, first, False)
            self.assertFalse(monitor.holding)

    def test_pictures_only_of_the_wrist_and_a_second_after_closing(self):
        monitor = self.monitor()
        monitor.frame('cam0', dict(t=5., jpeg=b'x'))
        self.assertFalse(monitor.waiting)
        self.grab(monitor, episode())
        monitor._send = Mock()
        with monitor.lock:
            monitor.ready = False
            monitor.frame('cam1', dict(t=5., jpeg=b'x'))
            monitor.frame('cam0', dict(t=2.19, jpeg=b'x'))   # closed at 1.2
            self.assertFalse(monitor.waiting)
            monitor.frame('cam0', dict(t=2.21, jpeg=b'x'))
            self.assertEqual(len(monitor.waiting), 1)


class AlarmTest(Base):
    def test_nine_degrees_sounds_once_per_swing_and_marks_the_recording(self):
        monitor, ep = self.monitor(), episode()
        self.grab(monitor, ep)
        heard = []
        for level in (None, 4., 8.9, 9., 12., 12., 8., 7., 11.):
            self.now += .5
            self.result(monitor, level)
            heard.append(monitor.update(True, 0., ep, True))
        # 7 re-arms it, so the second swing sounds again.
        self.assertEqual(heard, [False]*3 + [True] + [False]*4 + [True])
        ep.stop.set()
        self.assertFalse(monitor.update(True, 0., ep, False))
        monitor.annotate(ep)
        report = ep.quality['bag_sway']
        self.assertEqual((report['max_deg'], report['over_limit']), (12., True))
        self.assertIs(ep.quality['bag_sway_alert'], True)
        self.assertEqual(ep.quality['issues'], [])
        json.dumps(report, allow_nan=False)

    def test_a_lasting_swing_repeats_every_four_seconds(self):
        monitor, ep = self.monitor(), episode()
        self.grab(monitor, ep)
        count = 0
        for _ in range(100):
            self.now += .1
            self.result(monitor, 15.)
            count += monitor.update(True, 0., ep, True)
        self.assertEqual(count, 3)

    def test_a_short_peak_between_two_checks_still_sounds(self):
        monitor, ep = self.monitor(), episode()
        self.grab(monitor, ep)
        for level in (9.8, 10., 9.7):
            self.now += .04
            self.result(monitor, level)
        self.assertTrue(monitor.update(True, 0., ep, True))
        self.assertFalse(monitor.update(True, 0., ep, True))

    def test_silent_when_not_recording_stale_or_from_an_earlier_grasp(self):
        monitor, ep = self.monitor(), episode()
        self.grab(monitor, ep)
        self.result(monitor, 20.)
        self.assertFalse(monitor.update(True, 0., ep, False))
        self.now += 1
        self.assertFalse(monitor.update(True, 0., ep, True))
        self.result(monitor, 20.)
        monitor.results[-1]['grasp'] -= 1
        self.assertFalse(monitor.update(True, 0., ep, True))


class ReportTest(Base):
    def test_calm_recording_has_a_number_but_no_mark(self):
        monitor, ep = self.monitor(), episode()
        self.grab(monitor, ep)
        for _ in range(30):
            self.now += .1
            self.result(monitor, 5.5)
            monitor.update(True, 0., ep, True)
        monitor.annotate(ep)
        self.assertEqual(ep.quality['bag_sway']['max_deg'], 5.5)
        self.assertEqual(ep.quality['bag_sway']['status'], 'measured')
        self.assertNotIn('bag_sway_alert', ep.quality)

    def test_results_of_the_neighbouring_recordings_do_not_leak_in(self):
        monitor, first = self.monitor(), episode()
        self.grab(monitor, first)
        self.now = 3.
        self.result(monitor, 6.)
        monitor.update(True, 0., first, True)
        first.stop.set()
        self.now = 3.1
        monitor.update(True, 0., first, False)
        self.now = 3.5
        self.result(monitor, 18.)                 # after the end, before the save finished
        self.assertEqual(monitor.summary(first)['max_deg'], 6.)
        second = episode(started=4.)
        self.grab(monitor, second, at=4.)
        self.result(monitor, 7.)
        monitor.update(True, 0., second, True)
        self.assertEqual(monitor.summary(second)['max_deg'], 7.)

    def test_every_reason_for_no_number(self):
        for status, held, gripped, ready in (('no_grasp', None, False, True), ('no_picture', None, True, True),
                                             ('detector_off', None, True, False), ('no_bag', False, True, True),
                                             ('lost', True, True, True)):
            monitor, ep = self.monitor(), episode()
            if gripped:
                self.grab(monitor, ep)
            for _ in range(20):
                self.now += .1
                monitor.update(True, 0., ep, True)
                if held is not None:
                    self.result(monitor, None, held)
            monitor.ready = ready
            with self.subTest(status=status):
                report = monitor.summary(ep)
                self.assertEqual((report['status'], report['max_deg'], report['over_limit']), (status, None, False))
                self.assertIn('未测出（' + bag_sway.UNMEASURED[status], bag_sway.note(dict(id=7, quality=dict(bag_sway=report))))

    def test_rejected_start_and_broken_summary_never_raise(self):
        monitor, ep = self.monitor(), episode()
        ep.start_rejected = True
        monitor.annotate(ep)
        self.assertNotIn('bag_sway', ep.quality)
        self.grab(monitor, ep)
        ep.start_rejected, ep.started = False, None
        monitor.annotate(ep)
        self.assertNotIn('bag_sway', ep.quality)


class ProcessTest(Base):
    def test_dead_detector_is_reported_and_costs_nothing_else(self):
        with patch('builtins.print'), patch.object(bag_sway.time, 'sleep'):
            monitor = self.monitor(command=(sys.executable, '-c', 'raise SystemExit(3)'))
            deadline = time.monotonic() + 10
            while monitor.error is None and time.monotonic() < deadline:
                threading.Event().wait(.02)
        ep = episode()
        self.grab(monitor, ep)
        for i in range(50):
            monitor.frame('cam0', dict(t=10.+i, jpeg=b'x'*20000))
        self.assertLessEqual(len(monitor.waiting), 3)
        self.now += 5
        monitor.update(True, 0., ep, True)
        self.assertEqual(monitor.summary(ep)['status'], 'detector_off')

    @unittest.skipUnless(bag_sway.MODEL.is_file(), 'model file not present')
    def test_real_worker_answers(self):
        import cv2
        monitor = bag_sway.SwayMonitor('cam0')
        self.addCleanup(monitor.close)
        deadline = time.monotonic() + 30
        while not monitor.ready and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(monitor.ready, monitor.error)
        ep = episode()
        for gripper in (0., .06, 0.):
            monitor.update(True, gripper, ep, True)
        picture = cv2.imencode('.jpg', np.random.default_rng(2).integers(0, 255, (216, 384, 3), np.uint8))[1].tobytes()
        for i in range(3):
            monitor.frame('cam0', dict(t=monitor.accept_from + i/15, jpeg=picture))
        while len(monitor.results) < 3 and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual([r['grasp'] for r in monitor.results], [1]*3)


class WorkerCpuTest(unittest.TestCase):
    def test_efficiency_cores_but_not_the_low_power_pair(self):
        ultra = {**{c: 4800000 for c in range(1, 5)}, **{c: 4500000 for c in (0, *range(5, 12))},
                 **{c: 3800000 for c in range(12, 20)}, 20: 2500000, 21: 2500000}
        self.assertEqual(bag_sway.worker_cpus(ultra, '12-21\n'), set(range(12, 20)))
        arrow = {**{c: 6900000 for c in range(8)}, **{c: 6500000 for c in range(8, 20)}}
        self.assertEqual(bag_sway.worker_cpus(arrow, '8-19'), set(range(8, 20)))
        self.assertEqual(bag_sway.worker_cpus(arrow, ''), set(range(8, 20)))
        self.assertEqual(bag_sway.worker_cpus({c: 3000000 for c in range(8)}, ''), set())
        self.assertEqual(bag_sway.worker_cpus({}, ''), set())


class PreviewAgeTest(unittest.TestCase):
    def test_only_the_slower_fixed_views_may_be_older(self):
        import wired_cameras
        for roles, shown in ((('wrist', 'top_left', 'top_right'), {'cam1', 'cam2'}), ((None,)*3, set())):
            cameras = wired_cameras.Cameras.__new__(wired_cameras.Cameras)
            cameras.cfg = dict(record_on_nvidia=True, cameras=[dict(name='cam%d' % i, role=r) for i, r in enumerate(roles)])
            cameras.errors, cameras.lock = {}, threading.Lock()
            cameras.split_preview, cameras.network_slack = True, .15
            for age, expected in ((.1, {'cam0', 'cam1', 'cam2'}), (.5, shown), (.8, set())):
                frame = dict(clock_valid=True, arrival_t=time.monotonic()-age)
                cameras.buffers = {'cam%d' % i: [frame] for i in range(3)}
                self.assertEqual(set(cameras.previews()), expected)


class WindowTest(Base):
    def app(self, monitor):
        app = SimpleNamespace(sway=monitor, cfg=dict(follower='can1'), episode=episode(), sound=Mock(),
                              control=SimpleNamespace(ready=True, stop=threading.Event()))
        app.watch = lambda vectors: teleop.App.watch_sway(app, vectors)
        return app

    def test_alarm_has_its_own_sound(self):
        monitor = Mock()
        monitor.update.return_value = True
        app = self.app(monitor)
        with patch.object(teleop, 'lamp_state', return_value='录制中'):
            app.watch({'can1': np.array([0]*6 + [.004])})
        app.sound.assert_called_once_with('sway')
        self.assertEqual(monitor.update.call_args.args[:2], (True, .004))
        self.assertTrue(monitor.update.call_args.args[3])
        cues = [sounds.render(notes).tobytes() for notes in sounds.CUES.values()]
        self.assertEqual(len(set(cues)), 4)

    def test_failure_switches_only_the_detector_off(self):
        monitor = Mock()
        monitor.update.side_effect = RuntimeError('x')
        app = self.app(monitor)
        with patch('builtins.print'), patch.object(teleop, 'lamp_state', return_value='录制中'):
            app.watch({})
            app.watch({})
        self.assertIsNone(app.sway)
        monitor.close.assert_called_once_with()

    def switch(self, **cfg):
        app = object.__new__(teleop.App)
        app.cfg = dict(cameras=[dict(name='cam0', role='wrist')], **cfg)
        app.diagnostic_seconds, app.sway, app.config_pending = 0, None, False
        box = [app.sway_enabled()]
        app.sway_wanted = SimpleNamespace(get=lambda: box[0], set=lambda value: box.__setitem__(0, value))
        app.sway_readout, app.sway_note, app.status, app.log = bag_sway.Readout(), Mock(), Mock(), Mock()
        app.sway_readout.last = (7, {})
        app.config_path, app.jobs = 'config.json', Mock()
        return app

    def click(self, app, free=True, error=None):
        app.sway_wanted.set(not app.sway_wanted.get())      # what Tk does before the callback
        with patch.object(teleop.action_state, 'available', return_value=dict(swing=free)), \
                patch.object(teleop, 'write_config') as write:
            app.change_sway()
            if not app.jobs.submit.called:
                return None
            work, complete = app.jobs.submit.call_args.args
            app.jobs.submit.reset_mock()
            work()
            complete(None, error)
            return write.call_args.args[1]

    def test_switched_off_there_is_no_detector_and_no_result(self):
        import wired_cameras
        with patch.object(bag_sway, 'SwayMonitor') as monitor, patch.object(wired_cameras, 'preview_listener', None):
            app = self.switch()
            app.start_sway()
            running = app.sway
            self.assertIs(wired_cameras.preview_listener, running.frame)
            self.assertIs(self.click(app)['sway_enabled'], False)
            running.close.assert_called_once_with()
            self.assertEqual((app.sway, app.sway_readout.last, app.sway_wanted.get()), (None, None, False))
            self.assertIsNone(wired_cameras.preview_listener)
            ep = episode()
            ep.quality = {}
            app.watch_sway({})
            app.annotate_sway(ep)
            self.assertEqual(ep.quality, {})
            app.start_sway()                                # the next start of the window
            self.assertEqual(monitor.call_count, 1)
            self.assertIs(self.click(app)['sway_enabled'], True)
            self.assertEqual(monitor.call_count, 2)
            self.assertIsNotNone(app.sway)
            self.assertIs(wired_cameras.preview_listener, app.sway.frame)

    def test_the_switch_stays_when_it_may_not_change_or_cannot_be_saved(self):
        with patch.object(bag_sway, 'SwayMonitor'):
            app = self.switch(sway_enabled=False)
            app.start_sway()
            self.assertIsNone(app.sway)
            self.assertIsNone(self.click(app, free=False))
            self.click(app, error=OSError('disk'))
            self.assertEqual((app.sway, app.sway_wanted.get(), app.sway_enabled()), (None, False, False))

    def test_bottom_line_keeps_the_last_angle(self):
        calm = dict(id=7, quality=dict(bag_sway=dict(status='measured', max_deg=6.24, over_limit=False, limit_deg=10.)))
        wild = dict(id=8, quality=dict(bag_sway=dict(status='measured', max_deg=12.4, over_limit=True, limit_deg=10.)))
        self.assertEqual(bag_sway.note(calm), '第 000007 条最大晃动 6.2°')
        self.assertEqual(bag_sway.note(wild), '第 000008 条最大晃动 12.4°，超过 10°，已标注')
        self.assertEqual(bag_sway.note(dict(id=1, quality={})), '')
        for record in ('✓ 已保留第 000008 条 · 回车开始下一条', '● 录制中  第 000009 条'):
            line = collector_layout.compact_state('跟随中 · x', record, '质量通过；相机间', bag_sway.note(wild))
            self.assertIn(record + '  |  ' + bag_sway.note(wild), line)

    def test_readout_shows_the_last_angle_and_averages_kept_recordings(self):
        readout = bag_sway.Readout()
        self.assertEqual(readout.lines(), ('—', False, ('保存后显示最大晃动角度', '本次平均 —')))
        readout.today = [0, 0.]
        self.assertEqual(readout.lines()[2][2], '今天平均 —')

        def save(idx, **report):
            readout.saved(dict(id=idx, quality=dict(bag_sway=dict(dict(status='measured', over_limit=False, limit_deg=9.), **report))))
            return readout.lines()
        self.assertEqual(save(7, max_deg=6.2), ('6.2°', False, ('第 000007 条最大晃动', '本次平均 6.2°（1 条）', '今天平均 —')))
        readout.today = [3, 21.]
        self.assertEqual(save(8, max_deg=9., over_limit=True),
                         ('9.0°', True, ('第 000008 条 · 超过 9°', '本次平均 7.6°（2 条）', '今天平均 7.0°（3 条）')))
        self.assertEqual(save(9, max_deg=None, status='no_bag'),
                         ('—', False, ('未测出：夹爪处没看到袋子', '本次平均 7.6°（2 条）', '今天平均 7.0°（3 条）')))
        readout.saved(dict(id=10, quality={}))
        self.assertEqual(readout.lines()[:2], ('—', False))

    def test_only_an_updated_board_gives_an_average_for_today(self):
        day = library.datetime.date(2026, 12, 25)
        self.assertIsNone(library.swing_today({}, day))
        self.assertEqual(library.swing_today(dict(swing_by_day={}), day), [0, 0.])
        self.assertEqual(library.swing_today(dict(swing_by_day={'2026-12-25': [2, 11.5]}), day), [2, 11.5])

    def test_result_reaches_the_board_and_stays_in_the_index(self):
        catalog = board_catalog.BoardCatalog.__new__(board_catalog.BoardCatalog)
        catalog.rpc = Mock()
        ep = episode()
        catalog.pending(ep)
        self.assertNotIn('bag_sway', catalog.rpc.call_args.kwargs)
        ep.quality.update(bag_sway=dict(max_deg=12.), bag_sway_alert=True)
        catalog.pending(ep)
        self.assertEqual(catalog.rpc.call_args.kwargs['bag_sway'], dict(max_deg=12.))
        row = library._index_row(dict(id=1, status='accepted', quality=dict(ep.quality, cameras={})))
        self.assertEqual(row['quality'], dict(issues=[], bag_sway=dict(max_deg=12.), bag_sway_alert=True))


if __name__ == '__main__':
    unittest.main()
