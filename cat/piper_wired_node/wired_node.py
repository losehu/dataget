#!/usr/bin/env python3
"""NVIDIA CAN endpoint. Passive until a new operator-authorized control lease."""
from collections import deque
import base64
import errno
import fcntl
import json
import math
import multiprocessing as mp
import os
from pathlib import Path
import select
import signal
import socket
import struct
import time
import uuid
import wifi_trace
from compact_wire import AcquisitionStatusEncoder, EFFORT_V1, STATUS_V1, TARGET_MAGIC, TARGET_V1, decode_target
from effort_trace import EffortTrace

from wired_common import (CAN_FRAME, age_rejection, assert_wired, can_socket, config, damping_stop,
                          LEGACY_GRIPPER_LIMIT, checked_gripper_effort,
                          RAW_CLOCK, raw_time, clock_pair, finite_number,
                          decode, encode, key_bytes, send_can, udp_receive,
                          udp_send, udp_socket, valid_age, validate_frames,
                          endpoint_socket, receive_endpoint, mild_future_error,
                          CLOCK_RECOVERY_COOLDOWN)
from transport_profiles import endpoint_profiles
from link_timing import WIRED_TIMING, timing as link_timing

FOLLOW_MODE_FRAME = (0x151, bytes([1, 1, 100, 0xAD, 0, 0, 0, 0]))
MIT_MODE_FRAME = (0x151, bytes([1, 6, 0, 0xAD, 0, 0, 0, 0]))  # V3 MOVE M
MIT_IDS = list(range(0x15A, 0x160))
GUARD_POLL_S = .005
TARGET_HISTORY = 32  # 267 ms at 120 Hz, including the newest applied packet.
# target_history_v1: each TARGET also carries the previous few targets. Only the
# recording uses them, to fill a gap left by a lost or superseded packet.
CARRIED_TARGETS = 3
RECOVERED = 'history'  # third element of an ACK tail entry: recorded, never on CAN


def route_timing(route):
    """Only the locally paired ingress, never command data, selects timing."""
    return link_timing((route or {}).get('connection_profile'))


DRIVERS = tuple(range(0x261, 0x267))
SAFETY_IDS = (0x2A1, 0x2A8) + DRIVERS


# Only coalesce continuous measurements. Preserve firmware replies, mode
# transitions and other events in full and in order. The recorder has its
# own unfiltered CAN tap, upstream of this network encoding.
SENSORS = frozenset((*range(0x251, 0x257), *range(0x2A5, 0x2A9)))
SAMPLE = struct.Struct('!Hd8s')


def feedback_batches(pending, compact):
    if compact:
        latest, events = {}, []
        for item in pending:
            cid, data, stamp = item
            if cid in SENSORS and len(data) == 16:
                latest[cid] = SAMPLE.pack(cid, stamp, bytes.fromhex(data))
            elif cid not in DRIVERS:
                events.append(item)
        packed = base64.b64encode(b''.join(latest.values())).decode('ascii')
        if packed:
            yield dict(snapshot=packed, frames=events[:8])
            events = events[8:]
        pending = events
    for start in range(0, len(pending), 12):
        yield dict(frames=pending[start:start+12])


class FollowerGuard:
    """Check on CAN arrival, before each follow write and without any UDP traffic."""
    def __init__(self):
        self.samples = {}
        self.active = False
        self.limit = .25

    def observe(self, cid, data, stamp):
        if cid not in SAFETY_IDS:
            return None
        if len(data) != 8:
            return '从臂 CAN 长度异常 ' + hex(cid)
        old = self.samples.get(cid)
        if old and stamp < old[1]:
            return '从臂 CAN 时间戳倒退 ' + hex(cid)
        self.samples[cid] = (data, stamp)
        if cid == 0x2A1:
            if data[1] or any(data[6:8]):
                return '从臂保护 arm_status=%d error=%d' % (data[1], int.from_bytes(data[6:8], 'big'))
            if data[0] != 1 or data[2] not in (1, 6):
                return '从臂控制模式异常'
        elif cid == 0x2A8:
            if data[6] & 0x3f or data[7]:
                return '从臂夹爪故障或模式异常'
        elif data[5] != 0x40:
            return '从臂 J%d 驱动故障或失能 flags=0x%02x' % (cid-0x260, data[5])
        return None

    def check(self, now):
        for cid in SAFETY_IDS:
            sample = self.samples.get(cid)
            if not sample or not 0 <= now-sample[1] <= self.limit:
                return '从臂本地 CAN 反馈超时 ' + hex(cid)
        return None

    def begin(self, now, timing):
        self.limit = max(.25, timing['follower_feedback_stale'])
        reason = self.check(now)
        if reason:
            return reason
        if self.active:
            return None
        for cid in SAFETY_IDS:
            reason = self.observe(cid, *self.samples[cid])
            if reason:
                return reason
        self.active = True
        return None

    def summary(self):
        # Oldest CAN timestamp, never the time of the retransmission.
        return dict(flags=[self.samples[c][0][5] for c in DRIVERS],
                    oldest=min(self.samples[c][1] for c in DRIVERS))


class GuardState:
    def __init__(self, ctx):
        self.lock = ctx.RLock()
        self.armed = ctx.Value('b', False, lock=False)
        self.latched = ctx.Value('b', False, lock=False)
        self.stop_reason = ctx.Array('c', 256, lock=False)
        self.peer_until = ctx.Value('d', 0, lock=False)
        self.control_until = ctx.Value('d', 0, lock=False)
        self.ui_until = ctx.Value('d', 0, lock=False)
        # Only successful TARGET writes move this deadline. A live heartbeat
        # or camera stream must not keep the last joint target alive.
        self.target_until = ctx.Value('d', math.inf, lock=False)
        self.progress = ctx.Value('d', time.monotonic(), lock=False)
        self.closed = ctx.Event()


