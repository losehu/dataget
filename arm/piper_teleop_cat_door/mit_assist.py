"""Door variant: follower JointMitCtrl (0x15A-0x15F) with a pull-back feed-forward torque.

Per joint the motor driver applies   tau = kp*(pos_ref-q) + kd*(vel_ref-dq) + t_ref.
pos_ref is exactly the target the position-mode program would send (labels unchanged).
t_ref is an extra torque that only acts once the follower falls behind its target:

  space "joint":      tau_j = sign(e_j) * min(gain_j * (|e_j| - deadband_j), max_j)
                      e = target - q, so each joint is always pulled toward its own target.
  space "cartesian":  F = unit(dx) * min(k * (|dx| - deadband), F_max),  dx = p(target) - p(q)
                      tau = Jv(q)^T F   (Jv: 3x6 position Jacobian of the flange, modified DH
                      identical to piper_sdk C_PiperForwardKinematics, dh_is_offset=1)

Both forms derive the direction from the current error and pose, never a fixed offset.
The result is clipped per joint, slew-limited and masked to assist_joints.
The software tracking guard (control.TrackingGuard) is unchanged.
"""
import math
import queue
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path

import numpy as np

MIT_IDS = tuple(range(0x15A, 0x160))
MIT_MODE_FRAME = (0x151, bytes([1, 6, 0, 0xAD, 0, 0, 0, 0]))   # CAN ctrl, MOVE M (V3: 0x06), MIT; = SDK V3 demo
HIGH_SPEED_IDS = tuple(range(0x251, 0x257))
EFFORT_COEF = np.array([1.18125]*3 + [0.95844]*3)   # piper_sdk cal_effort, mA -> mNm

# piper_sdk _JointMitCtrl fixed ranges (do not change)
# piper_sdk V3 (firmware V1.8-8+): t_ref 12 bit over +-16 Nm, no CRC
P_RANGE, V_RANGE, KP_RANGE, KD_RANGE, T_RANGE = (-12.5, 12.5), (-45.0, 45.0), (0.0, 500.0), (-5.0, 5.0), (-16.0, 16.0)
# Our own, stricter limits (also enforced on LubanCat by wired_common.validate_frames)
KP_LIMIT, KD_LIMIT, T_LIMIT = 300.0, 5.0, 8.0


def _f2u(x, rng, bits):
    lo, hi = rng
    x = min(max(float(x), lo), hi)
    return int((x - lo) * float((1 << bits) - 1) / (hi - lo))   # same truncation as piper_sdk


def _u2f(u, rng, bits):
    lo, hi = rng
    return u * (hi - lo) / float((1 << bits) - 1) + lo


def encode_mit(pos, vel, kp, kd, t_ref):
    p = _f2u(pos, P_RANGE, 16)
    v = _f2u(vel, V_RANGE, 12)
    k = _f2u(kp, KP_RANGE, 12)
    d = _f2u(kd, KD_RANGE, 12)
    t = _f2u(t_ref, T_RANGE, 12)
    b = [(p >> 8) & 0xFF, p & 0xFF, (v >> 4) & 0xFF, ((v & 0xF) << 4) | ((k >> 8) & 0xF),
         k & 0xFF, (d >> 4) & 0xFF, ((d & 0xF) << 4) | ((t >> 8) & 0xF), t & 0xFF]
    return bytes(b)


def decode_mit(data):
    """Return (pos, vel, kp, kd, t_ref) from a V3 JointMitCtrl payload."""
    b = bytes(data)
    if len(b) != 8:
        raise ValueError('MIT frame length')
    p = (b[0] << 8) | b[1]
    v = (b[2] << 4) | (b[3] >> 4)
    k = ((b[3] & 0xF) << 8) | b[4]
    d = (b[5] << 4) | (b[6] >> 4)
    t = ((b[6] & 0xF) << 8) | b[7]
    return (_u2f(p, P_RANGE, 16), _u2f(v, V_RANGE, 12), _u2f(k, KP_RANGE, 12),
            _u2f(d, KD_RANGE, 12), _u2f(t, T_RANGE, 12))


