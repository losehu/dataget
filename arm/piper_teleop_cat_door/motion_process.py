"""Ghn desktop motion worker. Exactly one owner of the paired UDP session.

Only private inherited descriptors are used. The desktop consumes snapshots
and confirmed samples. Neither recording nor rendering is on the command path.
"""
from collections import deque
import gc
import mmap
from multiprocessing.connection import Connection
import os
from pathlib import Path
import queue
import socket
import subprocess
import sys
import threading
import time

import wired_client as wc
from operator_messages import camera_fault
from link_timing import timing

ROOT = Path(__file__).resolve().parent
OPERATOR_STOP = '操作员停止'
SIZE = mmap.PAGESIZE
# SPARE: generation stopped by the operator (Esc) or a dropped camera, not another fault or close.
# REST: interface index of a leader known to be in healthy native drag mode, else 0.
UI, CANCEL, EPISODE, PEER, DRAINED, SPARE, REST = range(7)


class ClockView:
    offset = 0.
    uncertainty = float('inf')

    def local(self, stamp):
        return stamp - self.offset


class DesktopHeartbeat:
    def __init__(self, link, generation):
        self.link, self.generation = link, generation

    @property
    def value(self):
        return self.link.words[UI]

    @value.setter
    def value(self, value):
        if self.link.generation == self.generation and not self.link.closed.is_set():
            self.link.words[UI] = value


class ProcessController:
    """UI-side endpoint. It has no motion RPC and never renews its own heartbeat."""
    def __init__(self, link, cfg):
        self.link, self.cfg = link, dict(cfg)
        self.generation = link.generation
        self.home_cfg = dict(cfg.get('home_plan', {}))
        self.home_request = self.mount_check = self.error = self._episode = None
        self.home_id = None
        self.stop_context = {}
        self.leader_anchor_source = 'native_control_frames'
        self.ready = self.leader_holding = False
        self.initial_gripper_raw = None
        self.phase = '控制进程正在核对双臂和相机'
        self.stop, self.finished = threading.Event(), threading.Event()
        self.lock, self.history = threading.Lock(), deque(maxlen=500)
        # Setup and transport switches remain inhibited until BOTH the
        # control thread and the actual watchdog process have exited.
        self.thread = self.guard = self
        self.ui_heartbeat = DesktopHeartbeat(link, self.generation)
        self.ui_heartbeat.value = time.monotonic()
        link.words[EPISODE] = 0

    def is_alive(self):
        return not self.finished.is_set()

    @property
    def episode(self):
        return self._episode

    @episode.setter
    def episode(self, ep):
        with self.lock:
            self._episode = ep
            # An ACK batch can arrive between the recorder's pre-roll
            # snapshot and attachment. Preserve those rows exactly once.
            if ep is not None and hasattr(ep, 'preroll_t'):
                for sample in self.history:
                    if sample['t'] > ep.preroll_t:
                        ep.append_raw(sample)
        if self.link.generation == self.generation and not self.link.closed.is_set():
            self.link.words[EPISODE] = getattr(ep, 'episode_id', 0) or 0

    def approve_home(self, request, approved):
        if request is self.home_request and request is not None and not self.stop.is_set():
            self.link.command(('home', self.generation, self.home_id, bool(approved)))

    def request_stop(self, reason=OPERATOR_STOP):
        if not self.finished.is_set():
            self.error = self.error or reason
            self.stop.set()
            self.ready = False
            if self.link.generation == self.generation and not self.link.closed.is_set():
                if reason == OPERATOR_STOP or camera_fault(reason):
                    self.link.words[SPARE] = self.generation
                # Independent of the snapshot socket, even if its buffers are full.
                self.link.words[CANCEL] = self.generation
                # Give an in-flight command a short opportunity to finish.
                # Never hold up the independent emergency path on a dead worker.
                end = time.monotonic()+.025
                while (self.link.words[DRAINED] < self.generation and not self.link.disconnected.is_set()
                       and time.monotonic() < end):
                    time.sleep(.001)

    def finish(self, reason):
        self.request_stop(self.error or reason or '控制进程结束')
        self.home_request = None
        ep = self.episode
        try:
            if ep is not None and not ep.stop.is_set():
                ep.finish(self.error)
        finally:
            self.finished.set()

    def close(self):
        self.request_stop('采集窗口关闭')
        if not self.finished.wait(3):
            from hardware import emergency
            emergency((self.cfg['leader'], self.cfg['follower']))

    def update(self, status):
        if self.finished.is_set() or status['id'] != self.generation:
            return
        if 'failed' in status:
            self.finish(status['failed'])
            return
        for key in ('initial_gripper_raw', 'leader_holding', 'leader_anchor_source',
                    'mount_check', 'phase', 'stop_context', 'home_cfg'):
            setattr(self, key, status[key])
        self.cfg['mit_assist'] = status['mit']
        if self.home_id != status['home_id']:
            self.home_id = status['home_id']
            self.home_request = status.get('home')
        for row in status['rows']:
            with self.lock:
                self.history.append(row)
                ep = self.episode
            if ep is not None and not ep.stop.is_set():
                ep.append_raw(row)
        if status['error']:
            self.error = self.error or status['error']
        if status['stopped']:
            self.stop.set()
        self.ready = status['ready'] and not self.stop.is_set()
        if status['finished']:
            self.finish(status['error'])


