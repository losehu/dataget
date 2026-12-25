import pickle
import subprocess
import sys
import tempfile
import collections
import json
import math
import multiprocessing as mp
import os
import threading
import time
import types

import can
import wifi_trace
import numpy as np
from collector_support import describe, follow_settings
from control_timing import ControlTiming, current_cycle, request_realtime
from wired_client import open_bus, get_link, RemoteBus
from wired_cameras import CaptureNotReady
from link_timing import feedback_max_age

from operator_messages import camera_fault
from hardware import (arm_locks, bounded_target, check_interfaces, command_target, emergency, settle_leader_bus,
                      transmit, watchdog, FirmwareHeartbeat, FramesUnavailable, restore_leader_drag)
from hardware import command_joint_pose, startup_joint_target, map_leader_gripper, joint_speed_limits
from pathlib import Path
from mit_assist import MitAssist, MitTelemetry, MIT_MODE_FRAME, read_efforts, OscillationGuard, GainWatcher


def require_capture(cameras):
    # Preview can skip or stall; only the NVIDIA capture heartbeat gates motion.
    if callable(getattr(type(cameras),'require_capture_ready',None)):
        return cameras.require_capture_ready()
    return cameras.latest()


def base_reader():
    """Shared-memory reader for the chassis joystick command, or None when disabled.

    A missing/broken base_velocity.json, a missing base_feed.py or any other failure
    must leave the collector exactly as it was before this feature existed.
    """
    try:
        import base_feed
        return base_feed.reader_for_app(Path(__file__).resolve().parent)
    except Exception:                                   # noqa: BLE001
        return None


def base_sample(reader, now):
    """(u, t) for one control sample: NaN when there is no fresh joystick command."""
    try:
        u, stamp = reader.sample(now)
    except Exception:                                   # noqa: BLE001
        u, stamp = (np.nan,) * 3, np.nan
    return np.asarray(u, dtype=np.float32), float(stamp)


def freeze_remote_timing(sample, bus, link):
    """Freeze the ACK key and ARM-to-Cat conversion before pre-roll or queuing."""
    sample.update(_cat_mono_offset=link.clock.offset,
                  network_rtt_ms=link.last_rpc_rtt_ms,
                  network_clock_uncertainty_ms=link.clock.uncertainty*1000)
    # Do not reconstruct this key from t_send. A PONG may have changed the
    # offset since the ACK, and even an unchanged offset can lose precision.
    cat_sent = getattr(bus, 'last_cat_sent', None)
    if cat_sent is not None:
        sample['cat_sent'] = cat_sent


class FollowSamples:
    """Hold original observations until Cat identifies the actual CAN writes.

    The control thread owns both sides of this buffer. No I/O or callbacks
    into the controller are performed on the network receive thread.
    """
    def __init__(self, initial, mode_at):
        self.confirmed = initial
        self.confirmed_tau = np.zeros(6)
        self.mode_at = mode_at
        self.pending = {}
        self.last_seq = 0

    @staticmethod
    def _bounds(values, step):
        # Under one-way packet loss ANY unconfirmed target may be the last
        # CAN write. A direction reversal must be safe from each possibility.
        if len(values) == 1:
            return values[0]-step, values[0]+step
        lo = np.maximum.reduce(values)-step
        hi = np.minimum.reduce(values)+step
        if np.any(lo > hi):
            raise RuntimeError('未确认目标的变化超出单周期限制，停止保护')
        return lo, hi

    def constrain(self, target, cfg, mit):
        positions = [self.confirmed]
        torques = [self.confirmed_tau]
        for sample, _, tau, _ in self.pending.values():
            positions.append(sample['action'])
            if mit is not None:
                torques.append(tau)
        if mit is not None:
            mit.stream_tau_bounds = self._bounds(torques, mit.slew * .03)
        step = np.r_[joint_speed_limits(cfg), cfg['max_gripper_speed_m_s']] * .03
        return np.clip(target, *self._bounds(positions, step))

    def stage(self, seq, sample, effort, mit):
        if seq <= self.last_seq or len(self.pending) >= 64:
            raise RuntimeError('跟随目标编号或待确认样本数量异常')
        self.last_seq = seq
        receipt = mit._confirm if mit is not None and mit.ramp is None else None
        tau = mit.last['sent_tau'].copy() if mit is not None else None
        self.pending[seq] = (sample, effort.copy(), tau, receipt)

    def accept(self, controller, receipts):
        for ack in receipts:
            if ack.seq not in self.pending:
                raise RuntimeError('缺少已下发目标对应的主机样本')
            # Earlier entries not included in the board log were not confirmed.
            # Never synthesize a control row for them, even on recording stop.
            while next(iter(self.pending)) < ack.seq:
                self.pending.pop(next(iter(self.pending)))
            sample, effort, tau, confirm = self.pending.pop(ack.seq)
            sample.update(t_send=ack.local, cat_sent=ack.sent, _cat_mono_offset=ack.offset,
                          network_rtt_ms=ack.rtt_ms, network_clock_uncertainty_ms=ack.uncertainty_ms,
                          target_backfilled=bool(ack.recovered))
            if ack.recovered:
                # Lost or superseded on WiFi, recorded from a later packet's
                # history. The follower never received it, so it changes no
                # control state, MIT confirmation, tracking or telemetry.
                controller.publish_sample(sample)
                continue
            self.confirmed = sample['action']
            if tau is not None:
                self.confirmed_tau = tau
            if ack.refreshed:
                self.mode_at = sample['t']
            if confirm is not None and controller.mit._confirm is confirm:
                controller.mit._confirm = None
                confirm()
            controller.tracking.record(self.confirmed, ack.local)
            if controller.telemetry is not None:
                controller.telemetry.add(sample['t'], self.confirmed, sample['state'], effort,
                                         tau if tau is not None else np.zeros(6), tau is not None,
                                         sent_at=ack.local)
            controller.publish_sample(sample)


class HomingFeedbackGuard:
    """Keep startup transients out of progress and zero-settling decisions.

    Anchor continuity to feedback obtained before the enable command. Require
    0.5 s of new, continuous reports in the enabled CAN joint mode, within the
    existing 2 s startup allowance. A rejected value never becomes an anchor.
    """
    def __init__(self, cfg, q, times, started, channel='can1'):
        self.channel = channel
        self.max_age = feedback_max_age(channel, cfg.get('connection_profile'))
        self.speed_deg_s = np.degrees(joint_speed_limits(cfg))
        if not np.isfinite(q).all() or not np.isfinite(times).all():
            raise RuntimeError(self.channel + ' 回位初始反馈数值或时间戳异常')
        self.position = np.degrees(q[:6]).copy()
        self.times = np.asarray(times[:3], dtype=float).copy()
        self.started = started
        self.continuous_since = None
        self.confirmed = False
        self.rejected_samples = 0

    def suspend(self):
        self.continuous_since = None

    def observe(self, q, times, now):
        if not self.confirmed and now-self.started > 2:
            raise RuntimeError(self.channel + ' 启动反馈 2 秒内未连续稳定，停止保护')
        degrees = np.degrees(q[:6])
        source = np.asarray(times[:3], dtype=float)
        if not np.isfinite(q).all() or not np.isfinite(times).all():
            raise RuntimeError(self.channel + ' 回位反馈数值或时间戳异常')
        if np.any(now-source > self.max_age) or np.any(source-now > .01):
            raise RuntimeError(self.channel + ' 回位反馈时间戳过期或超前')
        dt = source-self.times
        if np.any(dt < -1e-6):
            raise RuntimeError(self.channel + ' 回位反馈时间戳倒退')
        if np.any(dt <= 0):
            return False  # Cached/partial samples cannot advance confirmation.
        # The full declared speed is a generous physical ceiling, not a new
        # motion setting. Cap gaps so rejected feedback cannot widen this gate
        # indefinitely; 0.5 degree covers timestamp/measurement granularity.
        bound = self.speed_deg_s * np.repeat(np.minimum(dt, .15), 2) + .5
        if np.any(np.abs(degrees-self.position) > bound):
            self.rejected_samples += 1
            self.continuous_since = None
            if self.confirmed:
                raise RuntimeError(self.channel + ' 回位关节反馈不连续，停止保护')
            return False
        self.position, self.times = degrees.copy(), source.copy()
        stamp = float(min(source))
        if self.continuous_since is None:
            self.continuous_since = stamp
        if not self.confirmed and stamp-self.continuous_since < .5:
            return False
        self.confirmed = True
        return True