# ---- kinematics (modified DH, piper_sdk piper_fk.py with dh_is_offset=1, metres) ----
_A = np.array([0, 0, 285.03, -21.98, 0, 0]) / 1000
_ALPHA = np.array([0, -math.pi/2, 0, math.pi/2, -math.pi/2, math.pi/2])
_THETA = {1: np.array([0, -math.pi*172.22/180, -102.78/180*math.pi, 0, 0, 0]),
          0: np.array([0, -math.pi*174.22/180, -100.78/180*math.pi, 0, 0, 0])}
_D = np.array([123, 0, 0, 250.75, 0, 91]) / 1000


def fk_position(q, dh_is_offset=1):
    T = np.eye(4)
    for i in range(6):
        th = q[i] + _THETA[dh_is_offset][i]
        ca, sa, ct, st = math.cos(_ALPHA[i]), math.sin(_ALPHA[i]), math.cos(th), math.sin(th)
        T = T @ np.array([[ct, -st, 0, _A[i]],
                          [st*ca, ct*ca, -sa, -sa*_D[i]],
                          [st*sa, ct*sa, ca, ca*_D[i]],
                          [0, 0, 0, 1]])
    return T[:3, 3].copy()


def position_jacobian(q, dh_is_offset=1, h=1e-6):
    q = np.asarray(q[:6], dtype=float)
    J = np.zeros((3, 6))
    for j in range(6):
        dq = np.zeros(6)
        dq[j] = h
        J[:, j] = (fk_position(q+dq, dh_is_offset) - fk_position(q-dq, dh_is_offset)) / (2*h)
    return J


def _six(value, name, lo, hi):
    a = np.broadcast_to(np.asarray(value, dtype=float), (6,)).copy()
    if not np.isfinite(a).all() or np.any(a < lo) or np.any(a > hi):
        raise RuntimeError('mit_assist.%s 必须在 [%g, %g] 内（一个数或六个数）' % (name, lo, hi))
    return a


