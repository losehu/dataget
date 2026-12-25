"""PiPER V3 CAN transport. Opening readers never transmits robot commands."""
import contextlib
import collections
import fcntl
import json
import math
import os
from pathlib import Path
import socket
import struct
import subprocess
import threading
import time

import can
import wifi_trace
import numpy as np
from wired_client import open_bus, get_link, RemoteBus
from wired_common import LEGACY_GRIPPER_LIMIT, checked_gripper_effort
from link_timing import WIRED_TIMING
from can_diagnostics import decode_can_error, describe_can_error


class FramesUnavailable(RuntimeError):
    """Missing/stale measurements, distinct from a transport or mode fault."""


def camera_timestamp(global_ms, arrival_mono, wall_time, domain):
    """Map SDK host-correlated camera clock into the same monotonic clock as CAN.

    This is a device frame timestamp, not a claim of exact exposure-midpoint time.
    """
    if domain != 'timestamp_domain.global_time':
        return arrival_mono, False
    stamp = global_ms / 1000.0 - (wall_time - arrival_mono)
    return stamp, -.01 <= arrival_mono - stamp <= .2


def check_gripper_effort(cfg, remote):
    effort = checked_gripper_effort(cfg['gripper_effort'])
    limit = checked_gripper_effort(remote.get('gripper_limit', LEGACY_GRIPPER_LIMIT))
    if effort > limit:
        raise RuntimeError(f'夹爪扭矩指令 {effort / 1000:g} N·m 超出 LubanCat 上限 '
                           f'{limit / 1000:g} N·m，请检查两端的 gripper_effort 配置')


def _leader_bus(cfg):
    channel = cfg['leader']
    props = subprocess.check_output(['udevadm', 'info', '-q', 'property', '-p',
                                     '/sys/class/net/' + channel], text=True)
    if 'ID_SERIAL=' + cfg['adapter_serials'][channel] not in props.splitlines():
        raise RuntimeError(channel + ' USB-CAN 序列号不匹配，拒绝控制。')
    info = json.loads(subprocess.check_output(['ip', '-j', '-s', '-details', 'link', 'show', channel]))[0]
    if 'UP' not in info['flags'] or info['linkinfo']['info_data']['bittiming']['bitrate'] != 1000000:
        raise RuntimeError(channel + ' 必须已启用且为 1 Mbps。')
    faults = info['linkinfo'].get('info_xstats')
    # A replug changes the index, and every new fault raises one of the counts.
    history = (info['ifindex'], tuple(sorted(faults.items()))) if faults and 'ifindex' in info else None
    return dict(info['linkinfo']['info_data'], history=history)


_proven = None          # fault history up to which _prove_leader_bus found the bus working


def _bus_usable(bus):
    """The adapter's live error counters outrank the state the driver remembers.

    gs_usb changes its state only when an error frame arrives, and the adapter sends
    none on recovery. After one fault it reports ERROR-WARNING until it is replugged.
    """
    if bus['state'] == 'ERROR-ACTIVE':
        return True
    if bus['state'] not in ('ERROR-WARNING', 'ERROR-PASSIVE'):
        return False
    counters = bus.get('berr_counter')
    if not counters:                            # older adapter firmware cannot report them
        return bus.get('history') is not None and bus['history'] == _proven
    return all(type(counters.get(k)) is int and 0 <= counters[k] < 96 for k in ('tx', 'rx'))


def _check_leader(cfg):
    if not _bus_usable(_leader_bus(cfg)):
        raise RuntimeError(cfg['leader'] + ' CAN 总线处于异常状态，请先检查连接后重新启动 CAN 接口。')