class FollowClockRecovery:
    def __init__(self, timing=WIRED_TIMING):
        self.window = timing['recovery_window']
        self.min_window = timing['recovery_min_window']
        self.token = None
        self.deadline = 0.0
        self.last_started = float('-inf')

    def begin(self, at, lease_until):
        deadline = min(at + self.window, lease_until)
        if (self.token is not None or at - self.last_started < CLOCK_RECOVERY_COOLDOWN
                or deadline - at < self.min_window):
            return None
        self.token = uuid.uuid4().hex
        self.deadline = deadline
        self.last_started = at
        return self.token

    def permits(self, token, at):
        return self.token is not None and token == self.token and at < self.deadline

    def finish(self):
        self.token = None


class RejectedCommandTime(ValueError):
    def __init__(self, checked_at, reason, lock_started, age_at=None):
        super().__init__(reason)
        self.checked_at = checked_at
        self.lock_started = lock_started
        self.age_at = age_at


class LatestTarget:
    """Single slot for the active CLAIM. Never replay a skipped target."""
    def __init__(self):
        self.pending = None
        self.highest = 0
        self.first_id = None
        self.applied = deque(maxlen=TARGET_HISTORY)
        self.ack_through = 0
        self.resumed_token = None

    def offer(self, message, received_at, state, recovery, timing, gripper_limit):
        # The dispatcher already checked the authenticated peer, ingress,
        # operation, and global sequence. Skipped sequence numbers are normal.
        number = message['target_seq']
        if type(number) is not int or not 1 <= number < 2**31:
            raise ValueError('无效的跟随目标序号')
        if number <= self.highest:
            return
        if (message.get('follow') is not True or not message.get('request')
                or message.get('clock_domain') != RAW_CLOCK or not timing['miss_budget']):
            raise ValueError('无效的异步跟随目标')
        # Reject invalid batches even when a newer packet would overwrite
        # them. The final chosen packet still goes through apply_command.
        frames = validate_frames(message['frames'], gripper_limit=gripper_limit)
        ids = [cid for cid, _ in frames]
        if ids not in ([0x155, 0x156, 0x157, 0x159], MIT_IDS + [0x159]):
            raise ValueError('跟随目标必须包含六个关节和夹爪')
        if self.first_id is not None and self.first_id != ids[0]:
            raise ValueError('本轮跟随中不能切换从臂运动模式')
        if not self.highest:
            with state.lock:
                if not state.armed.value or state.latched.value:
                    raise ValueError('从臂未进入跟随准备状态')
                state.target_until.value = received_at + timing['miss_budget']
            self.first_id = ids[0]
        self.highest = number
        token = message.get('resume_token')
        if recovery.token is not None:
            # Before learning of the resync the host may have sent more
            # targets. They cannot substitute for a fresh post-resync one.
            if token != recovery.token:
                return
        elif token is not None and token != self.resumed_token:
            return
        if ids[0] == MIT_IDS[0] and not self.applied and message.get('refresh_follow_mode') != 'mit':
            raise ValueError('首次 MIT 跟随目标缺少模式切换')
        self.pending = message, received_at

    def recover_skipped(self, message, sent, gripper_limit, clock=None):
        """Targets carried by this CAN write that the Cat never wrote.

        Recording only. They are never sent to CAN, never renew the watchdog
        and never become the follower state. Each needs a host send time
        strictly between the previous recorded command and this write, so the
        command timeline stays strictly increasing. Anything doubtful is
        dropped: the gap then stays exactly as it would without history.
        """
        carried = message.get('history')
        if not self.applied or not isinstance(carried, list) or not carried:
            return []
        if len(carried) > CARRIED_TARGETS or not finite_number(message.get('raw_offset')):
            return []
        last_seq, last_stamp = self.applied[-1][:2]
        ids = [cid for cid, _ in message['frames']]
        mono, raw = clock or clock_pair()
        shift = message['raw_offset'] - raw + mono  # host raw -> Cat monotonic
        recovered = []
        for entry in carried:
            if not isinstance(entry, list) or len(entry) != 3:
                return []
            number, raw_sent, frames = entry
            if type(number) is not int or not finite_number(raw_sent):
                return []
            if number <= last_seq:
                continue  # already written or already recovered
            if number >= message['target_seq']:
                return []
            try:
                checked = validate_frames(frames, gripper_limit=gripper_limit)
            except (ValueError, KeyError, TypeError):
                return []
            if [cid for cid, _ in checked] != ids:
                return []
            stamp = raw_sent + shift
            if not last_stamp < stamp < sent:
                continue  # would reorder the recorded commands
            recovered.append((number, stamp, frames))
            last_seq, last_stamp = number, stamp
        return recovered

    def confirm(self, message, reply, resumed, recovered=()):
        if resumed:
            self.resumed_token = message['resume_token']
        for number, stamp, _ in recovered:
            self.applied.append((number, stamp, RECOVERED))
        self.applied.append((message['target_seq'], reply['sent']))
        # The authenticated dispatcher binds TARGET to this CLAIM. Trim only
        # the wire copy, and only at an actual earlier CAN write. A skipped
        # target, stale watermark or legacy peer gets the full rolling log.
        tail = list(self.applied)
        through = message.get('ack_through')
        if type(through) is int and self.ack_through <= through < message['target_seq']:
            for i in range(len(tail) - 2, -1, -1):
                if tail[i][0] == through:
                    self.ack_through = through
                    tail = tail[i+1:]
                    break
        reply['applied'] = tail


def age_inputs(message, mono):
    """Called only after checking the per-owner HELLO negotiation."""
    domain = message.get('clock_domain')
    if domain is None:  # Existing standard desktop client.
        return mono, message.get('sent'), message.get('offset'), message.get('uncertainty')
    if domain != RAW_CLOCK:
        raise ValueError('不支持的控制时钟')
    return raw_time(), message.get('raw_sent'), message.get('raw_offset'), message.get('uncertainty')