class MitAssist:
    def __init__(self, cfg):
        m = dict(cfg['mit_assist'])
        self.space = m.get('space', 'joint')
        if self.space not in ('joint', 'cartesian'):
            raise RuntimeError('mit_assist.space 只能是 joint 或 cartesian')
        self.kp = _six(m['kp'], 'kp', 0, KP_LIMIT)
        self.kd = _six(m['kd'], 'kd', 0, KD_LIMIT)
        self.deadband = np.radians(_six(m['deadband_deg'], 'deadband_deg', 0, 10))
        self.gain = np.degrees(_six(m['gain_nm_per_deg'], 'gain_nm_per_deg', 0, 2))   # -> Nm/rad
        self.tmax = _six(m['max_torque_nm'], 'max_torque_nm', 0, T_LIMIT)
        self.mask = _six(m.get('assist_joints', 1), 'assist_joints', 0, 1) > 0
        self.slew = float(m.get('slew_nm_per_s', 15.0))
        self.vel_ff = bool(m.get('velocity_feedforward', True))
        self.vel_max = float(m.get('velocity_feedforward_max_rad_s', 4.0))
        # vel_ref is differentiated from 120 Hz targets -> noisy during fast moves; kd multiplies it.
        self.vel_tau = float(m.get('velocity_filter_s', .04))
        # Light low-pass of the position target (hand jitter); the old firmware smoothed it internally.
        self.pos_tau = _six(m.get('position_filter_s', 0), 'position_filter_s', 0, .1)
        if not 0 <= self.vel_tau <= .2:
            raise RuntimeError('mit_assist.velocity_filter_s 必须在 [0, 0.2] 秒内')
        c = dict(m.get('cartesian', {}))
        self.k_cart = float(c.get('stiffness_n_per_mm', 1.0)) * 1000      # N/m
        self.db_cart = float(c.get('deadband_mm', 5.0)) / 1000
        self.f_max = float(c.get('max_force_n', 20.0))
        self.engage_window = float(m.get('engage_window_s', .5))
        self.engage_max = math.radians(float(m.get('engage_max_error_deg', 4.0)))
        dh = m.get('dh_is_offset', cfg.get('dh_is_offset', 1))
        if dh not in (0, 1):
            raise RuntimeError('dh_is_offset 必须为 0 或 1')
        self.dh = int(dh)
        if (not 0 < self.slew <= 200 or not 0 <= self.vel_max <= 10 or not 0 <= self.k_cart <= 20000
                or not 0 <= self.db_cart <= .05 or not 0 <= self.f_max <= 80
                or not 0 < self.engage_window <= 2 or not 0 < self.engage_max <= math.radians(10)):
            raise RuntimeError('mit_assist 参数超出允许范围')
        self.reset()

    def retune(self, new, now, ramp=.3):
        """Adopt gains from another (validated) MitAssist while following; kp/kd ramp over `ramp` s."""
        if not math.isfinite(ramp) or ramp <= 0:
            raise ValueError('MIT 增益过渡时间必须为正值')
        # Start a fresh check at the next target, without erasing a prior check
        # that is still in force. Slider changes can arrive faster than a window.
        if self.started is not None and now - self.started <= self.engage_window:
            self._prior_checks.append((self.started, self.e0, self.engage_window, self.engage_max))
        self.started = self.e0 = None
        self._confirm = getattr(new, '_confirm', None)
        self.ramp = (now, ramp, self.kp.copy(), self.kd.copy(), new.kp.copy(), new.kd.copy())
        for name in ('deadband', 'gain', 'tmax', 'mask', 'slew', 'vel_ff', 'vel_max', 'vel_tau', 'pos_tau', 'space',
                     'k_cart', 'db_cart', 'f_max', 'engage_window', 'engage_max', 'dh'):
            setattr(self, name, getattr(new, name))

    def _apply_ramp(self, now):
        if getattr(self, 'ramp', None) is None:
            return
        start, length, kp0, kd0, kp1, kd1 = self.ramp
        a = min(1.0, max(0.0, (now - start) / length))
        self.kp, self.kd = kp0 + (kp1 - kp0) * a, kd0 + (kd1 - kd0) * a
        if a >= 1.0:
            self.ramp = None

    def reset(self):
        self.ramp = None
        self._prior_checks = []
        self._confirm = None
        self.tau = np.zeros(6)
        self.stream_tau_bounds = None
        self.vel_f = np.zeros(6)
        self.ref = None           # filtered position target (state)
        self.ref_t = None
        self.prev = None          # (time, target)
        self.started = None
        self.e0 = None            # |error| when MIT took over (pre-existing lag is not a fault)
        self.last = dict(tau=np.zeros(6), desired=np.zeros(6), force=np.zeros(3))

    def desired_torque(self, target, q):
        e = np.asarray(target[:6], float) - np.asarray(q[:6], float)
        force = np.zeros(3)
        if self.space == 'joint':
            mag = np.minimum(self.gain * np.maximum(np.abs(e) - self.deadband, 0), self.tmax)
            tau = np.sign(e) * mag
        else:
            dx = fk_position(target, self.dh) - fk_position(q, self.dh)
            n = float(np.linalg.norm(dx))
            if n > self.db_cart:
                force = dx / n * min(self.k_cart * (n - self.db_cart), self.f_max)
            tau = position_jacobian(q, self.dh).T @ force
            tau = np.clip(tau, -self.tmax, self.tmax)
        return np.where(self.mask, tau, 0.0), force

    @staticmethod
    def _check_growth(now, error, start, baseline, window, limit):
        if now - start > window:
            return
        growth = error - baseline
        if np.max(growth) > limit:
            j = int(np.argmax(growth))
            raise RuntimeError('MIT 接管或调参 %.2f s 内 J%d 偏离增加 %.1f°（%.1f°→%.1f°，上限 +%.1f°），停止'
                               % (now-start, j+1, math.degrees(growth[j]), math.degrees(baseline[j]),
                                  math.degrees(error[j]), math.degrees(limit)))

    def step(self, target, q, now):
        """Advance the assist torque. Returns (tau, vel_ref)."""
        self._apply_ramp(now)
        error = np.abs(np.asarray(target[:6], float) - np.asarray(q[:6], float))
        if self._prior_checks:
            self._prior_checks = [c for c in self._prior_checks if now - c[0] <= c[2]]
            for check in self._prior_checks:
                self._check_growth(now, error, *check)
        if self.started is None:
            self.started, self.e0 = now, error
        self._check_growth(now, error, self.started, self.e0, self.engage_window, self.engage_max)
        desired, force = self.desired_torque(target, q)
        if self.prev is None:
            dt, vel = 0.0, np.zeros(6)
        else:
            dt = min(max(now - self.prev[0], 1e-4), .03)
            vel = (np.asarray(target[:6], float) - self.prev[1]) / dt if self.vel_ff else np.zeros(6)
        if self.vel_tau > 0 and dt > 0:          # first-order low-pass of the velocity feed-forward
            self.vel_f = self.vel_f + dt / (self.vel_tau + dt) * (vel - self.vel_f)
            vel = self.vel_f.copy()
        vel = np.clip(vel, -self.vel_max, self.vel_max)
        self.tau = self.tau + np.clip(desired - self.tau, -self.slew*dt, self.slew*dt)
        if self.stream_tau_bounds is not None:
            self.tau = np.clip(self.tau, *self.stream_tau_bounds)
        self.prev = (now, np.asarray(target[:6], float).copy())
        self.last = dict(tau=self.tau.copy(), desired=desired, force=force)
        return self.tau.copy(), vel

    def smooth_target(self, target, now):
        """First-order low-pass per joint (time constant pos_tau; 0 = pass through)."""
        x = np.asarray(target[:6], float)
        if self.ref is None:
            self.ref, self.ref_t = x.copy(), now
        dt = min(max(now - self.ref_t, 0.0), .03)
        a = np.where(self.pos_tau > 0, dt / np.maximum(self.pos_tau + dt, 1e-9), 1.0)
        self.ref = self.ref + a * (x - self.ref)
        self.ref_t = now
        return np.r_[self.ref, np.asarray(target[6:], float)]

    def frames(self, target, q, now):
        target = self.smooth_target(target, now)
        tau, vel = self.step(target, q, now)
        frames = [(MIT_IDS[j], encode_mit(target[j], vel[j], self.kp[j], self.kd[j], tau[j])) for j in range(6)]
        decoded = np.asarray([decode_mit(d) for _, d in frames])
        self.last['encoded_tau'] = decoded[:, 4].copy()
        return frames, decoded[:, 0]

    def command(self, bus, target, q, now, cfg, *, follow=False, refresh_mode=False):
        """MIT counterpart of hardware.command_target; returns the quantized values sent."""
        frames, sent_pos = self.frames(target, q, now)
        grip = int(round(target[6] * 1e6))
        import struct
        frames.append((0x159, struct.pack('>iHBB', grip, cfg['gripper_effort'], 1, 0)))
        if hasattr(bus, 'send_batch'):
            if bus.send_batch(frames, follow=follow, refresh_mode='mit' if refresh_mode else False) is False:
                return None
        else:   # follower on a local SocketCAN bus
            from hardware import transmit
            if refresh_mode:
                transmit(bus, *MIT_MODE_FRAME)
            for cid, data in frames:
                transmit(bus, cid, data)
        self.last['sent_tau'] = self.last.pop('encoded_tau')
        # For streaming, only a receipt for this gain generation may acknowledge
        # retuning. The control thread holds that callback with its sample.
        if (self.ramp is None and self._confirm is not None
                and getattr(bus, 'async_enabled', False) is not True):
            self._confirm()  # queue only, watcher owns file I/O
            self._confirm = None
        return np.r_[sent_pos, grip / 1e6]