def _prove_leader_bus(cfg, bus, cancelled):
    """For an adapter without error counters: count what the arm answers instead.

    Every answered query lowers the hidden transmit counter by one. It is at most 127
    in ERROR-WARNING and 255 in ERROR-PASSIVE, so that many complete answers without
    a new fault bring it below 96. The proof ends with the next fault or a replug.
    """
    global _proven
    if bus.get('history') is None:
        return False
    needed = (127 if bus['state'] == 'ERROR-WARNING' else 255) - 95
    complete = None                             # frames in one answer; the first two must agree
    with open_bus(channel=cfg['leader'], interface='socketcan') as can_bus:
        for turn in range(needed + 2):
            if cancelled():
                return False
            transmit(can_bus, 0x4AF, [1, 0, 0, 0, 0, 0, 0, 0])
            learning = turn < 2
            received, end = 0, time.monotonic() + (.3 if learning else .15)
            while (learning or received < complete) and time.monotonic() < end:
                msg = can_bus.recv(.02)
                if msg is None:
                    continue
                if msg.is_error_frame:
                    return False
                if msg.is_rx and msg.arbitration_id == 0x4AF:
                    received += 1
            if not received or received != (complete or received):
                return False
            complete = complete or received
    now = _leader_bus(cfg)
    if now['history'] != bus['history'] or now['state'] != bus['state']:
        return False
    _proven = bus['history']
    return True


def settle_leader_bus(cfg, cancelled=lambda: False, timeout=2.):
    """Work off the transmit errors of a past fault with firmware queries. No motion.

    Every answered frame lowers the adapter's counter by one. Idle only, under
    arm_locks. A bus that is still broken raises, exactly as before.
    """
    channel = cfg['leader']
    bus = _leader_bus(cfg)
    if _bus_usable(bus) or bus['state'] not in ('ERROR-WARNING', 'ERROR-PASSIVE'):
        return False
    query_firmware(channel)                     # the arm must answer first
    if not bus.get('berr_counter'):
        return _prove_leader_bus(cfg, bus, cancelled)
    end = time.monotonic() + timeout
    with open_bus(channel=channel, interface='socketcan') as can_bus:
        while not cancelled() and time.monotonic() < end:
            for _ in range(16):
                transmit(can_bus, 0x4AF, [1, 0, 0, 0, 0, 0, 0, 0])
                time.sleep(.004)
            if _bus_usable(_leader_bus(cfg)):
                return True
    return False


def _check_follower(cfg):
    remote = get_link().require_ready()
    if (remote['serial'] != cfg['remote_adapter_serial'] or remote['bitrate'] != 1000000):
        raise RuntimeError('LubanCat 从臂 USB-CAN 身份不匹配，拒绝控制')
    check_gripper_effort(cfg, remote)


def check_interfaces(cfg):
    _check_leader(cfg)
    _check_follower(cfg)


@contextlib.contextmanager
def arm_locks(cfg):
    locks = []
    try:
        for channel in sorted((cfg['leader'], cfg['follower'])):
            p = Path(cfg['lock_root']) / ('.' + channel + '.lock')
            f = p.open('a')
            locks.append(f)
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    except BlockingIOError:
        raise RuntimeError('已有校准/回零/遥操程序占用机械臂，请先退出。')
    finally:
        for f in locks:
            f.close()


def transmit(bus, cid, data):
    bus.send(can.Message(arbitration_id=cid, data=bytes(data), is_extended_id=False), timeout=.02)


def query_firmware(channel, timeout=1.0):
    """Read-only liveness check; works even when leader streaming is suspended."""
    parts = []
    with open_bus(channel=channel, interface='socketcan') as bus:
        transmit(bus, 0x4AF, [1, 0, 0, 0, 0, 0, 0, 0])
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            msg = bus.recv(min(.05, max(0, end-time.monotonic())))
            if msg is not None and msg.is_rx and not msg.is_error_frame and msg.arbitration_id == 0x4AF:
                parts.append(bytes(msg.data))
    if not parts:
        raise RuntimeError(channel + ' 本体未回复固件查询，请检查机械臂供电与 CAN 连接')
    return b''.join(parts).replace(b'\0', b'').decode('ascii', errors='replace')


def restore_leader_drag(bus):
    # Official ReqMasterArmMoveToHome(mode=0) / restore_leader_drag_mode().
    transmit(bus, 0x191, [1, 0, 0, 0, 0, 0, 0, 0])


