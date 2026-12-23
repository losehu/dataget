"""Exercise both sides of the real control IPC with a simulated arm on Linux.

The only sockets here are the private parent/child IPC sockets. The test
substitutes its own worker entry point before constructing ProcessLink.
"""
from collections import deque
from contextlib import ExitStack
import ctypes
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch


NETWORK = dict(connection_profile='wifi', interface='sim0', local_ip='192.0.2.1',
               peer_ip='192.0.2.2', control_port=32001, video_port=32002)
COLLECTOR = dict(leader='simcan', follower='netcan0', follow_preset='standard',
                 adapter_serials={'simcan': 'sim-master', 'netcan0': 'sim-follower'},
                 remote_adapter_serial='sim-follower', record_on_nvidia=True,
                 connection_profile='wifi', control_hz=120, cameras=[],
                 gripper_effort=500, max_joint_speed_deg_s=60,
                 max_gripper_speed_m_s=.03, max_tracking_error_deg=15)


def forbidden(*args, **kwargs):
    raise AssertionError('hardware access in isolated IPC test')


def isolate(stack):
    import hardware
    import wired_client as client
    stack.enter_context(patch.multiple(client, config=lambda: dict(NETWORK),
                                       key_bytes=lambda cfg: bytes(32), assert_wired=lambda cfg: None,
                                       udp_socket=forbidden, open_bus=forbidden,
                                       send_stop=forbidden, udp_send=forbidden))
    stack.enter_context(patch.multiple(hardware, open_bus=forbidden, transmit=forbidden,
                                       emergency=lambda channels: []))


class FakeController:
    """Generate timestamped test rows; no CAN sockets or command encoder."""
    def __init__(self, cfg, leader, follower, cameras, *, owner):
        import hardware
        self.owner = owner
        self.cfg = dict(cfg, mit_assist={'enabled': False})
        self.home_cfg = {'enabled': False}
        self.home_request = self.error = self.episode = self.mount_check = None
        self.stop_context = {}
        self.initial_gripper_raw = -123
        self.leader_holding = False
        self.leader_anchor_source = 'simulation'
        self.phase = 'simulated'
        owner.leader_rest = 7 if cfg.get('sim_leader_resting') else 0
        self.ready = True
        self.history = deque(maxlen=500)
        self.lock = threading.Lock()
        self.stop, self.closed, self.armed = (threading.Event() for _ in range(3))
        self.armed.set()
        self.heartbeat = NS(value=time.monotonic())
        self.ui_heartbeat = NS(value=owner.heartbeat())
        self.watchdog_code = NS(value=0)
        # Exercise the existing watchdog logic without spawning an unmocked
        # hardware process. The UI timestamp must come from the parent.
        self.guard = threading.Thread(target=hardware.watchdog, daemon=True,
            args=(os.getppid(), self.heartbeat, self.ui_heartbeat, self.armed,
                  self.stop, self.closed, (), None, self.watchdog_code))
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.guard.start()
        self.thread.start()

    def run(self):
        try:
            while not self.stop.wait(1/120):
                stamp = time.monotonic()
                self.heartbeat.value = stamp
                with self.lock:
                    self.history.append(dict(t=stamp, t_send=stamp, cat_sent=stamp+1,
                                             worker=os.getpid()))
        finally:
            if self.watchdog_code.value == 3:
                self.error = '看门狗：采集界面心跳超过 600 ms'
            self.ready = False
            self.closed.set()

    def stop_async(self, reason):
        if not self.error:
            self.phase = 'spared' if self.owner.spare_leader else 'both'
        self.error = self.error or reason
        self.stop.set()

    request_stop = stop_async

    def close(self):
        self.stop_async('close simulation')
        self.thread.join(1)
        self.guard.join(1)