def read_efforts(reader, *, strict=False):
    """Only position mode may omit the high-speed effort frames."""
    try:
        frames = reader.get(list(HIGH_SPEED_IDS), max_age=.1)
        if len(frames) != 6 or any(len(d) < 4 or not math.isfinite(t) for d, t in frames):
            raise ValueError('力矩帧不完整或时间无效')
        cur = np.array([int.from_bytes(d[2:4], 'big', signed=True) for d, _ in frames], dtype=float)
    except Exception as error:
        if strict:
            raise RuntimeError('MIT 振荡保护缺少有效力矩反馈（时限 100 ms），已停止：'
                               + (str(error) or type(error).__name__)) from error
        return np.full(6, np.nan)
    return cur * EFFORT_COEF / 1000.0


class MitTelemetry:
    """One row per successful send. t/q/effort describe the cycle before sending,
    target/tau the decoded command, and t_send the bus timestamp in the ARM clock.
    The first 26 columns preserve the original layout.
    """
    COLS = (['t'] + ['target%d' % j for j in range(1, 7)] + ['q%d' % j for j in range(1, 7)]
            + ['effort%d' % j for j in range(1, 7)] + ['tau_assist%d' % j for j in range(1, 7)] + ['mit', 't_send'])

    def __init__(self, folder, rows=120*60*15):
        self.folder = Path(folder)
        # Absolute monotonic seconds exceed float32 resolution at 120 Hz.
        self.buf = np.full((rows, len(self.COLS)), np.nan, dtype=np.float64)
        self.n = 0

    def add(self, now, target, q, effort, tau, mit, *, sent_at=None):
        i = self.n % len(self.buf)
        row = self.buf[i]
        row[0] = now
        row[1:7] = target[:6]
        row[7:13] = q[:6]
        row[13:19] = effort
        row[19:25] = tau
        row[25] = 1.0 if mit else 0.0
        row[26] = np.nan if sent_at is None else sent_at
        self.n += 1

    def flush(self, reason, meta):
        if self.n == 0:
            return
        size = len(self.buf)
        data = self.buf[:self.n] if self.n <= size else np.roll(self.buf, -(self.n % size), axis=0)
        data = data.copy()
        self.n = 0

        def write():
            tmp = None
            try:
                self.folder.mkdir(exist_ok=True)
                path = self.folder / time.strftime('mit_telemetry_%Y%m%d_%H%M%S.npz')
                with tempfile.NamedTemporaryFile(dir=self.folder, suffix='.tmp', delete=False) as tmp:
                    np.savez_compressed(tmp, data=data, columns=np.array(self.COLS),
                                        stop_reason=str(reason or ''), meta=str(meta))
                Path(tmp.name).replace(path)
            except Exception as error:   # telemetry must never affect control
                if tmp is not None:
                    with suppress(OSError):
                        Path(tmp.name).unlink(missing_ok=True)
                print('MIT telemetry write failed: ' + str(error), flush=True)
        worker = threading.Thread(target=write, name='mit-telemetry-writer', daemon=False)
        worker.start()
        return worker