def request_leader_home(bus):
    # Official mode=2: home the leader while retaining its outgoing linkage data.
    # The buses are independent; can1 is homed separately, never raw-bridged.
    # Firmware owns this trajectory; 0x191 exposes no velocity parameter.
    transmit(bus, 0x191, [1, 0, 1, 0, 0, 0, 0, 0])


def command_joint_zero(bus):
    """Existing calibrated joint zero. Does not change hardware calibration."""
    for cid in (0x155, 0x156, 0x157):
        transmit(bus, cid, bytes(8))


def startup_joint_target():
    """Absolute startup pose in the existing calibration, in radians."""
    return np.radians([-90.0, 0.0, 0.0, 0.0, 0.0, 0.0])


def command_joint_pose(bus, target):
    """Send six joint positions only; leave the gripper and calibration alone."""
    target = np.asarray(target, dtype=float)
    if target.shape != (6,) or not np.isfinite(target).all():
        raise RuntimeError('初始关节目标必须为六个有效角度')
    joints = np.rint(target * 180000 / math.pi)
    if np.any(np.abs(joints) > np.iinfo(np.int32).max):
        raise RuntimeError('初始关节目标超出 CAN 编码范围')
    frames = [(0x155+pair, struct.pack('>ii', int(joints[2*pair]), int(joints[2*pair+1])))
              for pair in range(3)]
    if isinstance(bus, RemoteBus):
        bus.send_batch(frames)
    else:
        for cid, data in frames:
            transmit(bus, cid, data)


class FirmwareHeartbeat:
    """Read-only 5 Hz liveness queries for a leader that is silent at rest.

    Only response frames newer than the current query count. Buffered responses
    cannot keep a disconnected device alive. This never sends motion commands.
    """
    def __init__(self, channel):
        self.channel = channel
        self.last_response = 0.0
        self.error = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        try:
            # This socket sleeps between queries. Keep continuous joint traffic
            # out of its kernel receive queue, especially during path planning.
            # CanReader has its own unfiltered socket for motion and errors.
            with open_bus(channel=self.channel, interface='socketcan',
                          can_filters=[dict(can_id=0x4AF, can_mask=0x7FF, extended=False)]) as bus:
                while not self.stop.is_set():
                    start = time.monotonic()
                    sent_wall = time.time()
                    transmit(bus, 0x4AF, [1, 0, 0, 0, 0, 0, 0, 0])
                    while not self.stop.is_set() and time.monotonic() - start < .15:
                        m = bus.recv(.02)
                        if (m is not None and m.is_rx and not m.is_error_frame and not m.is_extended_id
                                and not m.is_remote_frame and m.arbitration_id == 0x4AF
                                and len(m.data) and m.timestamp >= sent_wall):
                            self.last_response = time.monotonic() - max(0, time.time() - m.timestamp)
                    self.stop.wait(max(0, .2 - (time.monotonic() - start)))
        except Exception as e:
            self.error = str(e)

    def check(self):
        if self.error:
            raise RuntimeError('can0 通信检查失败: ' + self.error)
        if time.monotonic() - self.last_response > .5:
            raise RuntimeError('can0 在线查询超过 500 ms 无回复，停止保护')
        return self.last_response

    def close(self):
        self.stop.set()
        self.thread.join(.5)


def emergency(channels):
    errors = []
    for channel in channels:
        try:
            with open_bus(channel=channel, interface='socketcan') as bus:
                for _ in range(3):
                    transmit(bus, 0x150, [1, 0, 0, 0, 0, 0, 0, 0])
        except Exception as e:
            errors.append(channel + ': ' + str(e))
    return errors