class ProcessLink:
    """Passive view of the child-owned Link for the existing readers and preview."""
    def __init__(self):
        self.cfg = wc.config()
        self.peer = (self.cfg['peer_ip'], self.cfg['control_port'])
        self.key = wc.key_bytes(self.cfg)
        self.timing = timing(self.cfg['connection_profile'])
        self.clock = ClockView()
        self.lock, self.tx = threading.RLock(), threading.Lock()
        self.receivers = set()
        self.rtts = deque(maxlen=200)
        self.metadata = self.last_error = self.route_error = self.error = self.boot = None
        self.last_status = {}
        self.actor = self.stream = self.clock_recovery = None
        self.closed, self.disconnected = threading.Event(), threading.Event()
        self.probe_done = threading.Event()
        self.updated = self.generation = self.probe_id = 0
        self.online = False
        self.control = None
        parent, child = socket.socketpair()
        self.conn = Connection(parent.detach())
        fd = os.memfd_create('piper-operator', os.MFD_CLOEXEC)
        try:
            os.ftruncate(fd, SIZE)
            self.shm = mmap.mmap(fd, SIZE)
            self.words = memoryview(self.shm).cast('d')
            self.process = subprocess.Popen(
                [sys.executable, '-u', 'teleop.py', '--control-worker', str(child.fileno()),
                 str(fd), str(os.getpid())], cwd=str(ROOT), stdin=subprocess.DEVNULL,
                close_fds=True, pass_fds=(child.fileno(), fd))
        except BaseException:
            self.conn.close()
            raise
        finally:
            child.close()
            os.close(fd)
        self.reader = threading.Thread(target=self.receive, name='motion-snapshots', daemon=True)
        self.reader.start()

    def healthy(self):
        if self.closed.is_set() or self.disconnected.is_set() or self.metadata is None:
            return False
        peer = self.words[PEER]
        return (peer > 0 and self.process.poll() is None
                and 0 <= time.monotonic()-peer <= self.timing['peer_timeout'])

    @property
    def leader_resting(self):
        """The worker left the leader in native drag mode and still sees it alive."""
        return (not self.closed.is_set() and not self.disconnected.is_set()
                and self.process.poll() is None and self.words[REST] > 0)

    def forget_leader_rest(self):
        """A manual setup command may change the leader: the next start must reset it."""
        if not self.closed.is_set():
            self.words[REST] = 0.

    def require_ready(self, timeout=3):
        until = time.monotonic()+timeout
        while time.monotonic() < until:
            if self.healthy():
                return self.metadata
            if self.disconnected.wait(.01):
                break
        raise RuntimeError('控制进程未就绪：' + (self.error or self.route_error or '等待从臂连接'))

    def command(self, data):
        with self.tx:
            if self.disconnected.is_set() or self.closed.is_set():
                raise RuntimeError('控制进程已退出，请重新打开采集')
            self.conn.send(data)

    def start_controller(self, cfg):
        if not self.healthy() or not self.boot:
            raise RuntimeError('控制进程与从臂连接尚未就绪')
        if self.control is not None and self.control.is_alive():
            raise RuntimeError('上一轮跟随仍在退出')
        self.generation += 1
        ctrl = ProcessController(self, cfg)
        self.control = ctrl
        try:
            self.command(('start', self.generation, self.boot, dict(cfg), time.monotonic()))
        except Exception as exc:
            ctrl.finish(str(exc))
            raise
        return ctrl

    def rpc(self, kind, *, follow=False, frames=(), **fields):
        # Only the idle, operator-triggered remote firmware probe is supported.
        if (kind != 'CMD' or follow or fields or frames != [[0x4AF, '0100000000000000']]
                or (self.control and self.control.is_alive())):
            raise RuntimeError('采集界面禁止直接发送从臂控制指令')
        self.probe_id += 1
        self.probe_done.clear()
        self.command(('probe', self.probe_id))
        if not self.probe_done.wait(1) or self.disconnected.is_set():
            raise RuntimeError('从臂固件查询超时')
        if self.probe_error:
            raise RuntimeError(self.probe_error)
        return self.probe_result

    def receive(self):
        problem = '控制进程通信中断，已停止跟随，请重新打开采集'
        try:
            while not self.closed.is_set():
                data = self.conn.recv()
                if 'fatal' in data:
                    problem = data['fatal']
                    break
                if 'probe' in data:
                    if data['probe'] == self.probe_id:
                        self.probe_result, self.probe_error = data['result'], data['error']
                        self.probe_done.set()
                    continue
                self.clock.offset, self.clock.uncertainty = data['clock']
                self.boot, self.metadata = data['boot'], data['metadata']
                self.last_status, self.rtts = data['status'], data['rtts']
                self.error, self.route_error = data['error'], data['route_error']
                self.updated, self.online = data['stamp'], data['online']
                with self.lock:
                    receivers = tuple(self.receivers)
                for frame in data['frames']:
                    for receiver in receivers:
                        try:
                            receiver.put_nowait(frame)
                        except queue.Full:
                            try:
                                receiver.get_nowait()
                            except queue.Empty:
                                pass
                            receiver.put_nowait(frame)
                if self.control is not None and data['control'] is not None:
                    self.control.update(data['control'])
        except (OSError, EOFError):
            pass
        except Exception as exc:
            problem += ' (' + str(exc) + ')'
        finally:
            self.disconnected.set()
            self.probe_done.set()
            self.error = problem
            ctrl = self.control
            if ctrl is not None and ctrl.is_alive():
                ctrl.request_stop(problem)
                from hardware import emergency
                try:
                    emergency((ctrl.cfg['leader'], ctrl.cfg['follower']))
                finally:
                    ctrl.finish(problem)

    def close(self):
        if self.closed.is_set():
            return
        if self.control is not None and self.control.is_alive():
            self.control.close()
        try:
            self.command(('close',))
        except (RuntimeError, OSError):
            pass
        self.closed.set()
        try:
            self.process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            # The independent guard still observes its parent's death.
            self.process.terminate()
            self.process.wait(timeout=3)
        self.reader.join(1)
        self.conn.close()
        self.words.release()
        self.shm.close()


