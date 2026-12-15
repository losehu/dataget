"""ARM offline tests. Mock all hardware. Keyboard events use an isolated Xvfb window."""
import errno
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
from unittest.mock import Mock, patch

import h5py

from collector_support import PRESETS, follow_settings, write_config
from collector_layout import compact_counter
import control
import teleop
import wired_client as wc

ROOT = Path(__file__).resolve().parent


class DoorTests(unittest.TestCase):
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

    def _exercise_tk(self, press_keys=False):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.json'
            cfg = json.loads((ROOT / 'config.json').read_text())
            cfg.update(data_root=d, storage_host='test', require_usb3=False)
            write_config(path, cfg)
            link = NS(healthy=lambda: True, cfg={'connection_profile':'usb_rndis',
                      'local_ip':'local', 'peer_ip':'peer'}, rtts=[.001])
            with patch.object(teleop, 'ROOT', Path(d)), patch.object(teleop, 'Cameras'), \
                    patch.object(teleop, 'CanReader'), patch.object(teleop, 'get_link', return_value=link), \
                    patch.object(teleop, 'current_profile', return_value='usb_rndis'), \
                    patch.object(teleop.live_archive_ui, 'start'), patch.object(teleop.base_feed_ui, 'start'), \
                    patch.object(teleop, 'Controller') as motion, patch.object(teleop.signal, 'signal'):
                app = teleop.App(cfg, path)
                app.window.withdraw()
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
                        until(lambda: '累计采集 1' in app.counter.get())
                        self.assertGreaterEqual(len(heartbeats), 5)
                        self.assertNotIn(threading.get_ident(), thread_ids)
                        print('Tk heartbeat during 750ms storage stall:', len(heartbeats))
                        (Path(d)/'raw'/'episode_000001.hdf5').unlink()
                        lib._publish(lib._scan_recordings())
                        until(lambda: '板上保留 0' in app.counter.get())
                        text = app.display_readouts.counter_label.cget('text')
                        print(text)
                        self.assertIn('累计采集 1', text)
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
            press('Return')
            until(lambda: app.episode is not None)
            press('space')
            press('Return')
            press('Return')
            self.assertEqual(create.call_count, 1)
            until(lambda: app.session_saved == 1 and create.call_count == 2)
            self.assertEqual(app.episode.episode_id, 2)
            press('space')
            press('KP_Enter')
            self.assertIn('排队', app.status.get())
            press('BackSpace')
            until(lambda: app.session_saved == 2 and not app.busy)
            self.assertEqual(create.call_count, 2)
            self.assertEqual([row['status'] for row in app.library.data['episodes']],
                             ['accepted', 'accepted'])


if __name__ == '__main__':
    unittest.main()