def watchdog(parent_pid, heartbeat, ui_heartbeat, armed, stop, closed, channels, network_last=None, reason_code=None, notifier=None,
             leader_resting=None):
    """Independent process; catches stalled GUI/control threads and main-process death.

    channels is (leader, follower). leader_resting is only still set after an
    operator or camera stop that found the leader in native drag mode: it is left there.
    """
    while not closed.wait(.02):
        if not armed.is_set():
            continue
        now = time.monotonic()
        reason = (1 if os.getppid() != parent_pid else
                  2 if now - heartbeat.value > .2 else
                  3 if now - ui_heartbeat.value > .6 else
                  4 if network_last is not None and now-network_last.value > .12 else 0)
        stopped = stop.is_set()
        if stopped or reason:
            if not stopped:
                if reason_code is not None:
                    reason_code.value = reason
                if leader_resting is not None:
                    leader_resting.clear()
            stop.set()
            # Hardware emergency stop is latched. Repeat briefly, then exit so an
            # orphaned watchdog cannot indefinitely fight a later operator reset.
            for attempt in range(10):
                resting = leader_resting is not None and leader_resting.is_set()
                emergency(channels[1:] if resting else channels)
                if not attempt and reason:
                    wifi_trace.notify(notifier, 'watchdog', now, guard=reason,
                                      control=heartbeat.value, ui=ui_heartbeat.value,
                                      peer=network_last.value if network_last is not None else None)
                if closed.wait(.05):
                    break
            return