class Owner:
    def __init__(self, words, pid, generation):
        self.words, self.pid, self.generation = words, pid, generation

    def heartbeat(self):
        return self.words[UI]

    @property
    def episode_id(self):
        return int(self.words[EPISODE]) or None

    @property
    def spare_leader(self):
        return self.words[SPARE] >= self.generation

    @property
    def leader_rest(self):
        return int(self.words[REST])

    @leader_rest.setter
    def leader_rest(self, ifindex):
        self.words[REST] = ifindex

    def assert_live(self):
        if os.getppid() != self.pid:
            raise RuntimeError('采集窗口进程已退出')
        if self.words[CANCEL] >= self.generation:
            raise RuntimeError(OPERATOR_STOP)
        stamp = self.heartbeat()
        if not 0 <= time.monotonic()-stamp <= .6:
            raise RuntimeError('看门狗：采集界面心跳超过 600 ms')


class Session:
    def __init__(self, generation, boot, cfg, stamp, worker):
        self.generation = generation
        self.owner = Owner(worker.words, worker.parent, generation)
        self.owner.assert_live()
        self.last_t = float('-inf')
        self.dialog, self.token = None, 0
        self.readers = []
        self.finished = False
        link = worker.link
        self.local_recording = (getattr(link, "last_status", {}).get("acquisition") or {}).get("local_record_v1") is True
        if (not cfg.get('record_on_nvidia') or cfg['follower'] != 'netcan0'
                or cfg['connection_profile'] != link.cfg.get('connection_profile')
                or not link.healthy() or boot != link.boot
                or not 0 <= time.monotonic()-stamp <= .6):
            raise RuntimeError('连接或现场状态已有变化，请重新确认后再启动')
        from hardware import CanReader
        from wired_cameras import Cameras
        from control import Controller
        # No second video socket. Use the exact same authenticated acquisition
        # gate as the desktop, reading the worker's own fresh UDP status.
        class CaptureHealth:
            capture_snapshot = Cameras.capture_snapshot
            require_capture_ready = Cameras.require_capture_ready
        cameras = CaptureHealth()
        cameras.cfg = cfg
        import follow_gate
        self.archive_gate = follow_gate.hold()
        try:
            for name in ('leader', 'follower'):
                self.readers.append(CanReader(cfg[name]))
            self.owner.assert_live()
            self.controller = Controller(cfg, *self.readers, cameras, owner=self.owner)
        except BaseException:
            self.close_readers()
            raise

    def close_readers(self):
        for reader in self.readers:
            reader.close()
        self.readers.clear()
        gate = getattr(self,'archive_gate',None)
        if gate is not None:
            gate.close()

    def service(self):
        c = self.controller
        # Copy the original Tk timestamp, never the time of this poll.
        c.ui_heartbeat.value = self.owner.heartbeat()
        if self.owner.words[CANCEL] >= self.generation and self.owner.words[DRAINED] < self.generation:
            c.request_stop(OPERATOR_STOP)
            self.owner.words[DRAINED] = self.generation
        elif not c.stop.is_set():
            try:
                self.owner.assert_live()
            except RuntimeError as error:
                c.stop_async(str(error))
        if not c.thread.is_alive() and not c.guard.is_alive():
            self.close_readers()
            self.finished = True

    def snapshot(self):
        c = self.controller
        finished = self.finished
        with c.lock:
            # Board-local capture needs no per-cycle IPC to the GUI.
            history = [] if self.local_recording else list(c.history)
        # The publisher may sleep on IPC; the motor and UDP threads never
        # wait for it. A lost interval must be reported, not silently joined.
        if history and self.last_t != float('-inf') and history[0]['t'] > self.last_t:
            raise RuntimeError('采集进程未及时读取控制样本，时间线不完整')
        rows = []
        for row in reversed(history):
            if row['t'] <= self.last_t:
                break
            rows.append(row)
        if rows:
            self.last_t = rows[0]['t']
            rows.reverse()
        state = dict(id=self.generation, finished=finished, stopped=c.stop.is_set(), rows=rows,
                     ready=c.ready, phase=c.phase, error=c.error, stop_context=c.stop_context,
                     initial_gripper_raw=c.initial_gripper_raw, leader_holding=c.leader_holding,
                     leader_anchor_source=c.leader_anchor_source, mount_check=c.mount_check,
                     home_cfg=c.home_cfg, mit=c.cfg['mit_assist'])
        request = c.home_request
        if request is not self.dialog:
            self.token += 1
            self.dialog = request
            if request is not None:
                state['home'] = {k:v for k,v in request.items() if k != 'plan'}
        state['home_id'] = self.token if request is not None else None
        return state