# The final low-speed correction is limited to the checked standby envelope.
# Completion still requires 0.5 deg for 0.5 seconds.
FINAL_MOVEJ_MAX_DEG = 2.75
# Changing controllers lets the loaded wrist move slightly before MOVE J pulls
# it back (2.67 -> 2.80 deg seen on arm). Allow that only briefly. At 3.5 deg on
# every joint at once the model still keeps about 10 mm of clearance.
FINAL_MOVEJ_SETTLE_DEG = 3.5
FINAL_MOVEJ_SETTLE_S = 1.0
FINAL_MOVEJ_MODE = (1, 1, 5, 0, 0, 0, 0, 0)


HOME_PLAN_DEFAULTS = dict(enabled=False, leader_first=False, joint_speed_deg_s=20.0, joint_accel_deg_s2=40.0, leader_speed_pct=5,
                          margin_m=0.02, ground_margin_m=0.03, guard_height_m=0.15, max_tracking_error_deg=8.0,
                          max_start_drift_deg=2.0, planning_timeout_s=40.0, confirm_timeout_s=180.0,
                          planner='home')


def leader_first(cfg):
    return bool(cfg.get('enabled') and cfg.get('planner') == 'standby' and cfg.get('leader_first') is True)


class TrackingGuard:
    """Detect tracking faults against actual sent targets at feedback time.

    Allow a bounded actuator response interval, never a trajectory queue or a
    feedback-based speed reduction. Static targets retain the 15-degree gate.
    """
    def __init__(self, cfg):
        self.delay = float(cfg.get('tracking_response_window_s', .12))
        self.max_age = feedback_max_age(cfg.get('follower'), cfg.get('connection_profile'))
        self.margin = math.radians(cfg['max_tracking_error_deg'])
        if not 0 < self.delay <= .2 or not math.isfinite(self.margin) or self.margin <= 0:
            raise RuntimeError('跟踪保护时间或角度配置无效')
        self.sent = collections.deque()
        self.progress = None

    def record(self, target, stamp):
        self.sent.append((stamp, target[:6].copy()))
        while len(self.sent) > 2 and self.sent[1][0] < stamp - .6:
            self.sent.popleft()

    def check(self, command, state, state_times, now):
        if not np.isfinite(state).all() or not np.isfinite(state_times).all():
            raise RuntimeError('从臂反馈数值或时间戳异常')
        if np.any(now - state_times[:3] > self.max_age) or np.any(state_times[:3] - now > .01):
            raise RuntimeError('从臂反馈时间戳过期或超前')
        if not self.sent:
            raise RuntimeError('缺少实际发送指令历史，停止')
        times = np.array([s[0] for s in self.sent])
        poses = np.array([s[1] for s in self.sent])
        for pair in range(3):
            stamp = state_times[pair]
            # Targets are zero-order holds. Include the last command preceding
            # the left endpoint, exclude commands sent after the measurement.
            left = max(0, int(np.searchsorted(times, stamp-self.delay, side='right'))-1)
            right = int(np.searchsorted(times, stamp, side='right'))
            if right == 0:
                # Only during the initial hold: fail closed against that hold.
                left, right = 0, 1
            segment = poses[left:right, pair*2:pair*2+2]
            q = state[pair*2:pair*2+2]
            residual = np.maximum(np.maximum(segment.min(0)-q, q-segment.max(0)), 0)
            if np.max(residual) > self.margin:
                joint = pair*2 + int(np.argmax(residual)) + 1
                raise RuntimeError('can1 J%d 超出最近 %.0f ms 指令范围 %.1f°，停止' %
                                   (joint, self.delay*1000, math.degrees(float(residual.max()))))
        # A small static error below the position margin must not hide a stall.
        if self.progress is None:
            self.progress = (np.full(6, now, dtype=float), state[:6].copy())
        since, origin = self.progress
        lagging = np.abs(command[:6]-state[:6]) > self.margin*.7
        reset = ~lagging | (np.abs(state[:6]-origin) >= math.radians(.25))
        since[reset], origin[reset] = now, state[:6][reset]
        stalled = np.flatnonzero(lagging & (now-since > 1.0))
        if len(stalled):
            raise RuntimeError('can1 J%d 目标明显超前且 1 秒未有效运动，停止' % (stalled[0]+1))


# Fixed V3 installation_pos for the door collector, independent of the follow preset.
LEADER_MOUNT_RIGHT = 3


def validate_leader_binding(cfg):
    """Validate the deployed pair before check_interfaces verifies the live adapters."""
    leader, follower = cfg.get('leader'), cfg.get('follower')
    adapters = cfg.get('adapter_serials')
    if (not isinstance(leader, str) or not leader.strip() or leader == 'netcan0'
            or follower != 'netcan0' or not isinstance(adapters, dict)):
        raise ValueError('主从臂 CAN 通道配置异常，请重新核对设备配对')
    local, remote = adapters.get(leader), adapters.get(follower)
    if (not all(isinstance(s, str) and s.strip() for s in (local, remote))
            or local.strip() == remote.strip()):
        raise ValueError('主从臂 USB-CAN 序列号缺失或重复，请重新核对设备配对')