def run_child(fd, shared_fd, parent_pid):
    def audit(event, args):
        if event == 'socket.__new__' and args[1] not in (-1, socket.AF_UNIX):
            forbidden()

    sys.addaudithook(audit)
    import wired_client as client
    import hardware
    import control
    import motion_process
    meta = dict(async_follow_v1=True, bitrate=1000000, serial='sim-follower',
                gripper_limit=500, connection_profile='wifi')
    fake = NS(cfg=dict(NETWORK), lock=threading.Lock(), receivers=set(), boot='simulation',
              metadata=meta, last_status={}, route_error=None, error=None, actor=None,
              key=bytes(32), clock=NS(offset=1., uncertainty=.0001),
              rtts=deque([1.]), healthy=lambda: True, require_ready=lambda *a: meta,
              close=lambda: None)
    with ExitStack() as stack:
        isolate(stack)
        stack.enter_context(patch.object(client, 'get_link', lambda: fake))
        stack.enter_context(patch.object(control, 'Controller', FakeController))
        stack.enter_context(patch.object(hardware, 'CanReader',
            lambda channel: NS(channel=channel, error=None, close=lambda: None)))
        motion_process.serve(fd, shared_fd, parent_pid)


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux subprocess and shared memory')
class MotionProcessTests(unittest.TestCase):
    def setUp(self):
        import motion_process
        stack = ExitStack()
        self.addCleanup(stack.close)
        isolate(stack)
        original = subprocess.Popen

        def simulate(args, **kwargs):
            # Reject any other command, even if it would have launched a
            # desktop, a CAN setup script or another controller process.
            self.assertEqual(Path(args[2]).name, 'teleop.py')
            self.assertEqual(args[3], '--control-worker')
            proc = original([*args[:2], str(Path(__file__).resolve()), *args[3:]], **kwargs)
            self.addCleanup(self.reap, proc)
            return proc

        stack.enter_context(patch.object(subprocess, 'Popen', simulate))
        self.link = motion_process.ProcessLink()
        self.addCleanup(self.link.close)
        self.wait(self.link.healthy, timeout=6)
        self.assertNotEqual(self.link.process.pid, os.getpid())

    @staticmethod
    def reap(proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=3)

    def wait(self, check, *, beat=None, timeout=2.):
        deadline = time.monotonic()+timeout
        while not check():
            if time.monotonic() >= deadline:
                self.fail('worker timeout: '+str((self.link.process.poll(),
                                self.link.error, getattr(beat, 'error', None))))
            if beat is not None:
                beat.ui_heartbeat.value = time.monotonic()
            time.sleep(.01)

    def start(self):
        ctrl = self.link.start_controller(dict(COLLECTOR))
        self.wait(lambda: ctrl.ready and len(ctrl.history) >= 3, beat=ctrl)
        self.assertEqual(ctrl.history[-1]['worker'], self.link.process.pid)
        return ctrl

    def test_parent_gil_stall_preserves_live_samples_and_exact_stamps(self):
        ctrl = self.start()
        received = []
        done = threading.Event()
        episode = NS(episode_id=23, stop=done, append_raw=received.append,
                     dropped_samples=0, finish=lambda *a: done.set())
        ctrl.episode = episode
        self.wait(lambda: len(received) >= 3, beat=ctrl)
        # PyDLL retains this interpreter's GIL while the child continues to run.
        stall = ctypes.PyDLL(None).usleep
        stall.argtypes = [ctypes.c_uint]
        start = time.monotonic()
        ctrl.ui_heartbeat.value = start
        self.assertEqual(stall(230000), 0)
        end = time.monotonic()
        self.wait(lambda: received[-1]['t'] > end, beat=ctrl)
        with ctrl.lock:
            rows = [r for r in ctrl.history if start < r['t'] < end]
        self.assertGreaterEqual(len(rows), 10)
        self.assertTrue(all(a['t'] < b['t'] for a, b in zip(rows, rows[1:])))
        self.assertTrue(all(r['cat_sent'] == r['t']+1 for r in rows))
        self.assertEqual([r['cat_sent'] for r in rows],
                         [r['cat_sent'] for r in received if start < r['t'] < end])
        self.assertTrue(ctrl.ready)
        ctrl.episode = None
        ctrl.close()

    def test_blocked_snapshot_reader_does_not_report_a_peer_timeout(self):
        ctrl = self.start()
        # The archive/preview process can be late reading local snapshots
        # even as the independent UDP listener keeps getting valid replies.
        with self.link.lock:
            ctrl.ui_heartbeat.value = time.monotonic()
            time.sleep(.40)
            self.assertGreater(time.monotonic()-self.link.updated,
                               self.link.timing['peer_timeout'])
            self.assertTrue(self.link.healthy())
            ctrl.ui_heartbeat.value = time.monotonic()
        self.assertTrue(ctrl.ready)
        ctrl.close()

    def test_preroll_to_live_handoff_has_no_gap_or_duplicates(self):
        ctrl = self.start()
        initial = ctrl.history[-1]['t']
        received = []
        stop = threading.Event()
        ep = NS(episode_id=24, stop=stop, finish=lambda *a: stop.set(),
                append_raw=received.append, preroll_t=initial, dropped_samples=0)
        self.wait(lambda: ctrl.history[-1]['t'] > initial+.05, beat=ctrl)
        ctrl.episode = ep
        self.wait(lambda: received and received[-1]['t'] > initial+.12, beat=ctrl)
        ctrl.episode = None
        with ctrl.lock:
            target = [r['cat_sent'] for r in ctrl.history if initial < r['t'] <= initial+.1]
        self.assertTrue(target)
        self.assertEqual([r['cat_sent'] for r in received if r['t'] <= initial+.1], target)
        ctrl.close()

    def test_cancel_reaches_worker_even_when_snapshot_reader_is_blocked(self):
        ctrl = self.start()
        with self.link.lock:
            ctrl.ui_heartbeat.value = time.monotonic()
            time.sleep(.03)
            requested = time.monotonic()
            ctrl.request_stop('operator stop')
            time.sleep(.20)
        self.wait(lambda: not ctrl.thread.is_alive())
        self.assertLess(ctrl.history[-1]['t']-requested, .1)
        self.assertFalse(ctrl.ready)

    def test_only_escape_spares_a_resting_leader(self):
        for reason, phase in ((None, 'spared'), ('记录失败', 'both'),
                              ('LubanCat 保存失败：腕部相机（cam0，USB 7-1.1）采集进程已退出', 'spared')):
            with self.subTest(reason=reason):
                self.assertFalse(self.link.leader_resting)
                ctrl = self.link.start_controller(dict(COLLECTOR, sim_leader_resting=True))
                self.wait(lambda: ctrl.ready and self.link.leader_resting, beat=ctrl)
                ctrl.request_stop(*([reason] if reason else []))
                self.wait(lambda: not ctrl.thread.is_alive())
                self.assertEqual(ctrl.phase, phase)
                # The simulated bus cannot be queried while idle, so the worker
                # must stop treating this leader as known to be healthy.
                self.wait(lambda: not self.link.leader_resting)

    def test_manual_setup_forgets_resting_leader(self):
        ctrl = self.link.start_controller(dict(COLLECTOR, sim_leader_resting=True))
        self.wait(lambda: ctrl.ready and self.link.leader_resting, beat=ctrl)
        self.link.forget_leader_rest()
        self.assertFalse(self.link.leader_resting)
        ctrl.close()

    def test_background_receiver_cannot_refresh_ui_heartbeat(self):
        ctrl = self.start()
        last_tick = time.monotonic()
        ctrl.ui_heartbeat.value = last_tick
        # Leave the IPC receiver alive, but stop touching the UI heartbeat.
        self.wait(lambda: not ctrl.thread.is_alive(), timeout=1.8)
        self.assertGreater(time.monotonic()-last_tick, .53)
        self.assertTrue(ctrl.stop.is_set())
        self.assertFalse(ctrl.ready)
        self.assertTrue(ctrl.error)

    def test_stop_and_explicit_restart_do_not_mix_samples(self):
        first = self.start()
        with self.assertRaises(RuntimeError):
            self.link.start_controller(dict(COLLECTOR))
        first.request_stop('operator stop')
        self.wait(lambda: not first.thread.is_alive() and not first.guard.is_alive())
        self.assertFalse(first.ready)
        cutoff = time.monotonic()
        second = self.start()
        self.assertTrue(first.stop.is_set())
        self.assertGreater(second.history[0]['t'], cutoff)
        self.assertLess(first.history[-1]['t'], cutoff)
        current = second.ui_heartbeat.value
        first.ui_heartbeat.value = 0.
        second.update(dict(id=first.generation, failed='late failure from previous session'))
        self.assertEqual(second.ui_heartbeat.value, current)
        self.assertTrue(second.ready)
        second.close()

    def test_desktop_cannot_forward_motion_commands(self):
        for kind, frames in [('CMD', [[0x151, '010164ad00000000']]),
                             ('TARGET', []), ('CLAIM', [])]:
            with self.assertRaises(RuntimeError):
                self.link.rpc(kind, frames=frames)
        ctrl = self.start()
        with self.assertRaises(RuntimeError):
            self.link.rpc('CMD', frames=[[0x4AF, '0100000000000000']])
        self.assertFalse(ctrl.stop.is_set())
        ctrl.close()

    def test_worker_death_stops_session_without_automatic_rearm(self):
        ctrl = self.start()
        worker = self.link.process
        worker.kill()
        worker.wait(timeout=2)
        self.wait(lambda: ctrl.stop.is_set() and not ctrl.thread.is_alive())
        self.assertFalse(ctrl.ready)
        self.assertFalse(self.link.healthy())
        self.assertIs(self.link.process, worker)
        self.assertTrue(ctrl.error)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--control-worker']:
        run_child(*map(int, sys.argv[2:]))
    else:
        unittest.main()