class OscillationGuard:
    """Stop on motor chatter: torque swinging back and forth with a large amplitude.

    Within the last `window` s, a joint trips when its torque peak-to-peak exceeds p2p_limit
    AND it reversed direction at least `reversals` times. A door push (large but steady
    torque) or ordinary motion (slow, few reversals) does not trip.
    """
    def __init__(self, p2p_limit=(8, 8, 8, 3, 3, 3), window=.3, reversals=4):
        self.limit = np.broadcast_to(np.asarray(p2p_limit, float), (6,)).copy()
        self.window, self.reversals = float(window), int(reversals)
        if not np.all(np.isfinite(self.limit) & (self.limit > 0)):
            raise ValueError('MIT 振荡保护阈值必须为有限正值')
        self.t, self.f = [], []

    def reset(self):
        self.t, self.f = [], []

    def update(self, now, effort):
        if np.shape(effort) != (6,) or not np.isfinite(effort).all():
            self.reset()
            raise RuntimeError('MIT 振荡保护力矩反馈无效，已停止')
        self.t.append(now)
        self.f.append(np.asarray(effort, float).copy())
        while self.t and self.t[0] < now - self.window:
            self.t.pop(0)
            self.f.pop(0)
        if len(self.f) < 6:
            return
        f = np.array(self.f)
        p2p = f.max(0) - f.min(0)
        for j in np.flatnonzero(p2p > self.limit):
            dev = f[:, j] - f[:, j].mean()
            s = np.sign(dev[np.abs(dev) > p2p[j] / 4])
            flips = int(np.sum(s[1:] != s[:-1]))
            if flips >= self.reversals:
                raise RuntimeError('J%d 力矩振荡（%.1f s 内峰峰值 %.1f N·m，来回 %d 次），已停止；需降低 kp/kd'
                                   % (j+1, self.window, p2p[j], flips))