class Controller:
    def __init__(self, cfg, leader, follower, cameras, *, owner=None):
        self.owner = owner
        self.cfg, self.leader, self.follower, self.cameras = dict(cfg), leader, follower, cameras
        validate_leader_binding(self.cfg)
        joint_speed_limits(cfg)
        self.tracking = TrackingGuard(cfg)
        # Choose once, while stopped. The standard preset uses the original
        # position controller; it never instantiates the live MIT gain watcher.
        here = Path(__file__).resolve().parent
        self.mount_check = None
        mit_file, mit_cfg = follow_settings(cfg, here)
        self.cfg['mit_assist'] = mit_cfg
        self.mit = MitAssist(dict(cfg, mit_assist=mit_cfg)) if mit_cfg.get('enabled') else None
        self.oscillation = OscillationGuard(mit_cfg.get('oscillation_p2p_nm', (8, 8, 8, 3, 3, 3)))
        self.mit_file = mit_file
        self.gain_watcher = None
        self.telemetry = (MitTelemetry(Path(__file__).resolve().parent / 'logs')
                          if mit_cfg.get('telemetry', True) else None)
        # Planned, operator-confirmed follower homing (home_plan.json; enabled=false -> original MOVE J 5 %).
        home_file = here / 'home_plan.json'
        self.home_cfg = dict(HOME_PLAN_DEFAULTS, **(json.loads(home_file.read_text()) if home_file.exists() else {}))
        if leader_first(self.home_cfg):
            self.home_cfg['leader_speed_pct'] = 5
        self.cfg['home_plan'] = self.home_cfg
        self.home_request = None
        self.home_plan = None
        self.home_decision = threading.Event()
        self.home_approved = False
        ctx = mp.get_context('spawn')
        self.stop, self.armed, self.closed = ctx.Event(), ctx.Event(), ctx.Event()
        # Set only while the leader is in native drag mode, not driven by us.
        self.leader_resting = ctx.Event()
        if owner and owner.leader_rest and owner.leader_rest == getattr(leader, 'ifindex', None):
            self.leader_resting.set()
        self.heartbeat = ctx.Value('d', time.monotonic(), lock=False)
        self.ui_heartbeat = ctx.Value('d', owner.heartbeat() if owner else time.monotonic(), lock=False)
        self.ready = False
        self.phase = '检查相机、CAN 和机械臂状态…'
        self.initial_gripper_raw = None
        self.leader_holding = False
        self.leader_anchor_source = 'native_control_frames'
        self.latest_leader_raw = None
        self.gripper_saturated = False
        # Operator's chassis joystick command, read from shared memory written by a separate
        # process (base_feed.py). None = not enabled -> no base columns at all. Missing data
        # is NaN; this path never raises and never blocks the control loop.
        self.base = base_reader()
        self.error = None
        self._reason_lock = threading.Lock()
        self.stop_context = {}
        self.watchdog_code = ctx.Value('i', 0, lock=False)
        self.episode = None
        self.history = collections.deque(maxlen=500)
        self.lock = threading.Lock()
        self.command_lock = threading.RLock()
        if owner:
            owner.assert_live()
        get_link().begin_control(
            self.heartbeat, self.ui_heartbeat, self.armed, self.stop, self.stop_async,
            high_speed_effort=self.mit is not None or self.cfg.get('position_effort_feedback') is True,
        )
        self.stop_trace = getattr(getattr(get_link(), 'trace', None), 'notifier', None)
        self.guard = ctx.Process(target=watchdog, args=(os.getpid(), self.heartbeat, self.ui_heartbeat,
                                 self.armed, self.stop, self.closed, (cfg['leader'], cfg['follower']),
                                 get_link().peer_seen, self.watchdog_code, self.stop_trace,
                                 self.leader_resting))
        self.guard.start()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def approve_home(self, request, approved):
        """Called from the UI thread with the operator's decision on a shown homing plan."""
        if request is not None and self.home_request is request:
            self.home_approved = bool(approved)
            self.home_decision.set()

    def plan_follower_home(self, probe, tick=None):
        """While the isolated planner runs, keep servicing the buses on the control thread."""
        def service(waiting=False):
            self.pause(.01)
            probe.check()
            require_capture(self.cameras)
            if tick and not (waiting and self.home_decision.is_set() and not self.home_approved):
                tick()

        state = '主臂 5% 回位或保持，从臂未使能' if tick else '双臂未启动'
        stopped = '从臂未启动，停止双臂' if tick else '机械臂未动'
        hc = self.home_cfg
        if hc['planner'] not in ('home', 'standby'):
            raise RuntimeError('home_plan.json planner 只能是 "standby" 或 "home"')
        logs = Path(__file__).resolve().parent / 'logs'
        for attempt in range(3):
            q, _ = self.follower.vector()
            if not np.isfinite(q).all():
                raise RuntimeError('can1 回零规划：从臂反馈数值异常')
            start, grip = q[:6].copy(), float(np.clip(q[6], 0, .1))
            self.phase = state + ' · 正在规划从臂路径 · Esc 停止'
            began = time.monotonic()
            args = json.dumps([hc, start.tolist(), grip, startup_joint_target().tolist()])
            # Only our own child can write this anonymous result. Never load a user path.
            with tempfile.TemporaryFile() as output:
                proc = subprocess.Popen([sys.executable, '-B', str(logs.parent / 'home_worker.py'),
                                         str(output.fileno()), args], pass_fds=(output.fileno(),),
                                        env=dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1'))
                try:
                    while proc.poll() is None:
                        service()
                        if time.monotonic() - began > hc['planning_timeout_s']:
                            raise RuntimeError('回零路径规划超时，' + stopped)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=.1)
                if proc.returncode:
                    raise RuntimeError('规划进程异常退出，' + stopped)
                output.seek(0)
                result = pickle.load(output)
            if 'error' in result:
                raise RuntimeError('回零路径规划失败（%s）：%s' % (stopped, result['error']))
            plan = result['plan']
            request = dict(leader_first=tick is not None, plan=plan, prims=result['prims'], summary=plan.summary(), start=start,
                           png=result['png'], speed=hc['joint_speed_deg_s'],
                           leader_speed_pct=hc['leader_speed_pct'],
                           finish_movej_limit_deg=FINAL_MOVEJ_MAX_DEG if hc['planner'] == 'standby' else None)
            self.home_decision.clear()
            self.home_approved = False
            ready = time.monotonic()
            self.home_request = request
            self.phase = ('请在弹出窗口确认从臂回零轨迹（%s，约 %.1f 秒）· %s · Esc 停止'
                          % (plan.method, plan.duration, state))
            deadline = time.monotonic() + hc['confirm_timeout_s']
            try:
                while not self.home_decision.is_set():
                    service(waiting=True)
                    if time.monotonic() > deadline:
                        raise RuntimeError('回零轨迹确认超时，' + stopped)
            finally:
                self.home_request = None
            if tick and not self.home_approved:
                raise RuntimeError('操作员取消了回零轨迹，' + stopped)
            q, _ = self.follower.vector()
            drift = float(np.max(np.abs(np.degrees(q[:6] - start))))
            with open(logs / 'home_plans.jsonl', 'a') as f:
                f.write(json.dumps(dict(time=result['stamp'], approved=self.home_approved, attempt=attempt,
                                        leader_first=tick is not None, preview_ready_s=round(ready-began, 3),
                                        confirmation_s=round(time.monotonic()-ready, 3),
                                        start_deg=np.round(np.degrees(start), 2).tolist(),
                                        waypoints_deg=np.round(np.degrees(plan.waypoints), 2).tolist(),
                                        drift_deg=round(drift, 2), png=result['png'], **plan.summary()),
                                   ensure_ascii=False) + '\n')
            if not self.home_approved:
                raise RuntimeError('操作员取消了回零轨迹，' + stopped)
            if drift <= hc['max_start_drift_deg']:
                return plan
            self.phase = '确认期间从臂被移动了 %.1f°，按新位置重新规划…' % drift
        raise RuntimeError('从臂在确认期间一直被移动，' + stopped)

    def mark_leader_resting(self, resting):
        """Clear this before driving or stopping the leader; set it once drag is confirmed."""
        flag = getattr(self, 'leader_resting', None)
        if flag is not None:
            (flag.set if resting else flag.clear)()
        owner = getattr(self, 'owner', None)
        if owner is not None:
            owner.leader_rest = (getattr(self.leader, 'ifindex', None) or 0) if resting else 0

    def leader_is_resting(self):
        flag = getattr(self, 'leader_resting', None)
        return flag is not None and flag.is_set()

    def stop_channels(self):
        if self.leader_is_resting():
            return (self.cfg['follower'],)
        return (self.cfg['leader'], self.cfg['follower'])

    def stop_async(self, reason):
        # The ACK thread must not wait for command_lock while the controller
        # is waiting for an ACK. Keep the first observed failure, even on close.
        with self._reason_lock:
            if not self.error:
                guard = {1: '看门狗：父进程结束', 2: '看门狗：控制循环超时',
                         3: '看门狗：采集界面心跳超过 600 ms', 4: '看门狗：控制链路超时'}
                ep = self.episode
                samples = getattr(ep, 'raw', None)
                self.stop_context = dict(source=threading.current_thread().name,
                                         mono=time.monotonic(), episode=self._episode_id(),
                                         queue_depth=samples.qsize() if samples is not None else None)
                if getattr(self, 'mount_check', None):
                    self.stop_context['mount_check'] = self.mount_check.copy()
                self.error = guard.get(self.watchdog_code.value, reason or '控制器异常退出（未返回原因）')
                # The operator's own stop and a dropped camera leave a drag-mode
                # leader alone. Other faults and closing still stop both arms.
                # Decide before stop is set: the watchdog acts on it at once.
                # Before arming nothing is sent, so nothing about it changes.
                owner = getattr(self, 'owner', None)
                armed = getattr(self, 'armed', None)
                if ((armed is None or armed.is_set())
                        and (owner is None or not (camera_fault(self.error) or
                             (self.error == '操作员停止' and owner.spare_leader)))):
                    self.mark_leader_resting(False)
        self.stop.set()

    def request_stop(self, reason='操作员停止'):
        self.stop_async(reason)
        with self.command_lock:
            pass  # Drain an in-flight batch before the caller sends emergency stop.

    def _episode_id(self):
        owner = getattr(self, 'owner', None)
        return owner.episode_id if owner else getattr(self.episode, 'episode_id', None)

    def send(self, function, *args, **kwargs):
        with self.command_lock:
            timing = current_cycle()
            if timing is not None:
                timing.mark('command_lock_acquired')
            if self.stop.is_set():
                raise RuntimeError('已停止，取消后续运动指令')
            if getattr(self, 'owner', None):
                self.owner.assert_live()
            return function(*args, **kwargs)

    def sample_before(self, t):
        with self.lock:
            candidates = [s for s in self.history if s['t_send'] <= t and not s.get('target_backfilled')]
        if not candidates:
            raise RuntimeError('没有图像之前的完整控制样本')
        return candidates[-1]

    def publish_sample(self, sample):
        with self.lock:
            self.history.append(sample)
        ep = self.episode
        if ep is not None and not ep.stop.is_set():
            ep.append_raw(sample)

    def desired(self):
        q, ts = self.leader.vector(leader=True)
        # 0x151 is a latched mode command, not a periodic sensor heartbeat.
        # Real captures show >0.39 s gaps while joint/gripper reports stay fresh.
        # Keep validating its latest value; liveness is checked independently.
        mode = self.leader.get([0x151], max_age=float('inf'))[0][0]
        if mode[0] != 1 or mode[1] != 1:
            raise RuntimeError('can0 不在主臂关节示教模式')
        self.latest_leader_raw = q.copy()
        q[6], self.gripper_saturated = map_leader_gripper(q[6], self.cfg)
        return q, ts

    def pause(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.stop.is_set():
                raise RuntimeError('启动已中止')
            self.heartbeat.value = time.monotonic()
            self.stop.wait(min(.02, max(0, end-time.monotonic())))

    def wait_setup_feedback(self, after, probe, *readers, require_disabled=False):
        """Reset/role changes temporarily interrupt the low-rate driver reports.

        Require a complete fresh post-command snapshot before proceeding, while
        retaining the same strict freshness limits during normal following.
        """
        ids = [0x2A1, 0x2A5, 0x2A6, 0x2A7, 0x2A8] + list(range(0x261, 0x267))
        deadline = time.monotonic() + 3
        normal = set()
        if require_disabled:
            self.phase = '等待两臂驱动全部失能，请保持支撑 · Esc 取消'
        pending = []
        while (remaining := deadline - time.monotonic()) > 0:
            self.pause(min(.02, remaining))
            probe.check()
            if require_disabled:
                self.mount_check['disabled_wait_ms'] = round((time.monotonic()-after)*1000)
            pending = []
            for reader in readers:
                name = reader.channel
                try:
                    # Keep checking both arms, even when the other one is still settling.
                    # Never treat a new emergency stop after recovery as startup latency.
                    status, enabled = reader.status(allow_estop=name not in normal)
                    frames = reader.get(ids, max_age=max(.25, getattr(reader, 'max_age', .15)))
                except FramesUnavailable as exc:
                    pending.append(str(exc))
                    continue
                if any(not math.isfinite(t) or t <= after for _, t in frames) or status[1] != 0:
                    pending.append(name + ' 未收到完整正常的新状态')
                    continue
                normal.add(name)
                if require_disabled and any(enabled):
                    joints = [i for i, on in enumerate(enabled, 1) if on]
                    key = name + '_enabled_seen'
                    self.mount_check[key] = sorted(set(self.mount_check.get(key, ())).union(joints))
                    pending.append(name + ' 驱动仍使能 ' + ','.join('J%d' % i for i in joints))
            if not pending and time.monotonic() <= deadline:
                return
        reason = '；'.join(pending) or '未及时确认两臂状态'
        raise RuntimeError('准备 3 秒超时，未启动回位：' + reason)

    def prepare_leader_mount(self, leader_bus, probe):
        """Apply the V3 installation preset separately, strictly before enabling."""
        self.phase = '设置主臂右侧装，等待关节反馈稳定 · Esc 取消'

        def require_disabled(reader):
            _, enabled = reader.status()
            if any(enabled):
                joints = ','.join('J%d' % i for i, on in enumerate(enabled, 1) if on)
                raise RuntimeError(reader.channel + ' 驱动仍使能 ' + joints + '，无法安全配置主臂安装方向')

        probe.check()
        require_disabled(self.follower)
        require_disabled(self.leader)
        # V3/V2_piper_set_installation_pos.py uses zero speed. Do not mix
        # this mode change with a pose target or with the periodic MOVE J.
        self.send(transmit, leader_bus, 0x151, [1, 1, 0, 0, 0, LEADER_MOUNT_RIGHT, 0, 0])
        start = time.monotonic()
        ids = [0x2A1, 0x2A5, 0x2A6, 0x2A7, 0x2A8] + list(range(0x261, 0x267))
        previous = [start] * len(ids)
        stable = None
        stats = self.mount_check = dict(getattr(self, 'mount_check', None) or {},
                                        position=LEADER_MOUNT_RIGHT, wait_ms=0, max_gap_ms=0)
        while time.monotonic() - start < 3:
            self.pause(.02)
            probe.check()
            require_disabled(self.follower)
            now = time.monotonic()
            stats['wait_ms'] = round((now-start)*1000)
            try:
                require_disabled(self.leader)
                frames = self.leader.get(ids, max_age=.25)
            except FramesUnavailable as exc:
                stats['last_missing'] = str(exc)
                stable = None
                continue
            times = [stamp for _, stamp in frames]
            oldest = min(times)
            gaps = [max(now-t, t-prev) for t,prev in zip(times,previous)]
            previous = times
            gap = max(gaps)
            if gap*1000 > stats['max_gap_ms']:
                stats.update(max_gap_ms=round(gap*1000, 1), slowest_id=hex(ids[gaps.index(gap)]))
            # Require a continuous half second of new samples on *every* ID.
            # Never carry a pre-configuration frame into homing.
            if oldest <= start or gap > .12:
                stable = None
                continue
            if stable is None:
                stable = max(times)
            if oldest - stable >= .5:
                require_capture(self.cameras)
                probe.check()
                require_disabled(self.follower)
                require_disabled(self.leader)
                return
        raise RuntimeError(self.leader.channel + ' 设置安装方向后 3 秒内反馈未稳定，未启动回位')

    def hold_leader(self, leader_bus, probe):
        """Move a drag-mode leader to position control without cutting its power.

        The first target is its own measured pose, sent as soon as two fresh
        reports agree. Slow driver reports are only checked afterwards, so the
        arm is held even if the firmware releases it during the role change.
        Returns False, without having enabled anything, when the reports do not
        show a healthy arm: the caller then resets it as after any other stop.
        """
        self.phase = '主臂保持上电，正在接管当前姿态，请扶住主臂 · Esc 停止'
        stats = self.mount_check
        self.mark_leader_resting(False)   # from here on every stop includes the leader
        self.send(transmit, leader_bus, 0x470, [0xFC, 0, 0, 0, 0, 0, 0, 0])
        switched = time.monotonic()
        previous = pose = None
        while pose is None:
            if time.monotonic()-switched > 1:
                stats['leader_hold'] = 'no_feedback'
                return False
            self.pause(.002)
            probe.check()
            try:
                status, status_at = self.leader.get([0x2A1])[0]
                q, ts = self.leader.vector()
            except FramesUnavailable:
                continue
            if status_at <= switched or min(ts) <= switched:
                continue
            if status[1] != 0 or int.from_bytes(status[6:8], 'big'):
                stats['leader_hold'] = 'status_%d_%d' % (status[1], int.from_bytes(status[6:8], 'big'))
                return False
            if not np.isfinite(q).all():
                raise RuntimeError('can0 接管时反馈数值异常')
            if previous is not None and np.any(ts[:3] <= previous[1][:3]):
                continue
            if previous is not None and np.max(np.abs(np.degrees(q[:6]-previous[0][:6]))) <= 1:
                pose = q[:6].copy()
            previous = q, ts
        # A hand can push the drag-mode leader slightly past these two stops.
        pose[1], pose[2] = max(pose[1], 0.), min(pose[2], 0.)
        with self.leader.lock:
            drivers = {i-0x260: bool(self.leader.frames[i][0][5] & 0x40) for i in range(0x261, 0x267)
                       if i in self.leader.frames and self.leader.frames[i][1] > switched}

        def command(enable):
            self.send(transmit, leader_bus, 0x151, [1, 1, 5, 0, 0, 0, 0, 0])
            self.send(command_joint_pose, leader_bus, pose)
            if enable:
                self.send(transmit, leader_bus, 0x471, [7, 2, 0, 0, 0, 0, 0, 0])

        command(True)
        commanded = last_send = time.monotonic()
        stats.update(leader_hold='held', leader_hold_ms=round((commanded-switched)*1000, 1),
                     leader_drivers_before_hold=drivers, leader_hold_drift_deg=0.)
        ids = [0x2A1, 0x2A5, 0x2A6, 0x2A7] + list(range(0x261, 0x267))
        while time.monotonic()-commanded <= 2:
            self.pause(.01)
            probe.check()
            require_capture(self.cameras)
            enabled = [False]
            try:
                status, enabled = self.leader.status()
                q, _ = self.leader.vector()
                frames = self.leader.get(ids, max_age=.4)
            except FramesUnavailable:
                pass
            else:
                drift = float(np.max(np.abs(np.degrees(q[:6]-pose))))
                stats['leader_hold_drift_deg'] = max(stats['leader_hold_drift_deg'], round(drift, 2))
                if not drift <= 5:
                    raise RuntimeError('can0 接管后偏离原姿态 %.1f°，停止保护' % drift)
                if (min(t for _, t in frames) > commanded and all(enabled)
                        and status[0] == 1 and status[2] == 1):
                    print('主臂未断电接管：%s' % json.dumps({k: v for k, v in stats.items()
                                                      if k.startswith('leader_')}, ensure_ascii=False), flush=True)
                    return True
            now = time.monotonic()
            if now-last_send >= .1:
                command(not all(enabled))
                last_send = now
        raise RuntimeError('can0 2 秒内未确认保持当前姿态，停止保护')

    def home_arms(self, bus, leader_bus, probe, leader_held=False):
        target = startup_joint_target()
        plan = self.home_plan
        early = leader_first(getattr(self, 'home_cfg', {}))
        leader_speed = int(self.home_cfg['leader_speed_pct']) if plan is not None and not early else 5
        if not 1 <= leader_speed <= 30:
            raise RuntimeError('home_plan.json leader_speed_pct 必须在 1-30 之间')

        def make_arm(channel, reader, transport):
            q, times = reader.vector()
            planned = plan if reader is self.follower else None
            return types.SimpleNamespace(channel=channel, reader=reader, bus=transport,
                        initial=q, times=times, previous=None, settled_since=None,
                        last_progress=None, best_error=float('inf'), done=False, reached=False, error=None,
                        plan=planned, motion_at=None, command=None,
                        endpoint_sent=None, final_sent=None, final_peak=0., near_since=None, near_last=None,
                        mode=([1, 1, 100, 0xAD, 0, 0, 0, 0] if planned is not None
                              else [1, 1, leader_speed, 0, 0, 0, 0, 0]),
                        tracking=(TrackingGuard(dict(self.cfg, max_tracking_error_deg=self.home_cfg['max_tracking_error_deg']))
                                  if planned is not None else None))

        def arm_target(arm, now):
            if arm.plan is None or arm.final_sent is not None:
                return target
            if arm.motion_at is None:
                return arm.plan.waypoints[0]
            return arm.plan.sample(now - arm.motion_at)[0]

        def describe():
            if plan is None:
                return '双臂同时回位：J1=-90°，其余0° · 速度 5%'
            if finish_movej and arms[1].final_sent is not None:
                return '回位：从臂 MOVE J 5%% 末段到位，主臂 MOVE J %d%%' % leader_speed
            return '回位：从臂按确认轨迹 %s°/s，主臂 MOVE J %d%%' % (self.home_cfg['joint_speed_deg_s'], leader_speed)

        def start(pending):
            started = time.monotonic()
            for arm in pending:
                arm.started = started
                arm.feedback = HomingFeedbackGuard(self.cfg, arm.initial, arm.times,
                                                   started, channel=arm.channel)
            for arm in pending:
                arm.command = arm_target(arm, started)
                self.send(transmit, arm.bus, 0x151, arm.mode)
                self.send(command_joint_pose, arm.bus, arm.command)
                if arm.tracking is not None:
                    arm.tracking.record(arm.command, time.monotonic())
            for arm in pending:
                self.send(transmit, arm.bus, 0x471, [7, 2, 0, 0, 0, 0, 0, 0])
            return started

        def advance(arm, now, resend):
            started = arm.started
            if not arm.done and now-started >= 90:
                raise RuntimeError(arm.channel + ' 回位超过 90 秒，停止保护')
            status, enabled = arm.reader.status()
            correct_mode = status[0] == 1 and status[2] == 1 and all(enabled)
            if not correct_mode:
                arm.feedback.suspend()
                arm.done, arm.settled_since = False, None
                if arm.feedback.confirmed or now-started > 2:
                    raise RuntimeError(arm.channel + ' 回位未确认使能/CAN 关节模式')
            if arm.plan is not None and arm.motion_at is None and correct_mode and arm.feedback.confirmed:
                arm.motion_at = now           # enabled and holding the start pose: start the trajectory
            # Stream the entire approved path. Only the final MOVE J hold
            # uses the original 100 ms refresh interval.
            if resend or (arm.plan is not None and arm.final_sent is None):
                if resend:
                    self.send(transmit, arm.bus, 0x151, arm.mode)
                arm.command = arm_target(arm, now)
                self.send(command_joint_pose, arm.bus, arm.command)
                if arm.tracking is not None:
                    arm.tracking.record(arm.command, getattr(arm.bus, 'last_send_monotonic', None) or time.monotonic())
                    if (finish_movej and arm.endpoint_sent is None and arm.motion_at is not None
                            and now-arm.motion_at >= arm.plan.duration):
                        # Use the local ACK completion time as a conservative fence.
                        arm.endpoint_sent = time.monotonic()
                if resend and not all(enabled):
                    self.send(transmit, arm.bus, 0x471, [7, 2, 0, 0, 0, 0, 0, 0])
            if not correct_mode:
                return
            q, ts = arm.reader.vector()
            observed = time.monotonic()
            if min(ts) <= started:
                if now-started > 2:
                    raise RuntimeError(arm.channel + ' 回位未收到本次启动后的新反馈')
                return
            if not arm.feedback.observe(q, ts, observed):
                return
            if arm.tracking is not None and arm.motion_at is not None:
                try:
                    arm.tracking.check(arm.command, q, ts, observed)
                except RuntimeError as error:
                    raise RuntimeError('回零轨迹跟踪异常（可能碰到东西）：%s' % error)
            degrees = np.degrees(q[:6])
            difference = np.degrees(q[:6]-target)
            worst_joint = int(np.argmax(np.abs(difference)))
            arm.error = float(abs(difference[worst_joint]))
            if arm.reached and arm.error > 1:
                raise RuntimeError(arm.channel + ' 已回位后位置偏离，停止保护')
            if arm.error < arm.best_error-.1:
                arm.best_error, arm.last_progress = arm.error, now
            if (arm.plan is not None and arm.motion_at is not None
                    and now-arm.motion_at <= arm.plan.duration+1.0):
                # Following the confirmed path counts as progress: leaving the basket or the ground first
                # moves away from home. A blocked joint is caught by arm.tracking within its window.
                arm.last_progress = now
            source = float(min(ts[:3]))
            if finish_movej and arm.plan is not None:
                # Never finish early on a waypoint near the goal. Only hand
                # off on fresh, continuous feedback after the endpoint ACK.
                if arm.final_sent is None:
                    if arm.endpoint_sent is None or source <= arm.endpoint_sent:
                        return
                    if observed-arm.endpoint_sent > 1.0:
                        raise RuntimeError(
                            '%s 轨迹结束后未满足 MOVE J 切换条件，J%d 偏差 %+.2f°，要求各关节 ≤ %.2f° 且反馈连续，停止保护'
                            % (arm.channel, worst_joint + 1, difference[worst_joint], FINAL_MOVEJ_MAX_DEG)
                        )
                    if (arm.error > FINAL_MOVEJ_MAX_DEG or observed-source > .05
                            or max(ts[:3])-source > .05):
                        arm.near_since = None
                        return
                    if arm.near_since is None or source-arm.near_last > .05:
                        arm.near_since = source
                    arm.near_last = source
                    if source-arm.near_since < .12:
                        return
                    arm.mode = list(FINAL_MOVEJ_MODE)
                    self.send(transmit, arm.bus, 0x151, arm.mode)
                    self.send(command_joint_pose, arm.bus, target)
                    arm.final_sent = time.monotonic()
                    arm.command = target
                    arm.tracking.record(target, getattr(arm.bus, 'last_send_monotonic', None) or arm.final_sent)
                    arm.previous = arm.settled_since = None
                    arm.best_error, arm.last_progress = arm.error, now
                    print('从臂切换 MOVE J 5%%，各关节误差(°) %s' %
                          np.round(difference, 3).tolist(), flush=True)
                    return
                if source <= arm.final_sent:
                    return
                settling = source-arm.final_sent <= FINAL_MOVEJ_SETTLE_S
                if arm.error > (FINAL_MOVEJ_SETTLE_DEG if settling else FINAL_MOVEJ_MAX_DEG):
                    raise RuntimeError('%s 末段 MOVE J 偏差 %.2f° 超限（J%d），停止保护' %
                                       (arm.channel, arm.error, worst_joint + 1))
                if arm.error > arm.final_peak:
                    arm.final_peak = arm.error
            stable = (arm.error <= .5 and arm.previous is not None
                      and np.max(np.abs(degrees-arm.previous)) <= .1)
            arm.settled_since = ((arm.settled_since if arm.settled_since is not None else source)
                                 if stable else None)
            arm.previous = degrees
            arm.done = arm.settled_since is not None and source-arm.settled_since >= .5
            if arm.done and not arm.reached and arm.final_sent is not None:
                print('从臂末段到位，切换后最大偏差 %.2f°' % arm.final_peak, flush=True)
            arm.reached = arm.reached or arm.done
            if not stable and now-arm.last_progress > 5:
                raise RuntimeError('%s 回位 5 秒无进展，停止保护（J%d 误差 %.2f°）' %
                                   (arm.channel, worst_joint + 1, arm.error))

        leader = make_arm(self.cfg['leader'], self.leader, leader_bus)
        finish_movej = False
        if early:
            def check_disabled():
                if any(self.follower.status()[1]):
                    raise RuntimeError('从臂在确认前意外使能，停止保护')

            def tick():
                nonlocal last_send
                check_disabled()
                now = time.monotonic()
                resend = now-last_send >= .1
                advance(leader, now, resend)
                if resend:
                    last_send = now

            check_disabled()
            if any(self.leader.status()[1]) and not leader_held:
                raise RuntimeError('主臂在回位前仍使能，停止保护')
            last_send = start([leader])
            plan = self.home_plan = self.plan_follower_home(probe, tick)
            tick()
        if plan is not None:
            q, _ = self.follower.vector()
            drift = float(np.max(np.abs(np.degrees(q[:6] - plan.waypoints[0]))))
            if not math.isfinite(drift) or drift > self.home_cfg['max_start_drift_deg']:   # sagged during reset: plan again, confirm again
                if early:
                    raise RuntimeError("从臂已偏离确认起点，停止保护")
                plan = self.home_plan = self.plan_follower_home(probe)
        finish_movej = plan is not None and self.home_cfg.get('planner') == 'standby'
        if finish_movej and (not math.isfinite(plan.duration) or plan.duration < 0 or
                             not np.allclose(plan.waypoints[-1], target, atol=1e-8, rtol=0)):
            raise RuntimeError('智能回零轨迹终点与待机位不一致，停止保护')
        arms = [leader, make_arm(self.cfg['follower'], self.follower, bus)]
        self.phase = describe() + ' · Esc 停止'
        if early:
            check_disabled()
            started = start(arms[1:])
        else:
            last_send = started = start(arms)
        while time.monotonic()-started < 90:
            self.pause(.008 if plan is not None else .01)
            require_capture(self.cameras)
            probe.check()
            now = time.monotonic()
            resend = now-last_send >= .1
            for arm in arms:
                advance(arm, now, resend)
            if resend:
                last_send = now
            errors = ' / '.join('%s %s' % (arm.channel,
                                '确认反馈中' if arm.error is None else '误差 %.2f°' % arm.error)
                                for arm in arms)
            self.phase = '%s · %s · Esc停止' % (describe(), errors)
            if all(arm.done for arm in arms):
                return
        raise RuntimeError('双臂回位超过 90 秒，停止保护')

    def post_switch_actual_pose(self, switched):
        """Read the final measured snapshot emitted while restoring teaching.

        The observed S-V1.9-1 device replies 02 00... on 0x191, emits one
        ordinary feedback snapshot, then sends no teaching input until motion.
        This reads that evidence; it never fabricates native input frames.
        """
        try:
            reply, reply_time = self.leader.get([0x191], max_age=float('inf'))[0]
            if reply_time <= switched or bytes(reply) != bytes([2, 0, 0, 0, 0, 0, 0, 0]):
                return None
            raw, ts = self.leader.vector(max_age=float('inf'))
            status, status_time = self.leader.get([0x2A1], max_age=float('inf'))[0]
        except FramesUnavailable:
            return None
        if min(ts) <= switched or status_time <= switched:
            return None
        if not np.isfinite(raw).all() or not np.isfinite(ts).all():
            raise RuntimeError('can0 切换后的实际反馈数值或时间戳异常')
        if max(ts) > time.monotonic()+.01:
            raise RuntimeError('can0 切换后的实际反馈时间戳超前')
        if status[1] != 0 or int.from_bytes(status[6:8], 'big'):
            raise RuntimeError('can0 切换后的实际反馈报告异常，停止保护')
        error = float(np.max(np.abs(np.degrees(raw[:6]-startup_joint_target()))))
        if error > 1:
            raise RuntimeError('can0 切换后偏离初始姿态 %.2f°，停止保护' % error)
        if error > .5 or max(ts)-min(ts) > .05:
            return None
        return raw, ts

    def restore_leader_after_pose(self, leader_bus, probe):
        """Restore teaching only after both measured poses have settled."""
        target = startup_joint_target()
        self.phase = '两臂已到初始姿态，正在恢复 can0 拖动并核对主臂新数据'
        # 0x151 is latched, not a periodic measurement. Discard old positions
        # without discarding the last configured mode; new input validates its
        # latest value just as ordinary following does.
        self.leader.invalidate_leader(keep_mode=True)
        switched = time.monotonic()
        self.send(transmit, leader_bus, 0x470, [0xFA, 0, 0, 0, 0, 0, 0, 0])
        self.send(restore_leader_drag, leader_bus)
        previous, last_source, settled_since = None, None, None
        last_times = None
        actual_anchor = None
        self.leader_anchor_source = 'native_control_frames'
        result, last_report_wall = None, None
        while time.monotonic()-switched < 3:
            self.pause(.01)
            link_response = probe.check()
            require_capture(self.cameras)
            status, _ = self.follower.status(require_enabled=True)
            if status[0] != 1 or status[2] != 1:
                raise RuntimeError('can1 回位后模式改变，停止保护')
            follower_q, _ = self.follower.vector()
            if np.max(np.abs(np.degrees(follower_q[:6]-target))) > 1:
                raise RuntimeError('can1 已回位后位置偏离，停止保护')
            if self.leader.emergency_since(switched):
                raise RuntimeError('收到 can0 急停指令，停止两臂')
            measured = self.post_switch_actual_pose(switched)
            if measured is None:
                actual_anchor = None
            elif actual_anchor is None or not np.array_equal(measured[1], actual_anchor[1]):
                actual_anchor = measured if time.monotonic()-min(measured[1]) <= .15 else None
            if (actual_anchor is not None and not self.leader.has_leader_since(switched)
                    and time.monotonic()-max(actual_anchor[1]) >= .6
                    and link_response > switched):
                # Restore replies and a new measured pose establish the anchor.
                # Preserve its original timestamps while the native leader is
                # silent, as the normal following loop already does at rest.
                mode, _ = self.leader.get([0x151], max_age=float('inf'))[0]
                if mode[0] != 1 or mode[1] != 1:
                    raise RuntimeError('can0 未确认主臂关节示教模式')
                self.leader_anchor_source = 'post_switch_actual_feedback'
                return actual_anchor[0].copy(), actual_anchor[1].copy()
            try:
                raw, ts = self.leader.vector(leader=True, max_age=float('inf'))
                mode, _ = self.leader.get([0x151], max_age=float('inf'))[0]
            except FramesUnavailable:
                continue
            if not np.isfinite(raw).all() or not np.isfinite(ts).all():
                raise RuntimeError('can0 恢复拖动后的反馈数值或时间戳异常')
            # Every position and width must have been observed after switching.
            # A closed gripper may report once while joints keep reporting;
            # only joint-pair timestamps need to be aligned with each other.
            if min(ts) <= switched:
                continue
            if max(ts) > time.monotonic()+.01:
                raise RuntimeError('can0 恢复拖动后的反馈时间戳超前')
            if mode[0] != 1 or mode[1] != 1:
                raise RuntimeError('can0 未确认主臂关节示教模式')
            error = float(np.max(np.abs(np.degrees(raw[:6]-target))))
            if error > 1:
                raise RuntimeError('can0 恢复拖动后偏离初始姿态 %.2f°，停止保护' % error)
            if last_times is not None and np.any(ts < last_times):
                raise RuntimeError('can0 恢复拖动后的反馈时间戳倒退')
            if last_times is not None and np.array_equal(ts, last_times):
                # Teaching can go silent at rest. A new post-switch snapshot at
                # the already verified pose plus 0.6 s of live-link quiet counts.
                if result is not None and time.monotonic()-last_report_wall >= .6:
                    return result
                continue
            last_times, last_report_wall = ts.copy(), time.monotonic()
            source = float(min(ts[:3]))
            if max(ts[:3])-source > .05 or time.monotonic()-source > .15:
                result, settled_since = None, None
                continue
            if last_source is not None and source == last_source:
                continue  # A single updated pair/width is not a new joint sample.
            if last_source is not None and source-last_source > .15:
                settled_since = None
            last_source = source
            stable = previous is None or np.max(np.abs(np.degrees(raw[:6]-previous[:6]))) <= .1
            settled_since = ((settled_since if settled_since is not None else source)
                             if stable else None)
            previous = raw.copy()
            result = (raw.copy(), ts.copy()) if stable else None
            if settled_since is not None and source-settled_since >= .3:
                return result
        raise RuntimeError('can0 恢复拖动后未取得新的初始姿态数据，已停止；未启动跟随')

    def wait_startup_capture(self):
        """Only wait for cold cameras before reset, role switch or motor enable."""
        deadline = time.monotonic() + 1.5
        while True:
            try:
                return require_capture(self.cameras)
            except CaptureNotReady:
                if time.monotonic() >= deadline:
                    raise
                self.phase = '等待相机采集就绪 · Esc 取消'
                self.pause(.02)

    def reset_leader(self, leader_bus):
        self.phase = '主臂复位会短暂失力，请托住主臂 · Esc 取消'
        self.mark_leader_resting(False)
        self.send(transmit, leader_bus, 0x150, [2, 0, 0, 0, 0, 0, 0, 0])
        self.mount_check['leader_reset_sent'] = True

    def prepare(self, bus, probe):
        # The single Start button authorizes preparation, with both arms supported.
        self.wait_startup_capture()
        self.phase = '检查两端 CAN 是否稳定，请保持支撑…'
        status, _ = self.follower.status(allow_estop=True)
        try:
            self.leader.status(allow_estop=True)
        except FramesUnavailable:
            pass  # Native leader mode does not publish ordinary status.
        with self.follower.lock:
            if any(0x150 <= cid <= 0x15F and time.monotonic()-stamp < .25
                   for cid, (_, stamp) in self.follower.frames.items()):
                raise RuntimeError('can1 已有控制指令，请保持两路 CAN 独立并退出其它控制程序')
        deadline = time.monotonic() + .7
        while True:
            try:
                probe.check()
                break
            except RuntimeError:
                if time.monotonic() > deadline:
                    raise
                self.pause(.02)
        if self.stop.is_set():
            raise RuntimeError('启动已中止')
        self.home_plan = None
        if self.home_cfg.get('enabled') and not leader_first(self.home_cfg):
            self.home_plan = self.plan_follower_home(probe)
        status, enabled = self.follower.status(allow_estop=True)
        self.mount_check = dict(position=LEADER_MOUNT_RIGHT, leader_reset_sent=False,
                                follower_reset_sent=False, follower_initial_status=status[1],
                                follower_initial_enabled=[i for i, on in enumerate(enabled, 1) if on],
                                disabled_wait_ms=0)
        require_capture(self.cameras)
        self.heartbeat.value = time.monotonic()
        self.armed.set()
        self.phase = '自动准备双臂回位模式，请保持支撑…'
        with open_bus(channel=self.cfg['leader'], interface='socketcan') as leader_bus:
            self.leader.invalidate_leader()
            # After an operator stop the leader is still in healthy drag mode:
            # take it over powered. Any other history needs a reset, which cuts
            # its power; leader mode hides the status that could tell.
            keep = self.leader_is_resting() and leader_first(self.home_cfg)
            if not keep:
                self.reset_leader(leader_bus)
            if status[1] == 1:
                self.send(transmit, bus, 0x150, [2, 0, 0, 0, 0, 0, 0, 0])
                self.mount_check['follower_reset_sent'] = True
            # The remote send waits for an acknowledgement. Reports queued during
            # that round trip cannot establish the resulting drive state.
            self.wait_setup_feedback(time.monotonic(), probe, self.follower)
            self.send(transmit, bus, 0x470, [0xFC, 0, 0, 0, 0, 0, 0, 0])
            if keep:
                # Leave the leader in drag mode until the follower is settled.
                self.wait_setup_feedback(time.monotonic(), probe, self.follower, require_disabled=True)
                keep = self.hold_leader(leader_bus, probe)
                if not keep:
                    print('主臂状态不满足直接接管（%s），改为先复位' % self.mount_check['leader_hold'], flush=True)
                    self.reset_leader(leader_bus)
            if keep:
                self.home_arms(bus, leader_bus, probe, leader_held=True)
            else:
                # The native leader-home request has no custom joint target.
                # Temporarily use ordinary MOVE J on both independent buses.
                self.send(transmit, leader_bus, 0x470, [0xFC, 0, 0, 0, 0, 0, 0, 0])
                role_at = time.monotonic()
                self.wait_setup_feedback(role_at, probe, self.follower, self.leader, require_disabled=True)
                self.prepare_leader_mount(leader_bus, probe)
                self.home_arms(bus, leader_bus, probe)
            raw, ts = self.restore_leader_after_pose(leader_bus, probe)
            if not self.stop.is_set():
                self.mark_leader_resting(True)
        if not -.1 <= raw[6] <= .1:
            raise RuntimeError('主夹爪原始宽度异常')
        self.initial_gripper_raw = int(round(raw[6]*1e6))
        self.cfg['leader_gripper_closed_raw'] = self.initial_gripper_raw
        self.latest_leader_raw = raw.copy()
        self.gripper_saturated = False
        desired = raw.copy()
        desired[6] = 0
        state, _ = self.follower.vector()
        if np.max(np.abs(np.degrees(desired[:6]-state[:6]))) > self.cfg['max_initial_difference_deg']:
            raise RuntimeError('恢复主从模式后两臂姿态差过大，未启动跟随')
        self.phase = '两臂初始姿态检查完成，正在切换到跟随'
        return desired, ts, state

    def run(self):
        request_realtime('control')
        probe = None
        timing = None
        try:
            if self.mit is not None:
                self.gain_watcher = GainWatcher(self.mit_file, self.cfg, Path(__file__).resolve().parent / 'logs')
            with arm_locks(self.cfg):
                settle_leader_bus(self.cfg, self.stop.is_set)   # this process keeps its own proof
            check_interfaces(self.cfg)
            with arm_locks(self.cfg), open_bus(channel=self.cfg['follower'], interface='socketcan') as bus:
                # CLAIM stops the previous session's damping guard transmissions.
                # Let those protective frames age out before checking for a
                # different active CAN controller; keep detecting new stop/motion frames.
                self.phase = '检查两端 CAN 是否稳定，请保持支撑…'
                self.pause(.3)
                probe = FirmwareHeartbeat(self.cfg['leader'])
                last_desired, last_leader_times, state = self.prepare(bus, probe)
                last_leader_raw = self.latest_leader_raw.copy()
                if self.stop.is_set():
                    raise RuntimeError('启动已中止')
                # Prime a hold-current target before enabling. Never start by moving to zero.
                self.send(transmit, bus, 0x151, [1, 1, 100, 0xAD, 0, 0, 0, 0])
                command = self.send(command_target, bus, np.r_[state[:6], np.clip(state[6], 0, self.cfg['gripper_max_m'])], self.cfg)
                self.tracking.record(command, time.monotonic())
                self.send(transmit, bus, 0x471, [7, 2, 0, 0, 0, 0, 0, 0])
                end = time.monotonic() + 2
                while True:
                    if self.stop.is_set():
                        raise RuntimeError('启动已中止')
                    self.heartbeat.value = time.monotonic()
                    status, enabled = self.follower.status()
                    if all(enabled) and status[0] == 1 and status[2] == 1:
                        break
                    if time.monotonic() > end:
                        raise RuntimeError('can1 未确认使能/CAN 关节模式，停止')
                    self.send(command_target, bus, command, self.cfg)
                    self.tracking.record(command, time.monotonic())
                    time.sleep(.01)
                if (self.mit is not None and isinstance(bus, RemoteBus)
                        and not (get_link().metadata or {}).get('mit_follow')):
                    raise RuntimeError('LubanCat 端 wired_node 还没有 MIT 支持：请先升级 LubanCat，'
                                       '或把 config.json 里 mit_assist.enabled 改成 false')
                if self.mit is not None:
                    self.mit.reset()
                remote = isinstance(bus, RemoteBus)
                link = get_link() if remote else None
                if remote:
                    bus.async_enabled = link.start_async_follow()
                self.ready = True
                self.phase = ('跟随已启动（MIT 助力）· 回车记录，空格保存，Esc 停止' if self.mit is not None
                              else '跟随已启动 · 回车记录，空格保存，Esc 停止')
                previous = time.monotonic()
                following_since = previous
                deadline = previous
                mode_at = previous - 1 if self.mit is not None else previous   # MIT: send MOVE M at once
                stream = FollowSamples(command, mode_at) if remote and bus.async_enabled else None
                planned = command
                partial_since = None
                timing = ControlTiming(self.cfg['control_hz'])
                control_gap = get_link().timing['control_gap'] if isinstance(bus, RemoteBus) else .1
                while not self.stop.is_set():
                    now = time.monotonic()
                    cycle = timing.begin(now, self._episode_id())
                    if now - previous > control_gap:
                        raise RuntimeError('控制循环延迟超过 %.0f ms' % (control_gap*1000))
                    if stream is not None:
                        stream.accept(self, link.drain_targets())
                        command, mode_at = stream.confirmed, stream.mode_at
                        cycle.mark('target_confirmations')
                    require_capture(self.cameras)
                    cycle.mark('camera_health')
                    status, _ = self.follower.status(require_enabled=True)
                    cycle.mark('follower_status')
                    if status[0] != 1 or status[2] not in ((1, 6) if self.mit is not None else (1,)):
                        raise RuntimeError('can1 模式意外改变')
                    link_response = probe.check()
                    if self.leader.emergency_since(following_since):
                        raise RuntimeError('收到 can0 急停指令，停止两臂')
                    cycle.mark('leader_heartbeat_and_emergency')
                    partial_input = False
                    try:
                        desired, leader_times = self.desired()
                        last_desired, last_leader_times = desired.copy(), leader_times.copy()
                        last_leader_raw = self.latest_leader_raw.copy()
                        self.leader_holding = False
                        partial_since = None
                    except FramesUnavailable:
                        # At rest the native leader emits no frames. Retain the
                        # last input timestamp and finish following that position
                        # while independent liveness stays valid.
                        desired, leader_times = last_desired.copy(), last_leader_times.copy()
                        self.leader_holding = True
                        if self.leader.has_recent_leader():
                            partial_input = True
                            partial_since = now if partial_since is None else partial_since
                            if now-partial_since > .05:
                                raise RuntimeError('主臂部分报文持续缺失，停止保护')
                        else:
                            partial_since = None
                    cycle.mark('leader_position_and_gripper')
                    state, state_times = self.follower.vector()
                    cycle.mark('follower_position')
                    self.tracking.check(command, state, state_times, now)
                    cycle.mark('tracking_check')
                    if self.gain_watcher is not None:
                        retuned = self.gain_watcher.take()      # live kp/kd from mit_tuner.py
                        if retuned is not None:
                            self.mit.retune(retuned, now)
                    effort = read_efforts(self.follower, strict=self.mit is not None)
                    if self.mit is not None:
                        self.oscillation.update(now, effort)   # motor chatter -> stop (damping)
                    dt = min(max(now - previous, .0001), .03)
                    if stream is None:
                        target = command if partial_input else bounded_target(desired, command, dt, self.cfg)
                    else:
                        # Integrate from the last submitted reference at the normal
                        # rate, but never run further ahead of confirmed CAN than
                        # the existing maximum one-cycle slew allowance (30 ms).
                        target = command if partial_input else bounded_target(desired, planned, dt, self.cfg)
                        target = stream.constrain(target, self.cfg, self.mit)
                        if (self.mit is not None and mode_at < following_since
                                and bus.follow_recovering()):
                            raise RuntimeError('首次 MIT 模式未确认，停止保护')
                    if self.stop.is_set():
                        break
                    mode_due = now - mode_at > .1 and not (remote and bus.follow_recovering())
                    refresh_mode = mode_due and remote and bus.supports_follow_mode_batch()
                    cycle.mark('target_and_mode')
                    if stream is not None and mode_due and not refresh_mode:
                        raise RuntimeError('板端不再支持随目标刷新跟随模式')
                    if mode_due and not refresh_mode:
                        mode = MIT_MODE_FRAME[1] if self.mit is not None else bytes([1, 1, 100, 0xAD, 0, 0, 0, 0])
                        if remote:
                            if self.send(bus.send_batch, [(0x151, mode)], follow=True):
                                mode_at = now
                        else:
                            self.send(transmit, bus, 0x151, mode)
                            mode_at = now
                    if self.mit is not None:
                        applied = self.send(self.mit.command, bus, target, state, now, self.cfg,
                                            follow=True, refresh_mode=refresh_mode)
                    else:
                        applied = self.send(command_target, bus, target, self.cfg, follow=True,
                                            refresh_mode=refresh_mode)
                    cycle.mark('command_return')
                    if applied is not None:
                        sample = {'t': now, 'state': state.copy(),
                                  'action': applied.copy(), 'leader': desired.copy(),
                                  'state_times': state_times, 'leader_times': leader_times,
                                  'leader_hold': self.leader_holding, 'leader_link_response': link_response,
                                  'leader_raw': last_leader_raw.copy(), 'gripper_saturated': self.gripper_saturated,
                                  'target_backfilled': False}
                        if self.base is not None:
                            # Every sample carries both keys (NaN when the link is down):
                            # the writer picks its columns from the first sample of a batch.
                            sample['base_cmd'], sample['base_cmd_t'] = base_sample(self.base, now)
                        if stream is not None:
                            planned = applied
                            stream.stage(bus.last_target_seq, sample, effort, self.mit)
                        else:
                            if refresh_mode:
                                mode_at = now
                            command = applied
                            sent_at = bus.last_send_monotonic if remote else time.monotonic()
                            self.tracking.record(command, sent_at)
                            if self.telemetry is not None:
                                tau = self.mit.last['sent_tau'] if self.mit is not None else np.zeros(6)
                                self.telemetry.add(now, command, state, effort, tau,
                                                   self.mit is not None, sent_at=sent_at)
                                cycle.mark('mit_telemetry')
                            sample['t_send'] = sent_at
                            if remote:
                                freeze_remote_timing(sample, bus, link)
                            self.publish_sample(sample)
                        cycle.mark('record_sample_enqueue')
                    self.heartbeat.value = time.monotonic()
                    previous = now
                    deadline += 1 / self.cfg['control_hz']
                    if deadline < time.monotonic():
                        deadline = time.monotonic()
                    cycle.next_deadline = deadline
                    cycle.mark('deadline_scheduled')
                    self.stop.wait(max(0, deadline - time.monotonic()))
        except Exception as e:
            self.stop_async(describe(e))
        finally:
            self.ready = False
            self.stop_async('停止事件已触发，来源未报告')
            if self.armed.is_set():
                errors = emergency(self.stop_channels())
                if errors:
                    self.error = (self.error or '') + ' 急停发送失败: ' + str(errors)
            fault = self.error not in ('操作员停止', '采集窗口关闭')
            if fault and getattr(self, 'stop_trace', None) is not None:
                wifi_trace.notify(self.stop_trace, 'control_end', self.stop_context.get('mono', time.monotonic()),
                                  guard=self.watchdog_code.value, control=self.heartbeat.value,
                                  ui=self.ui_heartbeat.value, episode=self.stop_context.get('episode'),
                                  queue=self.stop_context.get('queue_depth'))
            if probe is not None:
                probe.close()
            ep = self.episode
            if ep is not None and not ep.stop.is_set():
                ep.finish(self.error or '跟随停止，当前条不用于训练')
            self.closed.set()
            self.guard.join(2)
            if timing is not None:
                timing.close(self.error if fault else None)
            if self.gain_watcher is not None:
                self.gain_watcher.close()
            if fault and self.telemetry is not None:
                self.telemetry.flush(self.error, {'mit_assist': self.cfg.get('mit_assist')})

    def close(self):
        self.request_stop('采集窗口关闭')
        self.thread.join(3)
        if self.thread.is_alive():
            emergency((self.cfg['leader'], self.cfg['follower']))


class PassiveSampler:
    """Read-only end-to-end timing diagnostic. Contains no transmit path."""
    def __init__(self, cfg, leader, follower):
        self.cfg, self.leader, self.follower = cfg, leader, follower
        self.stop = threading.Event()
        self.history, self.lock = collections.deque(maxlen=500), threading.Lock()
        self.episode, self.error, self.ready = None, None, True
        self.base = base_reader()
        self.ui_heartbeat = types.SimpleNamespace(value=time.monotonic())
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        deadline = time.monotonic()
        while not self.stop.is_set():
            try:
                state, state_times = self.follower.vector()
                try:
                    leader, leader_times = self.leader.vector(leader=True)
                except FramesUnavailable:
                    try:
                        leader, leader_times = self.leader.vector()
                    except FramesUnavailable:
                        # A stopped native leader may be silent. A read-only
                        # camera/feedback diagnostic must not wake or move it.
                        leader, leader_times = np.full(7, np.nan), np.full(4, np.nan)
                now = time.monotonic()
                sample = {'t': now, 't_send': now, 'state': state, 'action': np.zeros(7),
                          'leader': leader, 'state_times': state_times, 'leader_times': leader_times}
                if self.base is not None:
                    sample['base_cmd'], sample['base_cmd_t'] = base_sample(self.base, now)
                with self.lock:
                    self.history.append(sample)
                if self.episode is not None and not self.episode.stop.is_set():
                    self.episode.append_raw(sample)
            except Exception as e:
                self.error = str(e)
                self.stop.set()
                if self.episode:
                    self.episode.finish(self.error)
                break
            deadline += 1 / self.cfg['control_hz']
            if deadline < time.monotonic():
                deadline = time.monotonic()
            self.stop.wait(max(0, deadline-time.monotonic()))

    sample_before = Controller.sample_before

    def request_stop(self, reason='diagnostic stop'):
        self.stop.set()

    def close(self):
        self.stop.set()
        self.thread.join(1)