class CanReader:
    max_age = WIRED_TIMING['follower_feedback_stale']

    def __init__(self, channel):
        self.channel = channel
        # SocketCAN binds to an interface index. Replugging can reuse the name.
        self.ifindex = None if channel == 'netcan0' else socket.if_nametoindex(channel)
        if channel == 'netcan0':
            # Readers are rebuilt on idle transport switches. Local CAN and
            # explicit limits such as the MIT effort check stay unchanged.
            self.max_age = get_link().timing['follower_feedback_stale']
        self.bus = open_bus(channel=channel, interface='socketcan')
        self.frames = {}
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.error = None
        self.fault_latched = False
        self.fault_sequence = 0
        self.last_fault_at = 0.0
        self.error_history = collections.deque(maxlen=64)
        self.last_error_log = {}
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        try:
            while not self.closed.is_set():
                m = self.bus.recv(.05)
                if m is None:
                    continue
                if m.is_error_frame:
                    self.handle_error_frame(m.arbitration_id, m.data)
                    continue
                if m.is_remote_frame or m.is_extended_id or len(m.data) != 8:
                    continue
                now = time.monotonic()
                # SocketCAN kernel timestamp excludes Python queueing delay.
                stamp = now - max(0.0, time.time() - m.timestamp)
                with self.lock:
                    self.frames[m.arbitration_id] = (bytes(m.data), stamp)
        except Exception as e:
            self.error = self.error or str(e) or type(e).__name__

    def handle_error_frame(self, can_id, data):
        now = time.monotonic()
        event = decode_can_error(can_id, data)
        event.update(channel=self.channel, monotonic=now, wall_time=time.time())
        with self.lock:
            self.error_history.append(event)
            if event['fatal']:
                self.fault_latched = True
                self.fault_sequence += 1
                self.last_fault_at = now
                self.error = self.error or describe_can_error(self.channel, event)
        signature = (event['mask'], event['data'])
        if now-self.last_error_log.get(signature, -float('inf')) >= 1:
            self.last_error_log[signature] = now
            try:
                folder = Path(__file__).resolve().parent/'logs'
                folder.mkdir(exist_ok=True)
                with (folder/'can_errors.jsonl').open('a') as stream:
                    stream.write(json.dumps(event, ensure_ascii=False)+'\n')
            except OSError:
                pass  # An unwritable diagnostic log must not suppress protection.

    def clear_fault_after_probe(self, sequence_before_probe, quiet_seconds=.5):
        """Only the explicit, idle operator-retry path may clear a stale latch.

        The caller first checks the live interface state and completes a fresh
        firmware probe. Never call this from a receive loop or a running control.
        """
        with self.lock:
            if not self.thread.is_alive():
                raise RuntimeError(self.channel+' 接收线程已退出，需要重新打开接口')
            if (self.fault_sequence != sequence_before_probe
                    or time.monotonic()-self.last_fault_at < quiet_seconds):
                raise RuntimeError(self.error or self.channel+' CAN 仍不稳定，暂不恢复')
            self.frames.clear()
            self.fault_latched = False
            self.error = None

    def get(self, ids, max_age=None):
        if max_age is None:
            max_age = self.max_age
        if self.error:
            raise RuntimeError(self.error)
        now = time.monotonic()
        with self.lock:
            result = [self.frames.get(i) for i in ids]
        missing = [hex(i) for i, v in zip(ids, result) if v is None or now - v[1] > max_age]
        if missing:
            raise FramesUnavailable(self.channel + ' 报文缺失/超时: ' + ','.join(missing))
        return result

    def invalidate_leader(self, keep_mode=False):
        with self.lock:
            ids = (0x155, 0x156, 0x157, 0x159)
            if not keep_mode:
                ids = (0x151,) + ids
            for cid in ids:
                self.frames.pop(cid, None)

    def has_recent_leader(self):
        now = time.monotonic()
        with self.lock:
            return any(cid in self.frames and now-self.frames[cid][1] <= .15
                       for cid in (0x155, 0x156, 0x157, 0x159))

    def has_leader_since(self, since):
        with self.lock:
            return any(cid in self.frames and self.frames[cid][1] > since
                       for cid in (0x155, 0x156, 0x157, 0x159))

    def emergency_since(self, since):
        with self.lock:
            frame = self.frames.get(0x150)
        return bool(frame and frame[1] >= since and frame[0][0] == 1)

    def display_vector(self, prefer_leader=False):
        if self.error:
            raise RuntimeError(self.error)
        if not prefer_leader:
            q, ts = self.vector()
            return q, ts, '实际反馈'
        now = time.monotonic()
        with self.lock:
            active_leader = any(cid in self.frames and now-self.frames[cid][1] < .15
                                for cid in (0x155, 0x156, 0x157, 0x159))
            active_feedback = any(cid in self.frames and now-self.frames[cid][1] < .15
                                  for cid in (0x2A5, 0x2A6, 0x2A7, 0x2A8))
        if active_leader:
            q, ts = self.vector(leader=True)
            return q, ts, '主臂控制帧'
        if active_feedback:
            q, ts = self.vector()
            return q, ts, '普通反馈（尚无主臂指令）'
        try:
            q, ts = self.vector(leader=True, max_age=float('inf'))
            return q, ts, '主臂静止，最近读数 %.1fs 前' % (now - min(ts))
        except FramesUnavailable:
            try:
                q, ts = self.vector(max_age=float('inf'))
                return q, ts, '主臂静止，最近实际反馈 %.1fs 前' % (now-min(ts))
            except FramesUnavailable:
                raise FramesUnavailable(self.channel + ' 等待主臂数据；支撑好后轻轻拖动 can0 可刷新')

    def vector(self, leader=False, max_age=None):
        ids = [0x155, 0x156, 0x157, 0x159] if leader else [0x2A5, 0x2A6, 0x2A7, 0x2A8]
        frames = self.get(ids, max_age=max_age)
        q = np.array([v for d, _ in frames[:3] for v in struct.unpack('>ii', d)], dtype=np.float64)
        q *= math.pi / 180000.0
        grip = struct.unpack('>i', frames[3][0][:4])[0]
        mode = (frames[3][0][6] >> 2) & 1 if leader else frames[3][0][7]
        if mode != 0:
            raise RuntimeError(self.channel + ' 夹爪为角度模式，需要行程模式。')
        return np.r_[q, grip / 1e6], np.array([t for _, t in frames], dtype=np.float64)

    def status_frames(self):
        return self.get([0x2A1] + list(range(0x261, 0x267)) + [0x2A8], max_age=max(.25, self.max_age))

    def status(self, require_enabled=False, allow_estop=False):
        # Keep full raw feedback for reset, homing and legacy peers. Once
        # following uses a summary, never fall back to stale per-joint packets.
        link = get_link() if require_enabled and self.channel == 'netcan0' else None
        snapshot = getattr(link, 'driver_snapshot', None)
        if snapshot is not None and snapshot[0] == link.operation:
            _, stamp, flags = snapshot
            if time.monotonic()-stamp > max(.25, self.max_age):
                raise FramesUnavailable('netcan0 从臂驱动状态摘要超时')
            frames = self.get([0x2A1, 0x2A8], max_age=max(.25, self.max_age))
        else:
            frames = self.status_frames()
            flags = [d[5] for d, _ in frames[1:7]]
        status = frames[0][0]
        enabled = [bool(f & 0x40) for f in flags]
        faults = [f & 0xBF for f in flags]
        bad_state = status[1] != 0 and not (allow_estop and status[1] == 1)
        if bad_state or int.from_bytes(status[6:8], 'big') or any(faults) or frames[-1][0][6] & 0x3F:
            raise RuntimeError(self.channel + ' 保护/故障: arm_status=%d error=%d drivers=%s' %
                               (status[1], int.from_bytes(status[6:8], 'big'), faults))
        if require_enabled and not all(enabled):
            raise RuntimeError(self.channel + ' 关节使能丢失')
        return status, enabled

    def close(self):
        self.closed.set()
        self.thread.join(1)
        self.bus.shutdown()


