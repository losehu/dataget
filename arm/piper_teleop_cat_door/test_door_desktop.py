"""ARM offline tests. Mock all hardware. Keyboard events use an isolated Xvfb window."""
import errno
import gc
import json
import os
from pathlib import Path
import queue
import socket
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, Mock, patch

import h5py

from collector_support import PRESETS, follow_settings, write_config
from collector_layout import compact_counter
import control
import teleop
import wired_client as wc

ROOT = Path(__file__).resolve().parent


class DoorTests(unittest.TestCase):
    def test_held_preview_cannot_enable_follow_or_confirm_recovery(self):
        names = ['cam0', 'cam1', 'cam2']
        app = object.__new__(teleop.App)
        app.cfg = dict(cameras=[dict(name=n) for n in names], leader='can0', follower='netcan0')
        app.camera_panes = {n: Mock(shown_frame={'number': 9}) for n in names}
        app.window = app.counter = app.summary = app.arm_view = Mock()
        app.collect_while_idle, app.status = Mock(), Mock()
        app.record_button = app.save_button = app.discard_button = app.review_button = MagicMock()
        app.mode_selector = app.transport_selector = app.preset_selector = MagicMock()
        app.start_button = MagicMock()
        app.pending_error, app.pending_count, app.saving_episode = None, 0, None
        app.start_after_save = app.cancel_start = False
        app.control = app.episode = app.leader = app.follower = app.library = None
        app.closing = app.busy = app.config_pending = app.switching_transport = False
        app.diagnostic_seconds = app.switching_views = app.transport_failed = False
        app.io_action = app.preview_held = False
        app.cameras = Mock()
        app.cameras_ready = True
        app.recovery = Mock(stream=app.cameras, running=False, waiting=set())
        complete = {n: dict(number=10) for n in names}
        app.cameras.previews.side_effect = [dict(cam0=complete['cam0'], cam1=complete['cam1']),
                                           {}, complete, RuntimeError('视频连接断开')]
        with patch.object(teleop.live_archive_ui, 'tick'), patch.object(teleop.base_feed_ui, 'tick'):
            for _ in range(2):
                app.tick()
                self.assertFalse(app.cameras_ready)
                self.assertTrue(app.preview_held)
                app.start_button.configure.assert_any_call(state='disabled')
                self.assertIsNone(app.recovery.observe.call_args.args[1])
            app.tick()
            self.assertTrue(app.cameras_ready)
            self.assertFalse(app.preview_held)
            app.status.set.assert_not_called()
            app.tick()
            self.assertFalse(app.cameras_ready)
            for pane in app.camera_panes.values():
                pane.update_preview.assert_called_with(None)
            app.status.set.assert_called_once()

    def test_tick_diagnostics_only_observe_and_report(self):
        app = object.__new__(teleop.App)
        app.cameras_ready = True
        app.jobs = NS(closed=False, pool=Mock())
        with patch.object(teleop, 'time', NS(monotonic=Mock(side_effect=[1., 1.1, 1.9]))):
            app._measure_tick()
            app._measure_tick()
            app.jobs.pool.submit.assert_not_called()
            app._measure_tick()
        app.jobs.pool.submit.assert_called_once()
        self.assertIn("camera_ready=2 max_gap_ms=800.0", app.jobs.pool.submit.call_args.args[1])

    def test_ui_launch_avoids_vfork(self):
        import subprocess
        import sys
        if not sys.platform.startswith('linux') or sys.implementation.name != 'cpython':
            self.skipTest('Linux CPython launcher')
        with patch.object(subprocess, '_USE_VFORK', True, create=True), \
                patch.object(subprocess, '_USE_POSIX_SPAWN', True, create=True):
            teleop.configure_ui_subprocesses()
            self.assertFalse(subprocess._USE_VFORK)
            self.assertFalse(subprocess._USE_POSIX_SPAWN)

    def test_presets(self):
        settings = json.loads((ROOT / 'mit_assist_filtered.json').read_text())
        self.assertEqual(follow_settings({}, ROOT)[1], settings)
        path, soft = follow_settings({'follow_preset': 'standard'}, ROOT)
        self.assertIsNone(path)
        self.assertFalse(soft['enabled'])
        with self.assertRaises(ValueError):
            follow_settings({'follow_preset': 'invalid'}, ROOT)

    def test_new_controller_only_loads_mit_in_door_mode(self):
        cfg = json.loads((ROOT / 'config.json').read_text())
        with patch.object(control, 'get_link'), patch.object(control, 'MitTelemetry'), \
                patch.object(control, 'GainWatcher') as watcher, \
                patch.object(control.mp, 'get_context'), patch.object(threading.Thread, 'start'):
            standard = control.Controller(dict(cfg, follow_preset='standard'), None, None, None)
            self.assertIsNone(standard.mit)
            self.assertFalse(standard.cfg['mit_assist']['enabled'])
            self.assertIsNone(standard.mit_file)
            door = control.Controller(dict(cfg, follow_preset='door'), None, None, None)
            self.assertIsInstance(door.mit, control.MitAssist)
            self.assertEqual(door.mit_file.name, 'mit_assist_filtered.json')
            watcher.assert_not_called()  # built inside control thread only after CLAIM

    def test_clock_recovery_does_not_survive_stopped_session(self):
        link = object.__new__(wc.Link)
        link.clock_recovery = object()
        link.metadata = {}
        link.lock = threading.RLock()
        stop = threading.Event()
        link.actor = (None, None, None, stop)
        link.healthy = Mock(return_value=True)
        link.require_ready()
        self.assertIsNotNone(link.clock_recovery)
        stop.set()
        link.require_ready()
        self.assertIsNone(link.clock_recovery)
        self.assertIsInstance(link.clock, wc.ClockMap)
        with patch('builtins.print') as output:
            link.stop_actor('late stop after manual exit')
            output.assert_not_called()

    def test_config_write_error_does_not_truncate(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / 'cfg.json'
            write_config(p, {'a': 1})
            with patch('collector_support.os.replace', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    write_config(p, {'a': 2})
            self.assertEqual(json.loads(p.read_text()), {'a': 1})

    def test_first_stop_reason_survives_shutdown(self):
        c = object.__new__(control.Controller)
        c._reason_lock = threading.Lock()
        c.watchdog_code = NS(value=0)
        c.stop = threading.Event()
        c.command_lock = threading.Lock()
        c.error = None
        c.episode = NS(episode_id=11, raw=queue.Queue(600))
        link = object.__new__(wc.Link)
        link.actor = (None, None, None, c.stop, c.stop_async)
        link.stop_actor('链路超时')
        c.request_stop()
        self.assertTrue(c.stop.is_set())
        self.assertEqual(c.error, '链路超时')
        self.assertEqual(c.stop_context['episode'], 11)
        self.assertEqual(teleop.describe(queue.Full()), 'Full')
        c.error = None
        c.watchdog_code.value = 3
        c.stop_async('未知')
        self.assertIn('界面', c.error)

    def test_route_retry_only_on_timeout(self):
        for exc, calls, stopped in [(socket.timeout(), 2, False),
                                    (RuntimeError('wrong interface'), 1, True)]:
            link = object.__new__(wc.Link)
            link.closed = Mock()
            link.closed.wait.side_effect = [False, True]
            link.cfg = {}
            link.actor = (None, None, None, threading.Event())
            with patch.object(wc, 'assert_wired', side_effect=[exc, None]) as route:
                link.monitor_route()
            self.assertEqual(route.call_count, calls)
            self.assertEqual(link.actor[3].is_set(), stopped)

    def test_invalid_datagram_cannot_refresh_peer(self):
        link = object.__new__(wc.Link)
        link.closed = Mock()
        link.closed.is_set.side_effect = [False, True]
        link.sock = Mock()
        link.peer = ('test', 0)
        link.key = b''
        link.cfg = {}
        link.invalid_packets = 0
        link.peer_seen = NS(value=0.)
        link.boot = link.clock_recovery = None
        link.send = Mock()
        link.actor = None
        with patch.object(wc, 'request_realtime'), patch.object(wc.select, 'select',
                return_value=([1], [], [])), patch.object(wc, 'udp_receive',
                side_effect=[(b'', link.peer), BlockingIOError()]):
            link.run()
        self.assertEqual((link.invalid_packets, link.peer_seen.value), (1, 0))

    def test_enobufs_retries_once_same_packet(self):
        link = object.__new__(wc.Link)
        link.cfg = {}
        link.sock = Mock()
        link.client = 'test'
        link.operation = link.peer = link.boot = None
        link.tx_lock = threading.Lock()
        link.tx_retries = link.sequence = 0
        link.key = b'test'
        err = OSError(errno.ENOBUFS, 'full')
        with patch.object(wc, 'udp_send', side_effect=[err, None]) as send:
            link.send('PING')
            self.assertEqual(send.call_args_list[0], send.call_args_list[1])
        with patch.object(wc, 'udp_send', side_effect=err) as send:
            with self.assertRaises(OSError):
                link.send('PING')
            self.assertEqual(send.call_count, 2)

    @unittest.skipUnless(os.environ.get('DISPLAY'), 'Tk needs a display')
    def test_real_tk_slow_catalog_no_motion(self):
        self._exercise_tk()

    @unittest.skipUnless(os.environ.get('PIPER_TEST_XVFB') == '1', 'requires a private Xvfb display')
    def test_real_tk_space_enter_no_motion(self):
        self._exercise_tk(press_keys=True)

    @unittest.skipUnless(os.environ.get('PIPER_TEST_XVFB') == '1', 'requires a private Xvfb display')
    def test_archive_columns_stay_fixed(self):
        ui = teleop.live_archive_ui
        window = teleop.tk.Tk()
        self.addCleanup(gc.collect)
        self.addCleanup(window.destroy)
        bar = ui.ArchiveBar(window)
        now = time.time()
        for width in (1100, 1500):
            window.geometry('%dx720' % width)
            baseline = None
            for status in (dict(state='waiting', backlog_episodes=0),
                           dict(state='transferring', moved=1023, cat_free=10e9, cat_hevc_verified=1120,
                                current=dict(rel='raw/episode_001855.pending.status.json',
                                             size=100, done=92, mb_s=11.7)),
                           dict(state='paused_recording', backlog_episodes=120, backlog_bytes=10e9),
                           dict(state='verifying', verifying_id=1801, diagnostic_ids=[1768]),
                           dict(state='error', error='断开连接\n' + '很长的路径/' * 80)):
                bar.show(*ui.archive_fields(status, now))
                window.update()
                positions = [(cell.winfo_rootx(), cell.winfo_rooty(), cell.winfo_width(), cell.winfo_height())
                             for cell in [bar.frame, *bar.cells]]
                if baseline is None:
                    baseline = positions
                self.assertEqual(positions, baseline)
                self.assertTrue(all(cell.winfo_ismapped() for cell in bar.cells))
            self.assertIn(status['error'], bar.details.get())

    def _exercise_tk(self, press_keys=False):
        # Prevent a later worker thread from finalizing this Tcl interpreter.
        self.addCleanup(gc.collect)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.json'
            cfg = json.loads((ROOT / 'config.json').read_text())
            cfg.update(data_root=d, storage_host='test', require_usb3=False)
            write_config(path, cfg)
            (Path(d) / 'leader_mount.json').write_text(json.dumps(
                dict(adapter_serial=cfg['adapter_serials'][cfg['leader']], position='left')))
            link = NS(healthy=lambda: True, cfg={'connection_profile':'usb_rndis',
                      'local_ip':'local', 'peer_ip':'peer'}, rtts=[.001])
            with patch.object(teleop, 'ROOT', Path(d)), patch.object(teleop, 'Cameras'), \
                    patch.object(teleop, 'CanReader'), patch.object(teleop, 'get_link', return_value=link), \
                    patch.object(teleop, 'current_profile', return_value='usb_rndis'), \
                    patch.object(teleop.live_archive_ui, 'start'), patch.object(teleop.base_feed_ui, 'start'), \
                    patch.object(teleop, 'Controller') as motion, patch.object(teleop.signal, 'signal'):
                app = teleop.App(cfg, path)
                app.window.withdraw()
                self.assertIn('主臂固定右侧装', app.window.title())
                motion.assert_not_called()
                errors = []
                app.window.report_callback_exception = lambda *args: errors.append(str(args))
                def until(test, seconds=5):
                    deadline = time.monotonic() + seconds
                    while not test() and time.monotonic() < deadline:
                        app.window.update()
                        time.sleep(.004)
                    self.assertTrue(test(), errors)
                try:
                    app.preset_label.set(PRESETS['standard'])
                    app.change_preset()
                    until(lambda: not app.config_pending)
                    self.assertEqual(json.loads(path.read_text())['follow_preset'], 'standard')
                    ctrl = Mock(ready=True, leader_holding=False, home_request=None, error=None,
                                cfg={'mit_assist':{'enabled':False}}, ui_heartbeat=NS(value=0),
                                initial_gripper_raw=1, leader_anchor_source='test')
                    ctrl.stop = threading.Event()
                    ctrl.thread.is_alive.return_value = True
                    app.saved_control = app.control = ctrl
                    app.preset_label.set(PRESETS['door'])
                    app.change_preset()
                    self.assertEqual(app.preset_label.get(), PRESETS['standard'])
                    app.task.set('test')
                    lib = app.library
                    if press_keys:
                        self._press_save_and_enter(app, until, Path(d))
                        motion.assert_not_called()
                        self.assertFalse(errors)
                        return
                    reserve = lib.reserve
                    thread_ids = []
                    def slow():
                        thread_ids.append(threading.get_ident())
                        time.sleep(.75)
                        return reserve()
                    lib.reserve = slow
                    heartbeats = set()
                    def observe():
                        heartbeats.add(ctrl.ui_heartbeat.value)
                        if app.busy:
                            app.window.after(20, observe)
                    def fake_episode(config, task, cameras, controller, episode_id):
                        self.assertEqual(config['follow_preset'], 'standard')
                        raw = Path(d)/'raw'
                        raw.mkdir(exist_ok=True)
                        f = raw / ('episode_%06d.pending.hdf5' % episode_id)
                        with h5py.File(f, 'x') as h:
                            h.attrs['complete'] = True
                            h.create_dataset('action', shape=(3, 7))
                        done = threading.Event()
                        done.set()
                        return NS(done=done, stop=done, discard_requested=False, error=None,
                                  frames=3, quality={'issues':[]}, path=str(f), episode_id=episode_id)
                    with patch.object(teleop, 'Episode', side_effect=fake_episode):
                        app.start_episode()
                        observe()
                        until(lambda: app.session_saved == 1)
                        until(lambda: '今日采集 1' in app.counter.get())
                        self.assertGreaterEqual(len(heartbeats), 5)
                        self.assertNotIn(threading.get_ident(), thread_ids)
                        print('Tk heartbeat during 750ms storage stall:', len(heartbeats))
                        (Path(d)/'raw'/'episode_000001.hdf5').unlink()
                        lib._publish(lib._scan_recordings())
                        until(lambda: '板上保留 0' in app.counter.get())
                        text = app.display_readouts.counter_label.cget('text')
                        print(text)
                        self.assertIn('今日采集 1', text)
                        self.assertIn('本次 1', text)
                        self.assertIn('板上 0', text)
                        app.start_episode()
                        app.end_episode()
                        until(lambda: not app.busy)
                        self.assertEqual(lib.data['episodes'][-1]['status'], 'cancelled')
                    ctrl.thread.is_alive.return_value = False
                    ctrl.guard.is_alive.return_value = False
                    ctrl.ready = False
                    app.preset_label.set(PRESETS['door'])
                    app.change_preset()
                    until(lambda: not app.config_pending)
                    self.assertEqual(json.loads(path.read_text())['follow_preset'], 'door')
                    motion.assert_not_called()
                    self.assertFalse(errors)
                finally:
                    # Don't leak a scheduled tick into the next Tk interpreter.
                    for callback in app.window.tk.call('after', 'info'):
                        app.window.after_cancel(callback)
                    app.close()

    def _press_save_and_enter(self, app, until, folder):
        window = app.window
        window.deiconify()
        window.update()
        window.focus_force()
        until(lambda: window.focus_get() is window)

        def press(key):
            window.event_generate('<KeyPress-%s>' % key)
            window.event_generate('<KeyRelease-%s>' % key)

        def fake_episode(config, task, cameras, controller, episode_id):
            raw = folder / 'raw'
            raw.mkdir(exist_ok=True)
            path = raw / ('episode_%06d.pending.hdf5' % episode_id)
            with h5py.File(path, 'x') as f:
                f.attrs['complete'] = True
                f.create_dataset('action', shape=(3, 7))
            ep = NS(controller=controller, task=task, started=time.monotonic(),
                    done=threading.Event(), stop=threading.Event(), discard_requested=False,
                    error=None, frames=3, quality={'issues':[]}, path=str(path), episode_id=episode_id,
                    thread=Mock())
            def finish(reason=None):
                ep.stop.set()
                window.after(100, ep.done.set)
            ep.finish = finish
            return ep

        with patch.object(teleop, 'Episode', side_effect=fake_episode) as create:
            lamp = app.display_readouts.lamp
            self.assertIsNotNone(lamp)
            until(lambda: lamp.phase == '跟随中')
            buttons = lambda: tuple(str(b['state']) for b in (app.start_button, app.record_button, app.save_button,
                                                              app.discard_button, app.stop_button))
            until(lambda: buttons() == ('disabled', 'normal', 'disabled', 'disabled', 'normal'))
            place = app.record_button.winfo_x()
            self.assertLess(lamp.winfo_rooty(), app.start_button.winfo_rooty())
            self.assertEqual(lamp.winfo_rootx(), app.start_button.winfo_rootx())
            press('Return')
            self.assertEqual(lamp.phase, '准备录制')
            until(lambda: app.episode is not None)
            self.assertEqual(lamp.phase, '录制中')
            until(lambda: buttons() == ('disabled', 'disabled', 'normal', 'normal', 'normal'))
            self.assertEqual(app.record_button.winfo_x(), place)
            centre = lamp.icon.width() // 2
            rgb = lamp.tk.call(str(lamp.icon), 'get', centre, centre)
            self.assertEqual(lamp.itemcget(lamp.title, 'fill'), '#%02x%02x%02x' % tuple(rgb))
            self.assertIn('000001', lamp.itemcget(lamp.detail, 'text'))
            self.assertIn('3 帧', lamp.itemcget(lamp.metrics, 'text'))
            press('space')
            self.assertEqual(lamp.phase, '保存中')
            press('Return')
            press('Return')
            self.assertEqual(lamp.phase, '下一条已排队')
            self.assertEqual(create.call_count, 1)
            until(lambda: app.session_saved == 1 and create.call_count == 2)
            self.assertEqual(app.episode.episode_id, 2)
            self.assertEqual(lamp.phase, '录制中')
            press('space')
            press('KP_Enter')
            self.assertIn('排队', app.status.get())
            press('BackSpace')
            self.assertEqual(lamp.phase, '保存中')
            until(lambda: app.session_saved == 2 and not app.busy)
            self.assertEqual(lamp.phase, '跟随中')
            self.assertEqual(create.call_count, 2)
            self.assertEqual([row['status'] for row in app.library.data['episodes']],
                             ['accepted', 'accepted'])


if __name__ == '__main__':
    unittest.main()