def pong_fields(message):
    received = time.monotonic()
    if message.get('clock_domain') is None:
        return dict(t0=message['sent'], t1=received, t2=time.monotonic())
    received_raw = raw_time()
    sent, sent_raw = clock_pair()
    return dict(clock_domain=RAW_CLOCK, t0=message['sent'], t1=received, t2=sent,
                raw_t0=message['raw_sent'], raw_t1=received_raw, raw_t2=sent_raw)


def apply_command(bus, state, recovery, operation, message, timing=WIRED_TIMING, *,
                  gripper_limit=LEGACY_GRIPPER_LIMIT, safety=None, remote_effort=True):
    """Apply one authenticated, sequenced command under the watchdog lock."""
    frames = validate_frames(message['frames'], gripper_limit=gripper_limit)
    readonly = all(cid == 0x4AF for cid, _ in frames)
    ids = [cid for cid, _ in frames]
    if not remote_effort and (any(cid in MIT_IDS for cid in ids) or MIT_MODE_FRAME in frames):
        raise ValueError('MIT 跟随需要高频电流订阅')
    mit_target = message.get('follow') is True and ids[:6] == MIT_IDS
    follow_target = (message.get('follow') is True and ids[:3] == [0x155, 0x156, 0x157]) or mit_target
    follow_mode = message.get('follow') is True and frames in ([FOLLOW_MODE_FRAME], [MIT_MODE_FRAME])
    refresh_mode = message.get('refresh_follow_mode', False)
    if refresh_mode is True:
        if mit_target or not follow_target or len(frames) != 4:
            raise ValueError('Mode refresh requires a complete follow target')
    elif refresh_mode == 'mit':
        if not mit_target or len(frames) != 7:
            raise ValueError('MIT mode refresh requires a complete MIT target')
    elif refresh_mode is not False:
        raise ValueError('Invalid mode refresh')
    lock_started = time.monotonic()
    with state.lock:
        at = time.monotonic()
        lease_until = min(state.peer_until.value, state.control_until.value, state.ui_until.value)
        streaming = message.get('type') == 'TARGET'
        if streaming:
            if (not state.armed.value or not timing['miss_budget'] or not follow_target
                    or ids[-1] != 0x159 or message.get('clock_domain') != RAW_CLOCK):
                raise ValueError('从臂未准备好接收异步目标')
            reason = guard_reason(state, at)
            if reason:
                raise ValueError(reason)
            lease_until = min(lease_until, state.target_until.value)
        if not readonly and (operation is None or message.get('operation') != operation
                             or state.latched.value or at > lease_until):
            raise ValueError('Control lease is absent, expired or latched')
        # Sample the wire clock after the lock wait. Leases, cooldown and
        # watchdog progress remain in the endpoint's local monotonic time.
        age = age_inputs(message, at)
        reason = age_rejection(*age, timing['command_age'], timing['clock_uncertainty'])
        if reason is not None:
            token = None
            if ((follow_target or follow_mode) and message.get('request') and state.armed.value
                    and mild_future_error(*age, timing['clock_uncertainty'])):
                token = recovery.begin(at, lease_until)
            if token is None:
                # Only an otherwise valid late WiFi follow batch can be
                # skipped. Never send it to CAN, renew a lease, or let it
                # complete a clock recovery. Other errors still latch.
                if (timing['miss_budget'] > 0 and (follow_target or follow_mode)
                        and message.get('request') and state.armed.value and recovery.token is None
                        and valid_age(*age, float('inf'), timing['clock_uncertainty'])):
                    return ({'ok': False, 'error': reason, 'retry': 'stale_skip'},
                            (at, reason, None, None, age[0]), False)
                raise RejectedCommandTime(at, reason, lock_started, age[0])
            # The independent watchdog sees the shortened lease even if this
            # process stops. Heartbeats cannot extend it during the pause.
            state.peer_until.value = recovery.deadline
            return {'ok': False, 'error': reason, 'retry': 'clock_resync', 'resume_token': token}, (at, reason, None, None, age[0]), False
        resumed = False
        if not readonly:
            if recovery.token is not None:
                if refresh_mode or not follow_target or not recovery.permits(message.get('resume_token'), at):
                    raise ValueError('校时恢复缺少有效的新指令')
                resumed = True
            state.armed.value = True
        if refresh_mode:
            frames.insert(0, MIT_MODE_FRAME if refresh_mode == 'mit' else FOLLOW_MODE_FRAME)
        if safety is not None and not readonly and (safety.active or message.get('follow') is True):
            reason = safety.begin(time.monotonic(), timing)
            if reason:
                raise ValueError(reason)
        send_can(bus, frames)
        sent_at = time.monotonic()
        if streaming:
            state.target_until.value = sent_at + timing['miss_budget']
        if resumed:
            recovery.finish()
        return {'ok': True, 'sent': sent_at}, None, resumed


def renew_lease(state, recovery, at, message, timing=WIRED_TIMING):
    if recovery.token is not None:
        return
    ages = (float(message['control_age']), float(message['ui_age']))
    if not all(math.isfinite(age) and age >= 0 for age in ages):
        raise ValueError('Invalid control/UI heartbeat age')
    state.peer_until.value = at+timing['peer_lease']
    state.control_until.value = at+max(0, timing['control_lease']-ages[0])
    state.ui_until.value = at+max(0, timing['ui_lease']-ages[1])


def renew_wifi_heartbeat(state, recovery, message, timing):
    # Check the old deadlines and publish the new ones under the same lock
    # as the independent guard. A late HB must never revive an expired lease.
    with state.lock:
        at = time.monotonic()
        if state.latched.value or guard_reason(state, at):
            return
        age = age_inputs(message, at)
        if not valid_age(*age, timing['command_age'], timing['clock_uncertainty']):
            return
        now_raw, sent_raw, offset, uncertainty = age
        transit = max(0., now_raw - (sent_raw + offset) + uncertainty)
        renew_lease(state, recovery, at - transit, message, timing)


