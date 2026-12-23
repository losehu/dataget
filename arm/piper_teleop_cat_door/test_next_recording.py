"""Exercise Space → Enter across the actual UI callbacks without Tk, hardware or disk I/O."""
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import teleop


class Jobs:
    """Release one serial job at a time, including callbacks that enqueue the next job."""
    pending = None

    def submit(self, work, complete):
        if self.pending:
            raise AssertionError('overlapping library jobs')
        self.pending = work, complete
        return object()

    def finish(self, error=None):
        work, complete = self.pending
        self.pending = None
        complete(None if error else work(), error)


class NextRecordingTests(unittest.TestCase):
    def setUp(self):
        app = self.app = object.__new__(teleop.App)
        app.window, app.task_entry, app.task = Mock(), Mock(), Mock()
        app.task.get.return_value = 'open door'
        app.status, app.record_status, app.log = Mock(), Mock(), Mock()
        app.cfg, app.cameras, app.jobs = {}, Mock(), Jobs()
        app.busy = app.closing = app.cancel_start = app.start_after_save = False
        app.pending_error = app.io_action = app.last_ep = app.saving_episode = None
        app.diagnostic_seconds = app.session_saved = 0
        app.review_queue = []
        app.control = NS(ready=True, stop=Event(), cfg={'mit_assist': {}})
        ep = app.episode = app.control.episode = self.ep = NS(
            episode_id=8, task=app.task.get(), controller=app.control, done=Event(),
            stop=Event(), error=None, discard_requested=False, quality={'issues': []},
            frames=30, path='raw/episode_000008.pending.hdf5')
        ep.finish = Mock(side_effect=ep.stop.set)
        self.event = NS(widget=app.window)
        self.row = dict(id=8, file=ep.path, status='pending', quality=ep.quality, frames=30)
        app.library = Mock(root=Path('/test'))
        app.library.pending.return_value = self.row
        app.library.reserve.return_value = 9
        app.library.decide.side_effect = lambda row, keep: dict(row, status=(
            'retained_issues' if row['quality']['issues'] else 'accepted') if keep else 'discarded')
        app._report_episode = Mock()
        self.episode = self.mock(teleop, 'Episode')
        self.mock(teleop, 'require_storage')
        self.mock(teleop, 'require_usb3')
        self.mock(teleop.base_feed_ui, 'quality_settings').return_value = {}
        self.base = self.mock(teleop.base_feed_ui, 'record_block_reason')
        self.base.return_value = None

    def mock(self, obj, name):
        active = patch.object(obj, name)
        self.addCleanup(active.stop)
        return active.start()

    def register(self):
        app, ep = self.app, self.ep
        app._submit_library('登记', lambda: app.library.pending(ep),
                            lambda entry: app._registered(ep, entry))

    def save(self, phase='closing'):
        app = self.app
        app.on_space(self.event)
        self.ep.finish.assert_called_once_with()
        def enter(stage):
            if stage == phase:
                app.on_enter(self.event)
                app.on_enter(self.event)
        enter('closing')
        self.ep.done.set()
        enter('done')
        self.register()
        enter('registering')
        app.jobs.finish()
        enter('committing')
        self.episode.assert_not_called()
        app.library.reserve.assert_not_called()

    def check_next(self, phase):
        app = self.app
        self.save(phase)
        self.assertTrue(app.start_after_save, 'Enter was lost during ' + phase)
        app.jobs.finish()  # Commit the previous review.
        self.assertEqual(app.session_saved, 1)
        self.assertFalse(app.start_after_save)
        self.assertEqual(app.io_action[0], '预留')
        app.on_enter(self.event)
        app.jobs.finish()
        app.library.reserve.assert_called_once_with()
        self.episode.assert_called_once_with({'mit_assist': {}}, 'open door', app.cameras,
                                             app.control, episode_id=9)
        self.assertIs(app.control.episode, self.episode.return_value)
        self.assertIsNone(app.jobs.pending)

    def test_enter_during_cat_finalize(self):
        self.check_next('closing')

    def test_enter_after_done_before_tick(self):
        self.check_next('done')

    def test_enter_during_registration(self):
        self.check_next('registering')

    def test_enter_during_review_commit(self):
        self.check_next('committing')

    def check_idle(self):
        self.assertFalse(self.app.start_after_save)
        self.assertIsNone(self.app.jobs.pending)
        self.app.library.reserve.assert_not_called()
        self.episode.assert_not_called()

    def test_space_alone_never_restarts(self):
        self.save(None)
        self.app.jobs.finish()
        self.check_idle()

    def test_backspace_during_commit_cancels_next_only(self):
        self.save()
        self.app.on_backspace(self.event)
        self.app.jobs.finish()
        self.app.library.decide.assert_called_once_with(self.row, True)
        self.check_idle()

    def test_quality_dialog_enter_only_keeps_previous(self):
        self.ep.quality['issues'].append('quality issue')
        with patch.object(teleop, 'tk') as tk:
            bindings = {}
            tk.Toplevel.return_value.bind.side_effect = bindings.__setitem__
            self.app.window.wait_window.side_effect = lambda dialog: bindings['<Return>'](self.event)
            self.save()
        self.app.window.wait_window.assert_called_once()
        self.app.jobs.finish()
        self.app.library.decide.assert_called_once_with(self.row, True)
        self.check_idle()

    def test_quarantine_clears_request(self):
        self.row['status'] = 'quarantined'
        self.ep.error = 'incomplete'
        self.save()
        self.check_idle()

    def test_failed_registration_then_retry(self):
        self.app.on_space(self.event)
        self.app.on_enter(self.event)
        self.ep.done.set()
        self.register()
        self.app.jobs.finish(OSError('offline'))
        self.check_idle()
        self.app.review_pending()
        self.register()
        self.app.jobs.finish()
        self.app.jobs.finish()
        self.check_idle()

    def test_failed_commit_then_manual_review(self):
        self.save()
        self.app.jobs.finish(OSError('offline'))
        self.check_idle()
        self.app.library.pending_entries.return_value = [self.row]
        self.app.review_pending()
        self.app.jobs.finish()
        self.check_idle()

    def test_controller_stopped(self):
        self.save()
        self.app.control.stop.set()
        self.app.jobs.finish()
        self.check_idle()

    def test_escape_clears_request_before_stop_is_acknowledged(self):
        self.save()
        app = self.app
        app.cfg.update(leader='test-leader', follower='test-follower')
        app.setup_cancelled, app.setup_tx_lock = Event(), Lock()
        app.control.thread, app.control.request_stop = Mock(), Mock()
        with patch.object(teleop, 'emergency', return_value=[]) as stop:
            app.stop_motion()
        stop.assert_called_once()
        app.control.request_stop.assert_called_once()
        app.jobs.finish()
        self.check_idle()

    def test_escape_stops_only_follower_while_leader_rests(self):
        app = self.app
        app.cfg.update(leader='test-leader', follower='test-follower')
        app.setup_cancelled, app.setup_tx_lock = Event(), Lock()
        app.control.thread, app.control.request_stop, app.episode = Mock(), Mock(), None
        for link, expected in ((NS(leader_resting=True), ('test-follower',)),
                               (NS(leader_resting=False), ('test-leader', 'test-follower')),
                               (None, ('test-leader', 'test-follower'))):
            app.control.link = link
            with patch.object(teleop, 'emergency', return_value=[]) as stop:
                app.stop_motion()
            stop.assert_called_once_with(expected)

    def test_return_in_task_entry_does_not_queue(self):
        self.save(None)
        self.app.on_enter(NS(widget=self.app.task_entry))
        self.app.jobs.finish()
        self.check_idle()

    def test_controller_replaced(self):
        self.save()
        self.app.control = NS(ready=True, stop=Event(), cfg={'mit_assist': {}})
        self.app.jobs.finish()
        self.check_idle()

    def test_task_changed(self):
        self.save()
        self.app.task.get.return_value = 'different task'
        self.app.jobs.finish()
        self.check_idle()

    def test_base_freshness_checked_again(self):
        self.save()
        self.base.return_value = 'base command stale'
        self.app.jobs.finish()
        self.base.assert_called_with(self.app)
        self.check_idle()


if __name__ == '__main__':
    unittest.main()