class GainWatcher:
    """Poll mit_assist.json (written by mit_tuner.py) and hand validated gains to the control loop."""
    def __init__(self, path, cfg, log_dir, period=.2):
        import json as _json
        self._json = _json
        self.path, self.cfg, self.log_dir, self.period = Path(path), dict(cfg), Path(log_dir), period
        self.lock = threading.Lock()
        self.pending = None
        self.confirmed = queue.SimpleQueue()
        self.stop = threading.Event()
        try:
            self.mtime = self.path.stat().st_mtime_ns
        except OSError:
            self.mtime = None
        self.thread = threading.Thread(target=self.run, name='mit-gain-watcher', daemon=True)
        self.thread.start()

    def take(self):
        with self.lock:
            p, self.pending = self.pending, None
        return p

    def _ack(self, **fields):
        fields['time'] = time.strftime('%H:%M:%S')
        try:
            self.log_dir.mkdir(exist_ok=True)
            tmp = self.log_dir / 'mit_live_ack.json.tmp'
            tmp.write_text(self._json.dumps(fields, ensure_ascii=False))
            tmp.replace(self.log_dir / 'mit_live_ack.json')
            with (self.log_dir / 'mit_gain_changes.jsonl').open('a') as f:
                f.write(self._json.dumps(dict(fields, wall=time.time()), ensure_ascii=False) + '\n')
        except OSError as error:
            print('MIT 参数回执写入失败:', error, flush=True)

    def run(self):
        while True:
            done = self.stop.wait(self.period)
            while not self.confirmed.empty():
                self._ack(**self.confirmed.get_nowait())
            if done:
                return
            try:
                m = self.path.stat().st_mtime_ns
            except OSError:
                continue
            if m == self.mtime:
                continue
            with self.lock:
                self.pending = None
            try:
                mit_cfg = self._json.loads(self.path.read_text())
                if self.path.stat().st_mtime_ns != m:
                    continue
                for key in ('enabled', 'telemetry', 'oscillation_p2p_nm'):
                    if mit_cfg.get(key) != self.cfg['mit_assist'].get(key):
                        raise ValueError(key + ' 仅在停止后重新启动跟随时读取')
                new = MitAssist(dict(self.cfg, mit_assist=mit_cfg))
            except Exception as error:   # half-written or invalid: keep the running gains
                self.mtime = m
                self._ack(ok=False, mtime_ns=m, error=str(error)[:200])
                continue
            self.mtime = m
            # Polling a valid file alone cannot prove that the new command ran.
            receipt = dict(ok=True, mtime_ns=m, kp=new.kp.tolist(), kd=new.kd.tolist(),
                           gain=np.deg2rad(new.gain).tolist(), max_torque=new.tmax.tolist(),
                           engage_window_s=new.engage_window, engage_max_error_deg=math.degrees(new.engage_max),
                           dh_is_offset=new.dh)
            new._confirm = lambda r=receipt, out=self.confirmed: out.put(r)
            with self.lock:
                self.pending = new

    def close(self):
        self.stop.set()
        self.thread.join(timeout=.3)