def guard_reason(state, now, parent_alive=True):
    if not state.armed.value:
        return None
    if not parent_alive:
        return 'endpoint process died'
    if state.latched.value:
        return 'latched stop'
    if now >= state.target_until.value:
        return '从臂未及时收到有效跟随目标，停止保护'
    if now > state.peer_until.value:
        return 'Transport peer heartbeat expired'
    if now > state.control_until.value:
        return 'ARM control loop stalled'
    if now > state.ui_until.value:
        return 'ARM user interface stalled'
    if now-state.progress.value > .15:
        return 'NVIDIA endpoint stalled'
    return None


def record_latch(state, reason):
    # Called under state.lock. The guard and endpoint share only the first
    # reason for this operation, cleared on the next successful CLAIM.
    if not state.latched.value:
        state.stop_reason.value = str(reason).encode('utf-8', 'replace')[:255]
    state.latched.value = True


class CanDetached(RuntimeError):
    """Stop both SocketCAN owners. Only the service preflight can rebind."""


def check_can_index(channel, expected):
    try:
        current = socket.if_nametoindex(channel)
    except OSError as error:
        # CPython reports an unknown interface as OSError without an errno.
        if error.errno not in (None, errno.ENODEV, errno.ENXIO):
            raise
        raise CanDetached(f'{channel} 已断开，原 ifindex={expected}') from error
    if current != expected:
        raise CanDetached(f'{channel} 已重新枚举，ifindex={expected} -> {current}')


def watch_can_link(channel, expected):
    """Subscribe before validating the socket's generation to close the bind race."""
    events = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE)
    try:
        events.bind((0, 1))  # RTMGRP_LINK
        events.setblocking(False)
        check_can_index(channel, expected)
        return events
    except BaseException:
        events.close()
        raise


def check_can_event(events, channel, expected):
    # Treat notifications only as hints. Losing carrier, a WiFi change or
    # dropped notifications cannot prove that our CAN device was replaced.
    try:
        events.recv(1)
    except BlockingIOError:
        return
    except OSError as error:
        if error.errno != errno.ENOBUFS:
            raise
    check_can_index(channel, expected)


def guard_process(parent, channel, state, can_index=None, notifier=None):
    bus = can_socket(channel)
    last_stop = 0.0
    last_failure = float('-inf')
    orphan_started = None
    try:
        if can_index is not None:
            check_can_index(channel, can_index)
        while not state.closed.wait(GUARD_POLL_S):
            now = time.monotonic()
            alive = os.getppid() == parent
            # A descheduled healthy poll must not hold up a real-time CMD.
            # Look one poll ahead only as a hint. A near deadline, possible
            # fault or slow sample always takes the original locked path.
            if (alive and guard_reason(state, now + GUARD_POLL_S) is None
                    and time.monotonic() - now < GUARD_POLL_S):
                continue
            # Recheck against the actual time under the CLAIM/CAN TX lock.
            # Never latch, transmit or exit on the speculative observation.
            failure = report = None
            with state.lock:
                alive = os.getppid() == parent
                now = time.monotonic()
                reason = guard_reason(state, now, alive)
                if reason and now-last_stop >= .05:
                    record_latch(state, reason)
                    try:
                        damping_stop(bus)
                    except OSError as error:
                        if now - last_failure >= 1:
                            failure = error
                            last_failure = now
                    if reason != 'latched stop':
                        report = dict(event='DAMPING_LATCHED', reason=reason,
                                      ui_in_ms=round((state.ui_until.value-now)*1000, 1),
                                      control_in_ms=round((state.control_until.value-now)*1000, 1),
                                      peer_in_ms=round((state.peer_until.value-now)*1000, 1))
                    last_stop = now
            if failure is not None:
                print('DAMPING_SEND_FAILED: ' + str(failure), flush=True)
            if report:
                wifi_trace.notify(notifier, 'board_guard', now, reason=report['reason'],
                                  peer_in_ms=report['peer_in_ms'], control_in_ms=report['control_in_ms'],
                                  ui_in_ms=report['ui_in_ms'])
                print(json.dumps(report), flush=True)
            if not alive:
                orphan_started = now if orphan_started is None else orphan_started
                if not state.armed.value or now-orphan_started > 1:
                    return
    finally:
        bus.close()


def interface_metadata(cfg):
    data = json.loads(__import__('subprocess').check_output(
        ['ip', '-j', '-details', 'link', 'show', cfg['can_channel']]))[0]
    info = data['linkinfo']['info_data']
    props = __import__('subprocess').check_output(
        ['udevadm', 'info', '-q', 'property', '-p', '/sys/class/net/'+cfg['can_channel']], text=True)
    serial = next((x.split('=', 1)[1] for x in props.splitlines()
                   if x.startswith('ID_SERIAL_SHORT=')), None)
    if serial != cfg['can_serial'] or 'UP' not in data['flags'] or info.get('bittiming', {}).get('bitrate') != 1000000:
        raise RuntimeError('Follower USB-CAN identity or bitrate does not match configuration')
    return {'channel': cfg['can_channel'], 'serial': serial, 'bitrate': 1000000, 'ifindex': data['ifindex'],
            'interface': cfg['interface'], 'ip': cfg['local_ip']}


