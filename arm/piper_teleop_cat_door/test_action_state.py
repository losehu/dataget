"""Every button in every collector state, checked against the real handlers. No Tk or hardware."""
from threading import Event
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import action_state
import teleop


class Widget(dict):
    colour = '#123456'

    def __init__(self):
        super().__init__(state='normal', text='', bg=self.colour)

    def configure(self, **kw):
        self.update(kw)


WIDGETS = ('start_button', 'record_button', 'save_button', 'discard_button', 'review_button',
           'views_button', 'preset_selector', 'mode_selector', 'transport_selector', 'sway_check')


class ActionTests(unittest.TestCase):
    def setUp(self):
        app = self.app = object.__new__(teleop.App)
        app.closing = app.busy = app.config_pending = app.switching_transport = False
        app.switching_views = app.transport_failed = app.cancel_start = app.start_after_save = False
        app.diagnostic_seconds = app.pending_count = 0
        app.io_action = app.control = app.episode = app.last_ep = None
        app.saving_episode = app.pending_error = None
        app.library, app.cameras_ready = Mock(), True
        app.recovery = NS(running=False, waiting=set(), restored=False)
        app.task, app.status, app.record_status = Mock(), Mock(), Mock()
        app.task.get.return_value = 'open door'
        for name in WIDGETS:
            setattr(app, name, Widget())

    def follow(self, ready=True):
        self.app.control = NS(ready=ready, error=None, stop=Event(), thread=Mock(), guard=Mock(), episode=None)

    def stopped(self):
        control = self.app.control
        control.stop.set()
        control.thread.is_alive.return_value = control.guard.is_alive.return_value = False

    def record(self):
        app = self.app
        app.episode = NS(controller=app.control, task='open door', stop=Event(), done=Event(), error=None,
                         discard_requested=False, frames=5)
        app.episode.finish = Mock(side_effect=lambda *a: app.episode.stop.set())
        return app.episode

    def check(self, *enabled):
        action_state.refresh(self.app)
        on = {name for name in WIDGETS if getattr(self.app, name)['state'] != 'disabled'}
        self.assertEqual(on, set(enabled))

    SETUP = 'views_button', 'preset_selector', 'mode_selector', 'transport_selector', 'sway_check'

    def test_before_following_only_setup_and_motion(self):
        self.check('start_button', *self.SETUP)
        self.app.pending_count = 3
        self.check('start_button', 'review_button', *self.SETUP)
        self.assertEqual(self.app.review_button['text'], '待审 3')

    def test_homing_offers_nothing_but_stop(self):
        self.follow(ready=False)
        self.app.pending_count = 2
        self.check()
        self.app.control.ready = True
        self.check('record_button', 'review_button', 'sway_check')

    def test_recording_cycle(self):
        app = self.app
        self.follow()
        self.check('record_button', 'sway_check')
        app.busy, app.io_action = True, ('预留', None)              # waiting for a number
        self.check('discard_button')
        self.assertEqual(app.discard_button['text'], 'Backspace 取消')
        app.cancel_start = True
        self.check()
        app.busy, app.io_action, app.cancel_start = False, None, False
        ep = self.record()
        self.check('save_button', 'discard_button')
        self.assertEqual(app.discard_button['text'], 'Backspace 作废')
        app.end_episode()
        self.check('record_button')                                 # may queue the next take
        self.assertEqual(app.record_button['text'], 'Enter 排队')
        app.start_episode()
        self.assertTrue(app.start_after_save)
        self.check('discard_button')
        self.assertEqual(app.discard_button['text'], 'Backspace 取消')
        app.discard_episode()
        self.check('record_button')
        ep.done.set()
        app.busy, app.io_action = True, ('登记', None)
        self.check('record_button')
        app.busy, app.io_action, app.last_ep, app.saving_episode = False, None, ep, None
        self.check('record_button', 'sway_check')
        self.assertEqual(app.record_button['text'], 'Enter 开始')

    def test_discarding_and_failed_episode_wait_for_registration(self):
        self.follow()
        ep = self.record()
        ep.stop.set()
        self.check()
        ep.done.set()
        self.check()
        self.app.last_ep = ep
        self.check('record_button', 'sway_check')

    def test_stop_while_recording_blocks_everything_until_saved(self):
        app = self.app
        self.follow()
        ep = self.record()
        ep.stop.set()
        self.stopped()
        self.check()
        ep.done.set()
        app.last_ep = ep
        self.check('start_button', *self.SETUP)
        app.control.guard.is_alive.return_value = True              # process still leaving
        self.check('sway_check')

    def test_failed_registration_leaves_homing_free_but_not_recording(self):
        app = self.app
        self.follow()
        ep = self.record()
        ep.stop.set(), ep.done.set()
        self.stopped()
        app.pending_error = ep
        self.check('start_button', 'review_button')
        self.assertTrue(app.idle_for_setup(starting=True))
        self.assertFalse(app.idle_for_setup())
        self.assertIsNone(action_state.start_blocker(app))
        self.follow()
        self.check('review_button')                                 # no new take before the old one is kept
        app.start_episode()
        self.assertIn('待审', app.status.set.call_args.args[0])

    def test_reason_for_a_disabled_start_button(self):
        app = self.app
        self.assertIsNone(action_state.start_blocker(app))
        for change, text in (
                (dict(recovery=NS(running=False, waiting={'feedback'})), '从臂供电和 CAN 线'),
                (dict(recovery=NS(running=False, waiting={'link', 'cameras'})), '采集板还没连上'),
                (dict(recovery=NS(running=True, waiting={'cameras'}), busy=True), '相机还没连上'),
                (dict(cameras_ready=False), '画面'), (dict(transport_failed=True), '连接方式'),
                (dict(busy=True, record_phase='等待审查'), '质量报告'), (dict(busy=True), '请稍等'),
                (dict(episode=NS(stop=Event(), done=Event())), '收尾')):
            before = {k: getattr(app, k, None) for k in change}
            with self.subTest(change=change):
                for k, v in change.items():
                    setattr(app, k, v)
                self.assertIn(text, action_state.start_blocker(app))
                self.assertFalse(action_state.available(app)['motion'])
            for k, v in before.items():
                setattr(app, k, v)
        self.follow()
        self.assertIsNone(action_state.start_blocker(app))          # following: nothing to explain

    def test_gate_ignores_flicker_and_logs_changes(self):
        app, gate = self.app, action_state.StartGate()
        app.log = Mock()
        for now in range(10):                                       # one late picture in ten
            app.cameras_ready = now % 2 == 0
            self.assertIsNone(gate.update(app, now * .1))
        app.log.assert_not_called()
        app.cameras_ready = False
        gate.update(app, 2.)
        self.assertIn('画面', gate.update(app, 3.1))
        app.cameras_ready = True
        gate.update(app, 3.2)
        self.assertIsNone(gate.update(app, 4.3))
        self.assertEqual([c.args[0] for c in app.log.call_args_list], ['start_blocked', 'start_available'])

    def test_a_dead_controller_never_offers_recording(self):
        self.follow()
        self.app.control.error = '从臂反馈超时'
        self.check('sway_check')
        self.app.control.error = None
        self.app.control.thread.is_alive.return_value = False
        action_state.refresh(self.app)
        self.assertEqual(self.app.record_button['state'], 'disabled')

    def test_review_dialog_switching_and_recovery(self):
        app = self.app
        app.pending_count = 1
        app.busy = True
        self.check()
        app.busy, app.switching_transport = False, True
        self.check()
        app.switching_transport, app.transport_failed = False, True
        self.check('review_button', 'transport_selector', 'sway_check')
        app.transport_failed, app.recovery.waiting = False, {'follower'}
        self.check('review_button', *self.SETUP)
        app.recovery.waiting, app.cameras_ready = set(), False
        self.check('review_button', *self.SETUP)
        app.cameras_ready, app.diagnostic_seconds = True, 5
        self.check()

    def test_enabled_matches_what_the_handlers_do(self):
        """A disabled record, save or discard key must change nothing."""
        app = self.app
        with patch.object(teleop, 'require_storage'), patch.object(teleop, 'require_usb3'), \
                patch.object(teleop.base_feed_ui, 'record_block_reason', return_value=None), \
                patch.object(app, '_submit_library', Mock(), create=True) as submit:
            app.cameras, app.cfg = Mock(), {}
            for ready in (None, False):
                if ready is not None:
                    self.follow(ready)
                action_state.refresh(app)
                app.start_episode(), app.end_episode(), app.discard_episode()
                submit.assert_not_called()
            self.follow()
            app.end_episode(), app.discard_episode()
            submit.assert_not_called()
            app.start_episode()
            submit.assert_called_once()

    def test_paint_only_touches_changes_and_repairs_foreign_changes(self):
        self.check('start_button', *self.SETUP)
        button = self.app.record_button
        self.assertEqual(button['bg'], action_state.OFF[0])
        with patch.object(Widget, 'configure', side_effect=AssertionError):
            action_state.refresh(self.app)
        button.configure(state='normal')
        self.check('start_button', *self.SETUP)


if __name__ == '__main__':
    unittest.main()
