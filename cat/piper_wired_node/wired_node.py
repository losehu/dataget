#!/usr/bin/env python3
"""NVIDIA CAN endpoint. Passive until a new operator-authorized control lease."""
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

from wired_common import (CAN_FRAME, age_rejection, assert_wired, can_socket, config, damping_stop,
                          LEGACY_GRIPPER_LIMIT, checked_gripper_effort,
                          decode, encode, key_bytes, send_can, udp_receive,
                          udp_send, udp_socket, valid_age, validate_frames,
                          endpoint_socket, receive_endpoint, mild_future_error,
                          CLOCK_RECOVERY_COOLDOWN)
from transport_profiles import endpoint_profiles, timing as link_timing, WIRED_TIMING


def route_timing(route):
    """Timing of the transport a packet arrived on; only the wifi profile is relaxed."""
    return link_timing((route or {}).get('connection_profile', 'ethernet'))

FOLLOW_MODE_FRAME = (0x151, bytes([1, 1, 100, 0xAD, 0, 0, 0, 0]))
MIT_MODE_FRAME = (0x151, bytes([1, 6, 0, 0xAD, 0, 0, 0, 0]))  # V3 MOVE M
MIT_IDS = list(range(0x15A, 0x160))


class GuardState:
    def __init__(self, ctx):
        self.lock = ctx.RLock()
        self.armed = ctx.Value('b', False, lock=False)
        self.latched = ctx.Value('b', False, lock=False)
        self.stop_reason = ctx.Array('c', 256, lock=False)
        self.peer_until = ctx.Value('d', 0, lock=False)
        self.control_until = ctx.Value('d', 0, lock=False)
        self.ui_until = ctx.Value('d', 0, lock=False)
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
    def __init__(self, checked_at, reason):
        super().__init__(reason)
        self.checked_at = checked_at


def apply_command(bus, state, recovery, operation, message, timing=WIRED_TIMING, *,
                  gripper_limit=LEGACY_GRIPPER_LIMIT):
    """Apply one authenticated, sequenced command under the watchdog lock."""
    frames = validate_frames(message['frames'], gripper_limit=gripper_limit)
    readonly = all(cid == 0x4AF for cid, _ in frames)
    ids = [cid for cid, _ in frames]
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
    with state.lock:
        at = time.monotonic()
        lease_until = min(state.peer_until.value, state.control_until.value, state.ui_until.value)
        if not readonly and (operation is None or message.get('operation') != operation
                             or state.latched.value or at > lease_until):
            raise ValueError('Control lease is absent, expired or latched')
        fields = (message.get('sent'), message.get('offset'), message.get('uncertainty'))
        reason = age_rejection(at, *fields, timing['command_age'], timing['clock_uncertainty'])
        if reason is not None:
            token = None
            if ((follow_target or follow_mode) and message.get('request') and state.armed.value
                    and mild_future_error(at, *fields, timing['clock_uncertainty'])):
                token = recovery.begin(at, lease_until)
            if token is None:
                # WiFi: a command that is merely late (clock and timestamps otherwise valid) is
                # dropped: not sent to CAN and not latched. The ARM stops by itself when nothing
                # was confirmed within miss_budget; the lease watchdog still covers a dead link.
                if (timing.get('miss_budget', 0) > 0 and (follow_target or follow_mode)
                        and message.get('request') and state.armed.value and recovery.token is None
                        and age_rejection(at, *fields, float('inf'), timing['clock_uncertainty']) is None):
                    return {'ok': False, 'error': reason, 'retry': 'stale_skip'}, (at, reason), False
                raise RejectedCommandTime(at, reason)
            # The independent watchdog sees the shortened lease even if this
            # process stops. Heartbeats cannot extend it during the pause.
            state.peer_until.value = recovery.deadline
            return {'ok': False, 'error': reason, 'retry': 'clock_resync', 'resume_token': token}, (at, reason), False
        resumed = False
        if not readonly:
            if recovery.token is not None:
                if refresh_mode or not follow_target or not recovery.permits(message.get('resume_token'), at):
                    raise ValueError('校时恢复缺少有效的新指令')
                resumed = True
            state.armed.value = True
        if refresh_mode:
            frames.insert(0, MIT_MODE_FRAME if refresh_mode == 'mit' else FOLLOW_MODE_FRAME)
        send_can(bus, frames)
        sent_at = time.monotonic()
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