def timing_log_fields(message, checked_at, received_at=None, lock_started=None, age_at=None):
    """Invalid wire fields are reported as null rather than non-JSON numbers."""
    def number(key):
        value = message.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        try:
            value = float(value)
        except OverflowError:
            return None
        return value if math.isfinite(value) else None

    def millis(value):
        if value is None:
            return None
        value *= 1000
        return round(value, 3) if math.isfinite(value) else None

    raw = message.get('clock_domain') == RAW_CLOCK
    sent, offset = (number('raw_sent'), number('raw_offset')) if raw else (number('sent'), number('offset'))
    when = age_at if raw else checked_at
    age = when - (sent + offset) if None not in (when, sent, offset) else None
    fields = {'age_ms': millis(age), 'uncertainty_ms': millis(number('uncertainty'))}
    if raw:
        fields['clock_domain'] = RAW_CLOCK
    if received_at is not None and lock_started is not None:
        fields.update(receive_to_lock_ms=millis(lock_started - received_at),
                      lock_wait_ms=millis(checked_at - lock_started))
    return fields


def configured_gripper_limit(path=Path(__file__).resolve().with_name('config.json')):
    # Only local configuration can raise the limit. Never trust the command sender.
    try:
        settings = json.loads(path.read_text())
    except FileNotFoundError:
        return LEGACY_GRIPPER_LIMIT
    return checked_gripper_effort(settings.get('gripper_effort', LEGACY_GRIPPER_LIMIT))