class Worker:
    def __init__(self, conn, words, parent):
        self.conn, self.words, self.parent = conn, words, parent
        self.link = wc.get_link()
        self.session = None
        self.generation = 0
        self.rest_probe = None
        self.replies = queue.Queue(maxsize=8)
        self.shutdown = threading.Event()
        self.frames = queue.Queue(maxsize=1024)
        with self.link.lock:
            self.link.receivers.add(self.frames)

    def command(self, args):
        kind = args[0]
        current = self.session
        active = current is not None and not current.finished
        if kind == 'close':
            self.shutdown.set()
        elif kind == 'start':
            _, generation, boot, cfg, stamp = args
            if type(generation) is not int or generation != self.generation+1 or active:
                raise RuntimeError('禁止接管未结束的跟随会话')
            self.generation = generation
            self.end_rest_probe()
            try:
                self.session = Session(generation, boot, cfg, stamp, self)
            except Exception as error:
                self.replies.put_nowait(dict(control=dict(id=generation, failed=str(error) or type(error).__name__)))
        elif kind == 'home':
            _, generation, token, decision = args
            if (active and generation == current.generation and current.token == token
                    and current.dialog is not None and type(decision) is bool):
                current.owner.assert_live()
                current.controller.approve_home(current.dialog, decision)
        elif kind == 'probe':
            result = error = None
            try:
                if active:
                    raise RuntimeError('跟随中禁止手动查询固件')
                result = self.link.rpc('CMD', frames=[[0x4AF, '0100000000000000']])
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            self.replies.put_nowait(dict(probe=args[1], result=result, error=error))
        else:
            raise RuntimeError('未知控制请求')

    def end_rest_probe(self):
        if self.rest_probe is not None:
            self.rest_probe[0].stop.set()   # never wait for its thread on this loop
            self.rest_probe = None

    def watch_resting_leader(self):
        """Between sessions, a power cycle must not pass for a leader left in drag mode."""
        if self.words[REST] <= 0 or self.session is None or not self.session.finished:
            self.end_rest_probe()
            return
        now = time.monotonic()
        if self.rest_probe is None:
            from hardware import FirmwareHeartbeat
            self.rest_probe = FirmwareHeartbeat(self.session.controller.cfg['leader']), now
        probe, since = self.rest_probe
        if probe.error or now-max(since, probe.last_response) > 1.:
            self.words[REST] = 0.
            self.end_rest_probe()
            print('主臂在线查询中断，下次回位前会先复位主臂', flush=True)

    def publish(self):
        link = self.link
        last_finished = 0
        try:
            while not self.shutdown.wait(.012):
                # A snapshot contains a bounded batch of feedback. Never send
                # video, recorder files or CAN commands through this channel.
                latest, query = {}, []
                for _ in range(1024):
                    try:
                        f = self.frames.get_nowait()
                    except queue.Empty:
                        break
                    if f.arbitration_id == 0x4AF:
                        query.append(f)
                    else:
                        latest[f.arbitration_id] = f
                current = self.session
                control = None
                if current is not None and current.generation > last_finished:
                    control = current.snapshot()
                    if control['finished']:
                        last_finished = current.generation
                while not self.replies.empty():
                    reply = self.replies.get_nowait()
                    if 'probe' in reply:
                        self.conn.send(reply)
                    else:
                        control = reply['control']
                self.conn.send(dict(stamp=time.monotonic(), online=link.healthy(),
                                    boot=link.boot, metadata=link.metadata,
                                    status=link.last_status, rtts=link.rtts.copy(),
                                    clock=(link.clock.offset, link.clock.uncertainty),
                                    error=link.error, route_error=link.route_error,
                                    frames=list(latest.values()) + query, control=control))
        except (OSError, EOFError):
            pass
        finally:
            self.shutdown.set()

    def run(self):
        publisher = threading.Thread(target=self.publish, name='motion-publisher', daemon=True)
        publisher.start()
        try:
            while not self.shutdown.is_set() and os.getppid() == self.parent:
                seen = getattr(self.link, 'peer_seen', None)
                stamp = seen.value if seen is not None else time.monotonic()
                self.words[PEER] = stamp if self.link.healthy() else 0.
                if self.session is not None and not self.session.finished:
                    self.session.service()
                self.watch_resting_leader()
                if self.conn.poll(.004):
                    self.command(self.conn.recv())
        except (EOFError, OSError):
            pass
        finally:
            self.shutdown.set()
            self.end_rest_probe()
            if self.session is not None and not self.session.finished:
                self.session.controller.close()
                self.session.close_readers()
            with self.link.lock:
                self.link.receivers.discard(self.frames)
            self.link.close()
            publisher.join(.5)


def serve(fd, shared_fd, parent):
    """Start passive. The only path to a CLAIM is an explicit fresh start."""
    if parent != os.getppid() or parent <= 1:
        raise RuntimeError('采集窗口已关闭')
    sys.setswitchinterval(.0001)
    gc.disable()
    with Connection(fd) as conn, mmap.mmap(shared_fd, SIZE) as shm:
        os.close(shared_fd)
        words = memoryview(shm).cast('d')
        try:
            worker = Worker(conn, words, parent)
        except Exception as exc:
            conn.send(dict(fatal=str(exc) or type(exc).__name__))
            words.release()
            raise
        try:
            worker.run()
        finally:
            words.release()