def guard_reason(state, now, parent_alive=True):
    if not state.armed.value:
        return None
    if not parent_alive:
        return 'endpoint process died'
    if state.latched.value:
        return 'latched stop'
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


def guard_process(parent, channel, state):
    bus = can_socket(channel)
    last_stop = 0.0
    last_failure = float('-inf')
    last_latch_log = float('-inf')
    orphan_started = None
    try:
        while not state.closed.wait(.005):
            now = time.monotonic()
            alive = os.getppid() == parent
            # Evaluate the latch while holding the same lock as CLAIM/CAN TX.
            # An old stop decision must not relatch a freshly authorized session.
            with state.lock:
                reason = guard_reason(state, time.monotonic(), alive)
                if reason and now-last_stop >= .05:
                    record_latch(state, reason)
                    try:
                        damping_stop(bus)
                    except OSError as error:
                        if now - last_failure >= 1:
                            print('DAMPING_SEND_FAILED: ' + str(error), flush=True)
                            last_failure = now
                    # 2026-12-11：这里原来是 `if last_stop == 0`，一个进程生命周期里只打一次；
                    # 而第二次评估时 latched 已经是 True，guard_reason 先判 latched、
                    # 直接返回 'latched stop' —— 于是真原因（到底哪条租约过期了）被吞掉。
                    # 12-11 那天 ARM 侧查了一整天「跟随无声停止」，Cat 这边从头到尾
                    # 只留下一句没有信息量的 'latched stop'。
                    # 每次真正锁停都要说清是谁、以及四条租约各自还剩多少。
                    if reason != 'latched stop' and now-last_latch_log >= 1:
                        print(json.dumps({'event': 'DAMPING_LATCHED', 'reason': reason,
                                          'peer_in_ms': round((state.peer_until.value-now)*1000, 1),
                                          'control_in_ms': round((state.control_until.value-now)*1000, 1),
                                          'ui_in_ms': round((state.ui_until.value-now)*1000, 1),
                                          'progress_age_ms': round((now-state.progress.value)*1000, 1)},
                                         ensure_ascii=False), flush=True)
                        last_latch_log = now
                    last_stop = now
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
    return {'channel': cfg['can_channel'], 'serial': serial, 'bitrate': 1000000,
            'interface': cfg['interface'], 'ip': cfg['local_ip']}


def timing_log_fields(message, checked_at):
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

    sent, offset = number('sent'), number('offset')
    age = checked_at - (sent + offset) if sent is not None and offset is not None else None
    return {'age_ms': millis(age), 'uncertainty_ms': millis(number('uncertainty'))}


def configured_gripper_limit(path=Path(__file__).resolve().with_name('config.json')):
    # Only local configuration can raise the limit. Never trust the command sender.
    try:
        settings = json.loads(path.read_text())
    except FileNotFoundError:
        return LEGACY_GRIPPER_LIMIT
    return checked_gripper_effort(settings.get('gripper_effort', LEGACY_GRIPPER_LIMIT))