def main():
    from can_record_feed import RecorderFeed

    cfg = config()
    gripper_limit = configured_gripper_limit()
    profiles = endpoint_profiles(cfg)
    if len(profiles) == 1:
        assert_wired(profiles[0])
    metadata = interface_metadata(cfg)
    can_index = metadata.pop('ifindex', None)
    metadata['gripper_limit'] = gripper_limit
    lockfile = open(cfg['lock_file'], 'a')
    fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
    bus = can_socket(cfg['can_channel'])
    can_events = watch_can_link(cfg['can_channel'], can_index) if can_index is not None else None
    sock = endpoint_socket(cfg['control_port'])
    local_path=cfg.get('local_events_socket',str(Path(__file__).resolve().parent/'local-events.sock'))
    Path(local_path).unlink(missing_ok=True)
    local_sock=socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM)
    local_sock.bind(local_path);os.chmod(local_path,0o600);local_sock.setblocking(False)
    feed = RecorderFeed(Path(local_path).with_name('recorder-feed.sock'))
    acquisition=None
    key = key_bytes(cfg)
    boot = uuid.uuid4().hex
    ctx = mp.get_context('spawn')
    state = GuardState(ctx)
    trace = wifi_trace.attach(sock, 'cat', True)
    guard = ctx.Process(target=guard_process, args=(os.getpid(), cfg['can_channel'], state, can_index),
                        kwargs={'notifier': getattr(trace, 'notifier', None)})
    guard.start()
    running = True
    subscriber = None
    subscriber_cfg = None
    link = WIRED_TIMING
    subscriber_clock = None
    client_id = None
    operation = None
    used_operations = set()
    last_traced_stop = None
    client_seq = motion_seq = heartbeat_seq = ping_seq = stop_seq = -1
    wifi_order = False
    sequence = 0
    compact = False
    compact_status = None
    binary_target = False
    effort_subscription = False
    remote_effort = True
    effort_trace = EffortTrace.open(wifi_trace.trace_dir())
    safety = FollowerGuard()
    pending = []
    high_speed_sent = {}
    last_status = last_frames = 0.0
    last_time_rejection = {}
    last_damping_failure = float('-inf')
    clock_recovery = FollowClockRecovery()
    targets = LatestTarget()

    def terminate(*unused):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)

    def emit(kind, address=None, route=None, **fields):
        nonlocal sequence
        address = address or subscriber
        if address is None:
            return
        sequence += 1
        message = {'type': kind, 'boot': boot, 'seq': sequence, **fields}
        endpoint = route or subscriber_cfg
        # The independent watchdog sends STOP from a separate socket.
        # Its one-off ACKs cannot be matched to the subscriber's RX stream.
        log_tx = (trace if address == subscriber and endpoint is subscriber_cfg
                  and endpoint else None)
        packet = b''
        ordered = wifi_order and address == subscriber and endpoint is subscriber_cfg
        if ordered:
            # Signed RAW transmit time is independent of wall-clock adjustment.
            message['tx_raw'] = raw_time()
            if kind == 'ACK':
                message.setdefault('operation', operation)
        try:
            packet = encode(message, key)
            # A per-packet TOS avoids changing the shared wired listener.
            if ordered and kind == 'ACK':
                udp_send(sock, packet, address, endpoint, 0xC0)
            else:
                udp_send(sock, packet, address, endpoint)
        except OSError as error:
            # A disconnected link must not stop the endpoint for the other
            # transport. Its control lease still expires in the watchdog.
            if log_tx:
                log_tx.write(0, message, len(packet), error.errno or errno.EIO)
        else:
            if log_tx:
                log_tx.write(0, message, len(packet))

    def trip(force=False, reason='ARM 请求停止'):
        nonlocal last_damping_failure
        safety.active = False
        failure = None
        targets.pending = None
        with state.lock:
            record_latch(state, reason)
            if state.armed.value or force:
                try:
                    damping_stop(bus)
                except OSError as error:
                    # The guard keeps retrying while armed. The endpoint must
                    # still serve status and safely acknowledge the failed TX.
                    failure = error
        if failure is not None:
            now = time.monotonic()
            if now - last_damping_failure >= 1:
                print('DAMPING_SEND_FAILED: ' + str(failure), flush=True)
                last_damping_failure = now
        return failure

    def report_time_rejection(message, route, checked_at, reason, received_at=None, lock_started=None, age_at=None):
        profile = route.get('connection_profile', 'ethernet')
        kind = message['type']
        if trace and profile == 'wifi':
            trace.write(2, 'REJECT_TIME', result=-4)
        key = (profile, kind)
        now = time.monotonic()
        if now - last_time_rejection.get(key, float('-inf')) < 1:
            return
        last_time_rejection[key] = now
        print(json.dumps({'event': 'control_time_rejected', 'kind': kind, 'profile': profile,
                          'sequence': message['seq'], 'reason': reason,
                          'armed': bool(state.armed.value), 'latched': bool(state.latched.value),
                          **timing_log_fields(message, checked_at, received_at, lock_started, age_at)}, allow_nan=False), flush=True)

    def reject(message, address, route, error):
        if not message:
            return
        if message.get('type') in ('CMD', 'TARGET') and state.armed.value:
            trip(reason=str(error) or type(error).__name__)
        if message.get('request'):
            fields = {}
            if message.get('type') == 'TARGET':
                fields.update(operation=operation, target_seq=message.get('target_seq'))
            elif wifi_order and address == subscriber and route is subscriber_cfg:
                fields['operation'] = message.get('operation')
            emit('ACK', address, route=route, request=message['request'], ok=False,
                 error=str(error), stop_reason=state.stop_reason.value.decode('utf-8', 'replace'), **fields)

    def dispatch_command(message, received_at):
        streaming = message['type'] == 'TARGET'
        try:
            if not streaming and targets.highest and any(cid != 0x4AF for cid, _ in message['frames']):
                raise ValueError('跟随中禁止混用同步运动指令')
            reply, rejection, resumed = apply_command(
                bus, state, clock_recovery, operation, message, link, gripper_limit=gripper_limit,
                safety=safety if compact else None, remote_effort=remote_effort)
        except (ValueError, KeyError, TypeError, OSError) as error:
            reject(message, subscriber, subscriber_cfg, error)
            if isinstance(error, RejectedCommandTime):
                report_time_rejection(message, subscriber_cfg, error.checked_at, str(error),
                                      received_at, error.lock_started, error.age_at)
            return
        recovered = []
        if streaming:
            reply.update(operation=operation, target_seq=message['target_seq'])
            if reply['ok']:
                if not resumed and 'history' in message:
                    try:
                        recovered = targets.recover_skipped(message, reply['sent'], gripper_limit)
                    except Exception:  # noqa: BLE001 - recording aid; never stop the follower
                        recovered = []
                targets.confirm(message, reply, resumed, recovered)
        emit('ACK', request=message.get('request'), **reply)
        if feed.batch is not None and reply['ok'] and message.get('follow') is True:
            # History stays on the explicitly marked host intent stream only.
            # The recorder tap is exclusively for successful CAN submissions.
            feed.batch.append((reply['sent'], None, message['frames']))
        if rejection:
            report_time_rejection(message, subscriber_cfg, *rejection)
        if resumed:
            print(json.dumps({'event': 'follow_clock_resumed', 'sequence': message['seq'],
                              'pause_ms': round((reply['sent']-clock_recovery.last_started)*1000, 2)}), flush=True)

    print(json.dumps({'ready': metadata, 'boot': boot, 'motion': 'passive'}), flush=True)
    readers = [sock, bus, local_sock]
    if can_events is not None:
        readers.append(can_events)
    detached = None
    try:
        while running:
            now = time.monotonic()
            state.progress.value = now
            ready, _, _ = select.select(readers, [], [], 0 if targets.pending else .002)
            if can_events in ready:
                check_can_event(can_events, cfg['can_channel'], can_index)
            if local_sock in ready:
                for _ in range(8):
                    try:local=json.loads(local_sock.recv(16384))
                    except BlockingIOError:break
                    except (ValueError,UnicodeError):continue
                    if not isinstance(local,dict):continue
                    if local.get('type')=='RECORDER_STOP':
                        trip(reason=local.get('reason') or 'RECORDER_STOP')
                    elif (local.get('type')=='ACQUISITION' and isinstance(local.get('t'),(int,float))
                          and 0<=time.monotonic()-local['t']<=.5):
                        acquisition=local
            if safety.active:
                if state.latched.value:
                    safety.active = False
                else:
                    reason = safety.check(time.monotonic())
                    if reason:
                        trip(reason=reason)
            if bus in ready:
                for _ in range(128):
                    try:
                        raw, ancillary, flags, _ = bus.recvmsg(16, 128)
                    except BlockingIOError:
                        break
                    except OSError as error:
                        if error.errno in (errno.ENODEV, errno.ENXIO):
                            raise CanDetached(f"{cfg['can_channel']} 已断开: {error}") from error
                        raise
                    cid, length, data = CAN_FRAME.unpack(raw)
                    if cid & 0x20000000:
                        if state.armed.value and not state.latched.value:
                            trip(force=True, reason='CAN 总线错误帧')
                        continue
                    if cid & 0xC0000000 or length > 8:
                        continue
                    stamp = time.monotonic()
                    for level, kind, value in ancillary:
                        if level == 1 and kind == 35:
                            sec, ns = struct.unpack('=qq', value[:16])
                            stamp -= max(0, time.time()-(sec+ns/1e9))
                    if cid in SAFETY_IDS:
                        reason = safety.observe(cid, data[:length], stamp)
                        if safety.active and reason:
                            trip(reason=reason)
                        if safety.active and cid in DRIVERS:
                            continue
                    if (cid in (0x2A1, 0x2A5, 0x2A6, 0x2A7, 0x2A8, 0x4AF)
                            or 0x261 <= cid <= 0x266 or 0x150 <= cid <= 0x15F):
                        pending.append([cid, data[:length].hex(), stamp])
                        if feed.batch is not None and length == 8 and 0x2A5 <= cid <= 0x2A8:
                            feed.batch.append((stamp, cid, data))
                    elif 0x251 <= cid <= 0x256:
                        if effort_trace is not None and length == 8:
                            effort_trace.append(stamp, cid, data)
                        if remote_effort and stamp - high_speed_sent.get(cid, 0.0) >= .009:
                            high_speed_sent[cid] = stamp   # joint current feedback, ~100 Hz each
                            pending.append([cid, data[:length].hex(), stamp])
            if sock in ready or targets.pending:
                for _ in range(64):
                    try:
                        packet, address, arrived_cfg = receive_endpoint(trace or sock, profiles)
                        received_at = time.monotonic()
                    except BlockingIOError:
                        # Only flush on EAGAIN. The 64-packet fairness limit
                        # yields to CAN and STOP events, never plays back the
                        # tail of each chunk of a larger kernel backlog.
                        if running and targets.pending is not None:
                            chosen, stamp = targets.pending
                            targets.pending = None
                            dispatch_command(chosen, stamp)
                        break
                    except ValueError:
                        if trace and subscriber_cfg and subscriber_cfg.get('connection_profile') == 'wifi':
                            trace.write(1, result=-5)
                        continue
                    log_rx = trace
                    message = None
                    time_failure = None
                    try:
                        if packet.startswith(TARGET_MAGIC):
                            if (not binary_target or arrived_cfg is not subscriber_cfg or address != subscriber):
                                raise ValueError('Binary TARGET from unnegotiated peer')
                            message = decode_target(packet, key, client=client_id, boot=boot)
                        else:
                            message = decode(packet, key)
                        kind = message['type']
                        if kind == 'STOP':
                            failure = trip(force=True)
                            if failure is None:
                                emit('ACK', address, route=arrived_cfg, request=message.get('request'), ok=True,
                                     sent=time.monotonic(), latched=bool(state.latched.value))
                            elif message.get('request'):
                                emit('ACK', address, route=arrived_cfg, request=message['request'], ok=False,
                                     error=str(failure))
                            continue
                        if kind == 'HELLO':
                            same_owner = (message['client'] == client_id and arrived_cfg is subscriber_cfg and address == subscriber)
                            domain = message.get('clock_domain')
                            if domain not in (None, RAW_CLOCK) or (same_owner and domain != subscriber_clock):
                                continue
                            if state.armed.value and not state.latched.value and not same_owner:
                                continue
                            if not same_owner:
                                # A different paired transport may still be
                                # unplugged at boot. Check only the selected
                                # interface, only on authenticated handover.
                                if len(profiles) > 1:
                                    try:
                                        assert_wired(arrived_cfg)
                                    except (OSError, RuntimeError, ValueError):
                                        continue
                                compact = message.get('driver_guard_v1') is True
                                compact_status = AcquisitionStatusEncoder() if message.get(STATUS_V1) is True else None
                                if compact_status is not None:
                                    compact_status.revision = sequence
                                binary_target = (message.get(TARGET_V1) is True and domain == RAW_CLOCK
                                                 and arrived_cfg.get('connection_profile') == 'wifi')
                                effort_subscription = message.get(EFFORT_V1) is True and effort_trace is not None
                                remote_effort = True
                                high_speed_sent.clear()
                                safety.active = False
                                link = route_timing(arrived_cfg)
                                client_seq = motion_seq = heartbeat_seq = ping_seq = stop_seq = -1
                                wifi_order = (arrived_cfg.get('connection_profile') == 'wifi'
                                              and domain == RAW_CLOCK
                                              and message.get('wifi_order_v1') is True)
                                operation = None
                                targets = LatestTarget()
                            client_id, subscriber = message['client'], address
                            subscriber_cfg = arrived_cfg
                            subscriber_clock = domain
                            if log_rx:
                                log_rx.pair(client_id, boot)
                                log_rx.write(1, message)
                            features = {'driver_guard_v1': True} if compact else {}
                            if compact_status is not None:
                                features[STATUS_V1] = True
                                compact_status.next_full = 0.
                            if binary_target:
                                features[TARGET_V1] = True
                            if effort_subscription:
                                features[EFFORT_V1] = True
                            if arrived_cfg.get('connection_profile') == 'wifi' and domain == RAW_CLOCK:
                                if wifi_order:
                                    features['wifi_order_v1'] = True
                                features['async_follow_v1'] = True
                                features['target_ack_tail_v1'] = True
                                features['target_history_v1'] = True
                            emit('HELLO', metadata=dict(metadata, interface=arrived_cfg['interface'],
                                 ip=arrived_cfg['local_ip'], connection_profile=arrived_cfg.get('connection_profile','ethernet'),
                                 clock_domain=subscriber_clock, follow_mode_with_target=True, mit_follow=True,
                                 high_speed_feedback=True, **features))
                            continue
                        if (arrived_cfg is not subscriber_cfg or address != subscriber or message['client'] != client_id
                                or message['boot'] != boot):
                            if log_rx:
                                log_rx.write(1, message, result=-3)
                            continue
                        # WiFi uses one wire counter, but each stream compares
                        # against its own progress. CLAIM/CMD/TARGET must never
                        # overtake each other. STOP above remains unconditional.
                        seq = message.get('seq')
                        motion = kind in ('CMD', 'TARGET', 'CLAIM')
                        stopping = kind == 'HB' and message.get('stop') is True
                        floor = client_seq
                        if wifi_order:
                            if motion:
                                floor = motion_seq
                            elif kind == 'HB':
                                floor = stop_seq if stopping else heartbeat_seq
                            elif kind == 'PING':
                                floor = ping_seq
                        if type(seq) is not int or seq < 1 or seq <= floor:
                            if log_rx:
                                log_rx.write(1, message, result=-2)
                            continue
                        if ((kind == 'TARGET' and (operation is None or operation != message.get('operation')
                                                  or subscriber_clock != RAW_CLOCK
                                                  or arrived_cfg.get('connection_profile') != 'wifi'))
                                or (wifi_order and kind == 'HB' and operation != message.get('operation'))):
                            if log_rx:
                                log_rx.write(1, message, result=-3)
                            continue
                        reordered = seq <= client_seq
                        client_seq = max(client_seq, seq)
                        if motion:
                            motion_seq = seq
                        elif stopping:
                            # A later target cannot suppress a still-valid stop.
                            # Do not move the motion fence backwards either.
                            stop_seq = seq
                            motion_seq = max(motion_seq, seq)
                        elif kind == 'HB':
                            heartbeat_seq = seq
                        elif kind == 'PING':
                            ping_seq = seq
                        if log_rx:
                            log_rx.write(1, message, result=1 if reordered else 0)
                        if message.get('clock_domain') != subscriber_clock:
                            raise ValueError('控制时钟与握手不一致')
                        if kind == 'PING':
                            emit('PONG', **pong_fields(message))
                        elif kind == 'CLAIM':
                            if message['operation'] in used_operations:
                                raise ValueError('Operation nonce already used; press Start again')
                            at = time.monotonic()
                            age = age_inputs(message, at)
                            reason = age_rejection(*age, link['command_age'], link['clock_uncertainty'])
                            if reason is not None:
                                time_failure = (at, reason, None, None, age[0])
                                raise ValueError(reason)
                            effort_mode = message.get('effort_feedback', 'full') if effort_subscription else 'full'
                            if effort_mode not in ('local', 'full'):
                                raise ValueError('Invalid effort feedback subscription')
                            with state.lock:
                                if state.armed.value and not state.latched.value:
                                    raise ValueError('Follower is already owned by a running operation')
                                remote_effort = effort_mode == 'full'
                                high_speed_sent.clear()
                                if not remote_effort:
                                    pending[:] = [frame for frame in pending if not 0x251 <= frame[0] <= 0x256]
                                operation = message['operation']
                                used_operations.add(operation)
                                heartbeat_seq = max(heartbeat_seq, seq)
                                stop_seq = max(stop_seq, seq)
                                safety.active = False
                                state.armed.value = False
                                state.stop_reason.value = b''
                                state.latched.value = False
                                state.peer_until.value = time.monotonic()+link['peer_lease']
                                state.control_until.value = time.monotonic()+link['control_lease']
                                state.ui_until.value = time.monotonic()+link['ui_lease']
                                state.target_until.value = math.inf
                                targets = LatestTarget()
                                clock_recovery = FollowClockRecovery(link)
                            emit('ACK', request=message['request'], ok=True)
                        elif kind == 'HB':
                            if operation != message.get('operation'):
                                continue
                            if wifi_order and not message.get('stop'):
                                renew_wifi_heartbeat(state, clock_recovery, message, link)
                                continue
                            at = time.monotonic()
                            if not valid_age(*age_inputs(message, at), link['command_age'],
                                             link['clock_uncertainty']):
                                continue
                            if message.get('stop'):
                                trip()
                            else:
                                renew_lease(state, clock_recovery, at, message, link)
                        elif kind == 'CMD':
                            dispatch_command(message, received_at)
                        elif kind == 'TARGET':
                            targets.offer(message, received_at, state, clock_recovery, link, gripper_limit)
                    except (ValueError, KeyError, TypeError, OSError) as error:
                        if log_rx and message is None:
                            log_rx.write(1, result=-1)
                        reject(message, address, arrived_cfg, error)
                        if time_failure is not None:
                            report_time_rejection(message, arrived_cfg, *time_failure)
            now = time.monotonic()
            if subscriber and pending and now-last_frames >= link['frames_interval']:
                for batch in feedback_batches(pending, safety.active):
                    emit('FRAMES', **batch)
                pending.clear()
                last_frames = now
            elif not subscriber:
                pending.clear()
            if subscriber and now-last_status >= .02:
                fresh=acquisition if acquisition and now-acquisition['t']<=.2 else None
                if fresh and fresh['profile']!=subscriber_cfg.get('connection_profile','ethernet'):
                    fresh=None
                extra = {'drivers': safety.summary()} if safety.active and not state.latched.value else {}
                emit('STATUS', **extra, latched=bool(state.latched.value), armed=bool(state.armed.value),
                     stop_reason=state.stop_reason.value.decode('utf-8', 'replace'),
                     operation=operation, remote_time=now,
                     **(compact_status.encode(fresh, now) if compact_status is not None else {'acquisition': fresh}))
                last_status = now
            # Include latches raised by the independent guard. Subsequent stop
            # heartbeats for the same CLAIM must not flood the trace.
            if trace and operation and operation != last_traced_stop and state.latched.value:
                trace.write(2, 'TRIP')
                wifi_trace.notify(getattr(trace, 'notifier', None), 'board_latch', now,
                                  session=trace.session, profile=subscriber_cfg.get('connection_profile'),
                                  received_target=targets.highest,
                                  last_can=targets.applied[-1][1] if targets.applied else None,
                                  camera_status=acquisition.get('t') if acquisition else None)
                last_traced_stop = operation
            # Never serialize or send recording data in the CAN/ACK path.
            if feed.batch:
                feed.flush()
            if now >= feed.next_accept:
                feed.accept(now)
    except CanDetached as error:
        # Leave via the normal stop path, never rebind a live operation.
        # systemd runs the serial/bitrate preflight and creates a new boot
        # nonce, a fresh guard and an unclaimed, passive endpoint.
        detached = str(error)
    finally:
        try:
            if state.armed.value:
                trip(reason=detached or 'ARM 请求停止')
        finally:
            state.closed.set()
            guard.join(2)
            if guard.is_alive():
                guard.terminate()
                guard.join()
            sock.close()
            if trace:
                trace.close()
            if effort_trace is not None:
                effort_trace.close()
            local_sock.close();Path(local_path).unlink(missing_ok=True)
            feed.close()
            if can_events is not None:
                can_events.close()
            bus.close()
            lockfile.close()
    if detached:
        print(json.dumps(dict(event='CAN_DETACHED', reason=detached), ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