def reader_needs_reopen(reader) -> bool:
    """Only detect transport loss. A silent arm or a latched fault is not a disconnect."""
    if reader.closed.is_set():
        return False
    if not reader.thread.is_alive():
        return True
    if isinstance(reader.bus, RemoteBus):
        return False
    try:
        return socket.if_nametoindex(reader.channel) != reader.ifindex
    except OSError:
        return True


def reopen_reader(cfg, reader) -> CanReader:
    """Idle worker only. The caller owns the old reader until the swap completes."""
    channel = reader.channel
    if channel == cfg['leader'] and channel != 'netcan0':
        index = socket.if_nametoindex(channel)
        check = _check_leader
    elif channel == cfg['follower'] == 'netcan0':
        index = None
        check = _check_follower
    else:
        raise RuntimeError('CAN 接口与配置不符，拒绝重连')
    if reader.closed.is_set() or (index == reader.ifindex and reader.thread.is_alive()):
        raise RuntimeError(channel + ' 接收接口无需重开')
    check(cfg)
    new = CanReader(channel)
    try:
        if new.ifindex != index or reader_needs_reopen(new):
            raise RuntimeError(channel + ' 重连时设备发生变化或接收线程退出')
        # A transport exception after a fatal frame must not clear that latch.
        # On the same interface the old worker is already stopped.
        if index == reader.ifindex and reader.fault_latched:
            with new.lock:
                new.error = new.error or reader.error
                new.fault_latched = True
                new.fault_sequence += reader.fault_sequence
                new.last_fault_at = max(new.last_fault_at, reader.last_fault_at)
        return new
    except Exception:
        new.close()
        raise


def joint_speed_limits(cfg):
    """Six declared joint limits, accepting old scalar configurations."""
    speeds = np.asarray(cfg['max_joint_speed_deg_s'], dtype=float)
    if speeds.ndim == 0:
        speeds = np.full(6, float(speeds))
    if speeds.shape != (6,) or not np.isfinite(speeds).all() or np.any(speeds <= 0):
        raise RuntimeError('关节速度限制必须是正数或六个有效正数')
    return np.radians(speeds)


def bounded_target(desired, previous, dt, cfg):
    if not np.isfinite(desired).all() or not 0 < dt <= .1:
        raise RuntimeError('目标数值或控制周期异常')
    bound = np.r_[joint_speed_limits(cfg), cfg['max_gripper_speed_m_s']]
    return previous + np.clip(desired - previous, -bound * dt, bound * dt)


def map_leader_gripper(raw_width, cfg):
    """Offset, validate the physical input, then scale and clamp the target."""
    width = raw_width - cfg['leader_gripper_closed_raw']/1e6
    maximum = cfg['gripper_max_m']
    if not math.isfinite(width) or not -.02 <= width <= maximum+.02:
        raise RuntimeError('主夹爪原始开度异常（映射后 %.1f mm），停止保护' % (width*1000))
    scale = float(cfg.get('gripper_scale', 1.0))
    if not math.isfinite(scale) or scale <= 0:
        raise RuntimeError('夹爪开度映射比例必须为有效正数')
    width *= scale
    return float(np.clip(width, 0, maximum)), bool(width < 0 or width > maximum)