def main():
    cfg = config()
    gripper_limit = configured_gripper_limit()
    profiles = endpoint_profiles(cfg)
    if len(profiles) == 1:
        assert_wired(cfg)
    metadata = interface_metadata(cfg)
    metadata['gripper_limit'] = gripper_limit
    lockfile = open(cfg['lock_file'], 'a')
    fcntl.flock(lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
    bus = can_socket(cfg['can_channel'])
    sock = endpoint_socket(cfg['control_port'])
    local_path=cfg.get('local_events_socket',str(Path(__file__).resolve().parent/'local-events.sock'))
    Path(local_path).unlink(missing_ok=True)
    local_sock=socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM)
    local_sock.bind(local_path);os.chmod(local_path,0o600);local_sock.setblocking(False)
    acquisition=None
    key = key_bytes(cfg)
    boot = uuid.uuid4().hex
    ctx = mp.get_context('spawn')
    state = GuardState(ctx)
    guard = ctx.Process(target=guard_process, args=(os.getpid(), cfg['can_channel'], state))
    guard.start()
    running = True
    subscriber = None
    subscriber_cfg = None
    client_id = None
    operation = None
    used_operations = set()
    client_seq = -1
    sequence = 0
    pending = []
    high_speed_sent = {}
    last_status = last_frames = 0.0
    last_time_rejection = {}
    last_damping_failure = float('-inf')
    clock_recovery = FollowClockRecovery()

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
        try:
            udp_send(sock, encode(message, key), address, route or subscriber_cfg)
        except OSError:
            # A disconnected link must not stop the endpoint for the other
            # transport. Its control lease still expires in the watchdog.
            pass

    def trip(force=False, reason='ARM 请求停止'):
        nonlocal last_damping_failure
        failure = None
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

    def report_time_rejection(message, route, checked_at, reason):
        profile = route.get('connection_profile', 'ethernet')
        kind = message['type']
        key = (profile, kind)
        now = time.monotonic()
        if now - last_time_rejection.get(key, float('-inf')) < 1:
            return
        last_time_rejection[key] = now
        print(json.dumps({'event': 'control_time_rejected', 'kind': kind, 'profile': profile,
                          'sequence': message['seq'], 'reason': reason,
                          'armed': bool(state.armed.value), 'latched': bool(state.latched.value),
                          **timing_log_fields(message, checked_at)}, allow_nan=False), flush=True)

    print(json.dumps({'ready': metadata, 'boot': boot, 'motion': 'passive'}), flush=True)
    try:
        while running:
            now = time.monotonic()
            state.progress.value = now
            ready, _, _ = select.select([sock, bus, local_sock], [], [], .002)
            if local_sock in ready:
                for _ in range(8):
                    try:local=json.loads(local_sock.recv(16384))
                    except BlockingIOError:break
                    except (ValueError,UnicodeError):continue
                    if not isinstance(local,dict):continue
                    if local.get('type')=='RECORDER_STOP':
                        # 录制端主动要求锁停：原因只有它知道，不记下来就又是一次无声停臂。
                        print(json.dumps({'event':'DAMPING_LATCHED','reason':'RECORDER_STOP',
                                          'detail':str(local.get('reason'))[:300]},ensure_ascii=False),flush=True)
                        trip(reason=local.get('reason') or 'RECORDER_STOP')
                    elif (local.get('type')=='ACQUISITION' and isinstance(local.get('t'),(int,float))
                          and 0<=time.monotonic()-local['t']<=.5):
                        acquisition=local
            if bus in ready:
                for _ in range(128):
                    try:
                        raw, ancillary, flags, _ = bus.recvmsg(16, 128)
                    except BlockingIOError:
                        break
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
                    if (cid in (0x2A1, 0x2A5, 0x2A6, 0x2A7, 0x2A8, 0x4AF)
                            or 0x261 <= cid <= 0x266 or 0x150 <= cid <= 0x15F):
                        pending.append([cid, data[:length].hex(), stamp])
                    elif 0x251 <= cid <= 0x256 and stamp - high_speed_sent.get(cid, 0.0) >= .009:
                        high_speed_sent[cid] = stamp   # joint current feedback, ~100 Hz each
                        pending.append([cid, data[:length].hex(), stamp])
            if sock in ready:
                for _ in range(64):
                    try:
                        packet, address, arrived_cfg = receive_endpoint(sock, profiles)
                    except BlockingIOError:
                        break
                    except ValueError:
                        continue
                    message = None
                    time_failure = None
                    try:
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
                            if state.armed.value and not state.latched.value and not same_owner:
                                continue
                            if not same_owner:
                                client_seq = -1
                                operation = None
                            client_id, subscriber = message['client'], address
                            subscriber_cfg = arrived_cfg
                            emit('HELLO', metadata=dict(metadata, interface=arrived_cfg['interface'],
                                 ip=arrived_cfg['local_ip'], connection_profile=arrived_cfg.get('connection_profile','ethernet'),
                                 follow_mode_with_target=True, mit_follow=True,
                                 high_speed_feedback=True))
                            continue
                        if (arrived_cfg is not subscriber_cfg or address != subscriber or message['client'] != client_id
                                or message['boot'] != boot or message['seq'] <= client_seq):
                            continue
                        client_seq = message['seq']
                        if kind == 'PING':
                            received = time.monotonic()
                            emit('PONG', t0=message['sent'], t1=received, t2=time.monotonic())
                        elif kind == 'CLAIM':
                            if message['operation'] in used_operations:
                                raise ValueError('Operation nonce already used; press Start again')
                            at = time.monotonic()
                            link = route_timing(arrived_cfg)
                            reason = age_rejection(at, message.get('sent'), message.get('offset'), message.get('uncertainty'),
                                                   link['command_age'], link['clock_uncertainty'])
                            if reason is not None:
                                time_failure = (at, reason)
                                raise ValueError(reason)
                            with state.lock:
                                if state.armed.value and not state.latched.value:
                                    raise ValueError('Follower is already owned by a running operation')
                                operation = message['operation']
                                used_operations.add(operation)
                                state.armed.value = False
                                state.stop_reason.value = b''
                                state.latched.value = False
                                state.peer_until.value = time.monotonic()+link['peer_lease']
                                state.control_until.value = time.monotonic()+link['control_lease']
                                state.ui_until.value = time.monotonic()+link['ui_lease']
                                clock_recovery = FollowClockRecovery(link)
                            emit('ACK', request=message['request'], ok=True)
                        elif kind == 'HB':
                            if operation != message.get('operation'):
                                continue
                            at = time.monotonic()
                            link = route_timing(arrived_cfg)
                            if not valid_age(at, message['sent'], message['offset'], message['uncertainty'],
                                             link['command_age'], link['clock_uncertainty']):
                                continue
                            if message.get('stop'):
                                trip()
                            else:
                                renew_lease(state, clock_recovery, at, message, link)
                        elif kind == 'CMD':
                            try:
                                reply, rejection, resumed = apply_command(
                                    bus, state, clock_recovery, operation, message,
                                    route_timing(arrived_cfg), gripper_limit=gripper_limit)
                            except RejectedCommandTime as error:
                                time_failure = (error.checked_at, str(error))
                                raise
                            emit('ACK', request=message.get('request'), **reply)
                            if rejection:
                                report_time_rejection(message, arrived_cfg, *rejection)
                            if resumed:
                                print(json.dumps({'event': 'follow_clock_resumed', 'sequence': message['seq'],
                                                  'pause_ms': round((reply['sent']-clock_recovery.last_started)*1000, 2)}), flush=True)
                    except (ValueError, KeyError, TypeError, OSError) as error:
                        if message and message.get('type') == 'CMD' and state.armed.value:
                            trip(reason=str(error) or type(error).__name__)
                        if message and message.get('request'):
                            emit('ACK', address, route=arrived_cfg, request=message['request'], ok=False,
                                 error=str(error), stop_reason=state.stop_reason.value.decode('utf-8', 'replace'))
                        if time_failure is not None:
                            report_time_rejection(message, arrived_cfg, *time_failure)
            now = time.monotonic()
            if subscriber and pending and now-last_frames >= route_timing(subscriber_cfg)['frames_interval']:
                for start in range(0, len(pending), 12):
                    emit('FRAMES', frames=pending[start:start+12])
                pending.clear()
                last_frames = now
            elif not subscriber:
                pending.clear()
            if subscriber and now-last_status >= .02:
                fresh=acquisition if acquisition and now-acquisition['t']<=.2 else None
                if fresh and fresh['profile']!=subscriber_cfg.get('connection_profile','ethernet'):
                    fresh=None
                emit('STATUS', latched=bool(state.latched.value), armed=bool(state.armed.value),
                     stop_reason=state.stop_reason.value.decode('utf-8', 'replace'),
                     operation=operation, remote_time=now,acquisition=fresh)
                last_status = now
    finally:
        try:
            if state.armed.value:
                trip()
        finally:
            state.closed.set()
            guard.join(2)
            if guard.is_alive():
                guard.terminate()
                guard.join()
            sock.close()
            local_sock.close();Path(local_path).unlink(missing_ok=True)
            bus.close()
            lockfile.close()


if __name__ == '__main__':
    main()