def command_target(bus, target, cfg, *, follow=False, refresh_mode=False):
    """Return exactly the quantized values sent, for action labels."""
    joints = np.rint(target[:6] * 180000 / math.pi).astype(np.int32)
    grip = int(round(target[6] * 1e6))
    frames = [(0x155+n, struct.pack('>ii', int(joints[2*n]), int(joints[2*n+1])))
              for n in range(3)]
    frames.append((0x159, struct.pack('>iHBB', grip, cfg['gripper_effort'], 1, 0)))
    if isinstance(bus, RemoteBus):
        if bus.send_batch(frames, follow=follow, refresh_mode=refresh_mode) is False:
            return None
    else:
        for cid, data in frames:
            transmit(bus, cid, data)
    return np.r_[joints.astype(float) * math.pi / 180000, grip / 1e6]


class Cameras:
    def __init__(self, cfg):
        from collections import deque
        self.cfg = cfg
        self.buffers = {c['name']: deque(maxlen=120) for c in cfg['cameras']}
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.errors = {}
        self.counters = {c['name']: {'frames': 0, 'skipped': 0, 'backwards': 0} for c in cfg['cameras']}
        self.threads = []
        for c in cfg['cameras']:
            t = threading.Thread(target=self.run, args=(c,), daemon=True)
            self.threads.append(t)
            t.start()

    def run(self, camera):
        import pyrealsense2 as rs
        pipe = rs.pipeline()
        started = False
        previous_number = None
        try:
            cfg = rs.config()
            cfg.enable_device(camera['serial'])
            cfg.enable_stream(rs.stream.color, self.cfg['width'], self.cfg['height'], rs.format.rgb8, self.cfg['fps'])
            profile = pipe.start(cfg)
            started = True
            for sensor in profile.get_device().query_sensors():
                if sensor.get_info(rs.camera_info.name) != 'RGB Camera':
                    continue
                for option, value in ((rs.option.global_time_enabled, 1),
                                      (rs.option.frames_queue_size, 1),
                                      (rs.option.auto_exposure_priority, 0)):
                    if sensor.supports(option):
                        sensor.set_option(option, value)
            while not self.closed.is_set():
                f = pipe.wait_for_frames(1500).get_color_frame()
                if not f:
                    continue
                arrival, wall = time.monotonic(), time.time()
                domain, device_ms = str(f.get_frame_timestamp_domain()), f.get_timestamp()
                stamp, valid = camera_timestamp(device_ms, arrival, wall, domain)
                item = {'t': stamp, 'arrival_t': arrival, 'clock_valid': valid, 'device_ms': device_ms,
                        'domain': domain, 'number': f.get_frame_number(),
                        'rgb': np.asanyarray(f.get_data()).copy()}
                with self.lock:
                    self.buffers[camera['name']].append(item)
                    count = self.counters[camera['name']]
                    count['frames'] += 1
                    if previous_number is not None:
                        count['skipped'] += max(0, item['number'] - previous_number - 1)
                        count['backwards'] += int(item['number'] <= previous_number)
                    previous_number = item['number']
        except Exception as e:
            self.errors[camera['name']] = str(e)
        finally:
            if started:
                pipe.stop()

    def latest(self):
        if self.errors:
            raise RuntimeError('摄像头错误: ' + str(self.errors))
        with self.lock:
            frames = {k: v[-1] for k, v in self.buffers.items() if v}
        if len(frames) != 2 or any(time.monotonic() - f['arrival_t'] > .2 for f in frames.values()):
            raise RuntimeError('等待两台摄像头新帧 / 摄像头超时')
        if any(not f['clock_valid'] for f in frames.values()):
            raise RuntimeError('等待 RealSense 全局时钟稳定；时间戳异常时禁止采集')
        return frames

    def close(self):
        self.closed.set()
        for t in self.threads:
            t.join(2)

    def counter_snapshot(self):
        with self.lock:
            return {k: dict(v) for k, v in self.counters.items()}


# The new application receives both cameras from the LubanCat Ethernet endpoint.
from wired_cameras import Cameras
