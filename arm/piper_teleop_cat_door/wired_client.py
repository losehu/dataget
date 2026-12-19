"""Raw time for control age, local monotonic time for data and watchdogs."""
import collections
import errno
import json
import math
import multiprocessing as mp
import queue
import select
import socket
import threading
import time
import uuid
import wifi_trace

from control_timing import current_cycle, request_realtime
from link_timing import WIRED_TIMING, timing as link_timing
from wired_common import (unpack_feedback, ClockMap, MAX_CLOCK_UNCERTAINTY, CLOCK_SAMPLE_TTL,
                          RAW_CLOCK, raw_time, clock_pair, finite_number, valid_age,
                          CLOCK_RECOVERY_PING_INTERVAL, CLOCK_STABLE_SAMPLES,
                          assert_wired, config, decode, encode, key_bytes,
                          udp_receive, udp_send, udp_socket)

_instance = None
_instance_lock = threading.Lock()
_desktop_process = False

# The kernel queued nothing: a full socket buffer or a full device queue.
# Unlike ENETDOWN/ENETUNREACH these say nothing about the link itself.
TRANSIENT_TX_ERRORS = frozenset({errno.EAGAIN, errno.EWOULDBLOCK, errno.ENOBUFS})
TX_RETRY_STEP = .00025
STOP_SEND_BUDGET = .010  # per STOP call; the watchdog repeats STOP itself


class SendCongested(OSError):
    """A datagram was refused for the whole retry budget and dropped.

    Still an OSError, so a caller that does not handle congestion fails closed.
    """


def transmit(send, sock, budget, clock=time.monotonic, sleep=time.sleep):
    """Send once, retrying identical bytes only while the kernel queued nothing.

    Return the number of retries. Raise SendCongested after the budget, any
    other OSError at once. The caller never resends the bytes afterwards.
    """
    start = clock()
    retries = 0
    while True:
        try:
            send()
            return retries
        except OSError as exc:
            if exc.errno not in TRANSIENT_TX_ERRORS:
                raise
            left = budget - (clock() - start)
            if left <= 0:
                raise SendCongested(exc.errno, '发送拥塞（%s），%.1f ms 内重试 %d 次仍未发出'
                                    % (errno.errorcode.get(exc.errno, exc.errno),
                                       budget * 1000, retries)) from exc
            retries += 1
            step = min(left, TX_RETRY_STEP)
            if exc.errno == errno.ENOBUFS or sock is None:
                sleep(step)  # a device queue, not the socket buffer; select cannot see it
            else:
                select.select([], [sock], [], step)


def use_motion_process():
    """Opt the desktop into the process proxy before its first passive HELLO."""
    global _desktop_process
    with _instance_lock:
        if _instance is not None:
            raise RuntimeError('切换控制进程前必须先释放原连接')
        _desktop_process = True


def send_stop():
    """Independent watchdogs use this path without a live client thread or session."""
    cfg = config()
    sock = udp_socket(cfg)
    try:
        packet = encode({'type': 'STOP', 'request': uuid.uuid4().hex}, key_bytes(cfg))
        peer = (cfg['peer_ip'], cfg['control_port'])
        delivered, failure = 0, None
        deadline = time.monotonic() + STOP_SEND_BUDGET
        # One congested copy must not cancel the others. STOP is idempotent.
        for _ in range(3):
            try:
                transmit(lambda: udp_send(sock, packet, peer, cfg), sock,
                         max(0., deadline - time.monotonic()))
                delivered += 1
            except OSError as exc:
                failure = exc
        if not delivered:
            raise failure
    finally:
        sock.close()


class LinkClock(ClockMap):
    """Fit raw-to-raw only. Keep camera, CAN and HDF5 timestamps monotonic.

    Cat_mono - ARM_mono = raw_offset + Cat(mono-raw) - ARM(mono-raw).
    Refresh the Cat conversion on each valid PONG and sample the ARM side
    locally at use time, including during an NTP frequency adjustment.
    """
    def __init__(self, max_uncertainty=MAX_CLOCK_UNCERTAINTY, sample_ttl=CLOCK_SAMPLE_TTL):
        super().__init__(CLOCK_STABLE_SAMPLES, max_uncertainty, sample_ttl)
        self._cat_delta = 0.0

    @classmethod
    def for_timing(cls, timing):
        return cls(timing['clock_uncertainty'], timing.get('clock_sample_ttl', CLOCK_SAMPLE_TTL))

    def observe_pong(self, message, arrived_raw):
        t0, t1, t2 = message['raw_t0'], message['raw_t1'], message['raw_t2']
        if not all(map(finite_number, (t0, t1, t2, message['t2']))):
            return
        if self.observe(t0, t1, t2, arrived_raw):
            self._cat_delta = message['t2'] - t2

    def estimate(self, now=None):
        return super().estimate(raw_time() if now is None else now)

    def data_offset(self, mono, raw, raw_offset):
        return raw_offset + self._cat_delta - (mono - raw)

    @property
    def offset(self):
        mono, raw = clock_pair()
        return self.data_offset(mono, raw, self._sample[2])

    def local(self, remote_stamp):
        return remote_stamp - self.offset


class FollowClockRecovery:
    def __init__(self, token, sent_at, timing=WIRED_TIMING):
        self.token = token
        self.started_raw = raw_time()
        self.deadline = sent_at + timing['recovery_window']
        self.clock = LinkClock.for_timing(timing)


# recovered: the Cat recorded this target from a later packet's history. It
# was never written to CAN. Only the recording may use it.
TargetReceipt = collections.namedtuple(
    'TargetReceipt', 'seq sent local rtt_ms uncertainty_ms offset refreshed recovered',
    defaults=(False,))
CARRIED_TARGETS = 3  # target_history_v1: previous targets carried by each TARGET
_Outstanding = collections.namedtuple(
    '_Outstanding', 'request submitted offset uncertainty_ms refreshed resume')


class TargetStream:
    """One WiFi CLAIM. Only the Cat's record of completed CAN writes advances it.

    Protected by Link.lock. Pending stores metadata, never a command to replay.
    """
    def __init__(self, operation):
        self.operation = operation
        self.seq = self.confirmed = 0
        self.last_sent = 0.
        self.deadline = None
        self.pending = {}
        self.ready = collections.deque()
        # [seq, raw_sent, frames] of the newest submitted targets. Sent again
        # only as recording history, never as a command to apply.
        self.carried = collections.deque(maxlen=CARRIED_TARGETS)

    def check(self, link, now):
        if not link.actor or link.actor[3].is_set() or self.operation != link.operation:
            raise RuntimeError('跟随会话已结束')
        if self.deadline is not None and now >= self.deadline:
            raise RuntimeError('WiFi 跟随指令确认超时，停止保护')
        if link.clock_recovery is not None and now >= link.clock_recovery.deadline:
            raise RuntimeError('跟随重新校时超时，停止保护')

    def acknowledge(self, link, message, arrived):
        number = message.get('target_seq')
        if (message.get('operation') != self.operation or type(number) is not int
                or number <= self.confirmed):
            return
        entry = self.pending.get(number)
        if not entry or message.get('request') != entry.request:
            return
        self.check(link, arrived)
        recovery = link.clock_recovery
        if message.get('ok') is not True:
            if message.get('retry') == 'stale_skip':
                return
            token = message.get('resume_token')
            if (message.get('retry') == 'clock_resync' and isinstance(token, str)
                    and len(token) == 32 and all(c in '0123456789abcdef' for c in token)):
                if recovery is None:
                    link.clock_recovery = FollowClockRecovery(token, entry.submitted, link.timing)
                elif recovery.token != token:
                    raise RuntimeError('跟随重新校时令牌发生变化')
                return
            raise RuntimeError('从臂拒绝指令: ' + (message.get('stop_reason')
                               or message.get('error') or '未知原因'))
        tail = message.get('applied')
        if (not isinstance(tail, list) or not 1 <= len(tail) <= 32
                or tail[-1] != [number, message.get('sent')]):
            raise RuntimeError('从臂确认缺少实际下发时间')
        # Each ACK includes a short rolling log. Recover a lost response, but
        # never fill gaps with guesses: superseded targets have no CAN stamp.
        receipts = []
        prev, stamp = 0, 0.
        history = (link.metadata or {}).get('target_history_v1') is True
        for index, pair in enumerate(tail):
            # [seq, sent] is a CAN write. [seq, stamp, 'history'] is a skipped
            # target the Cat recorded from history only. Never the newest entry.
            recovered = (isinstance(pair, list) and len(pair) == 3 and pair[2] == 'history'
                         and history and index < len(tail) - 1)
            if (not isinstance(pair, list) or len(pair) != (3 if recovered else 2)
                    or type(pair[0]) is not int
                    or not finite_number(pair[1]) or not prev < pair[0] <= number
                    or pair[1] <= stamp):
                raise RuntimeError('从臂下发记录顺序异常')
            prev, stamp = pair[:2]
            if prev <= self.confirmed:
                continue
            origin = self.pending.get(prev)
            if not origin or stamp <= self.last_sent or arrived < origin.submitted:
                raise RuntimeError('从臂确认与本轮目标不匹配')
            receipts.append(TargetReceipt(prev, stamp, stamp-origin.offset,
                                          (arrived-origin.submitted)*1000,
                                          origin.uncertainty_ms, origin.offset, origin.refreshed,
                                          recovered))
        if len(self.ready)+len(receipts) > 64:
            raise RuntimeError('主机未及时处理跟随确认')
        if recovery is not None:
            if entry.resume != recovery.token:
                raise RuntimeError('跟随重新校时确认不匹配')
            link.clock = recovery.clock
            link.clock_recovery = None
        self.ready.extend(receipts)
        self.confirmed, self.last_sent = number, stamp
        # A delayed datagram must not buy another full watchdog window.
        self.deadline = entry.submitted + link.timing['miss_budget']
        link.last_follow_ok = entry.submitted
        link.last_rpc_rtt_ms = receipts[-1].rtt_ms
        while self.pending and next(iter(self.pending)) <= number:
            self.pending.pop(next(iter(self.pending)))


class Link:
    trace = None
    timing = WIRED_TIMING
    follow_deadline = None
    stream = None
    tx_retries = 0
    tx_drops = 0
    # First refused datagram of the current congestion. Any sent datagram clears it.
    tx_congested_since = None

    def __init__(self):
        self.cfg = config()
        assert_wired(self.cfg)
        # A transport switch closes this Link. No disk reads in the control loop.
        self.timing = link_timing(self.cfg.get('connection_profile'))
        self.last_follow_ok = float('-inf')
        self.key = key_bytes(self.cfg)
        self.sock = udp_socket(self.cfg)
        self.trace = wifi_trace.attach(self.sock, 'host', True)
        self.peer = (self.cfg['peer_ip'], self.cfg['control_port'])
        self.client = uuid.uuid4().hex
        self.operation = None
        self.boot = None
        self.sequence = 0
        self.remote_sequence = -1
        self.feedback_seq = {}
        # PING and PONG are owned by the same network thread. The two
        # echoed timestamps identify a request without changing the wire.
        self.wifi_pings = collections.deque(maxlen=32)
        self.can_progress = {}
        self.clock = LinkClock.for_timing(self.timing)
        self.clock_recovery = None
        self.peer_seen = mp.get_context('spawn').Value('d', 0.0, lock=False)
        self.metadata = None
        self.last_status = {}
        self.actor = None
        self.receivers = set()
        self.pending = {}
        self.lock = threading.RLock()
        self.tx_lock = threading.Lock()
        self.closed = threading.Event()
        self.invalid_packets = 0
        self.tx_retries = 0
        self.error = None
        self.route_error = None
        self.rx_failure = None
        self.route_checked = time.monotonic()
        self.rtts = collections.deque(maxlen=1000)
        self.last_rpc_rtt_ms = None
        self.route_thread = threading.Thread(target=self.monitor_route, name='Ethernet-route-check', daemon=True)
        self.route_thread.start()
        self.thread = threading.Thread(target=self._receive_loop, name='Ethernet-CAN', daemon=True)
        self.thread.start()

    def send(self, kind, *, clock_map=None, **fields):
        timing = current_cycle() if kind in ('CMD', 'TARGET') else None
        if timing is not None:
            timing.mark('tx_lock_wait')
        with self.tx_lock:
            if timing is not None:
                timing.mark('tx_lock_acquired')
            self.sequence += 1
            message = {'type': kind, 'client': self.client, 'boot': self.boot,
                       'seq': self.sequence, 'operation': self.operation,
                       **fields}
            if kind == 'HELLO' and (self.cfg or {}).get('connection_profile') == 'wifi':
                message['wifi_order_v1'] = True
                message['packed_feedback_v1'] = True
            sent, raw = clock_pair()
            message.update(clock_domain=RAW_CLOCK, sent=sent, raw_sent=raw)
            estimate = None
            # HELLO/PING can obtain the initial estimate. Timed control cannot.
            if kind not in ('HELLO', 'PING'):
                clock = clock_map or self.clock
                offset, uncertainty, estimate = clock.packet_estimate(raw)
                estimate['clock_domain'] = RAW_CLOCK
                estimate['raw_sent'] = raw
                if uncertainty > self.timing['clock_uncertainty']:
                    self.stop_actor('ARM 校时超限：%.2f ms' % (uncertainty * 1000))
                    raise RuntimeError('ARM 校时样本不足或误差超过 %.2f ms，停止保护'
                                       % (self.timing['clock_uncertainty'] * 1000))
                # Existing passive monitors read the original MONOTONIC fields.
                message.update(offset=clock.data_offset(sent, raw, offset),
                               raw_offset=offset, uncertainty=uncertainty)
                if kind == 'TARGET':
                    estimate.update(target_offset=message['offset'], target_uncertainty=uncertainty)
            packet = encode(message, self.key)
            if timing is not None:
                timing.mark('udp_encoded')
            try:
                retries = transmit(lambda: udp_send(self.sock, packet, self.peer, self.cfg),
                                   self.sock, self.timing.get('tx_retry_budget', .001))
            except OSError as exc:
                if isinstance(exc, SendCongested):
                    self.tx_drops += 1
                    if self.tx_congested_since is None:
                        self.tx_congested_since = time.monotonic()
                if self.trace:
                    self.trace.write(0, message, len(packet), exc.errno or errno.EIO)
                raise
            self.tx_retries += retries
            self.tx_congested_since = None
            if self.trace:
                self.trace.write(0, message, len(packet))
            if kind == 'PING' and (self.cfg or {}).get('connection_profile') == 'wifi':
                self.wifi_pings.append((message['boot'], message['operation'], sent, raw))
            if timing is not None:
                timing.mark('udp_sent')
            return sent, estimate

    def start_async_follow(self):
        """Called only after synchronous claiming, homing and enabling."""
        with self.lock:
            if self.cfg.get('connection_profile') != 'wifi':
                return False
            meta = self.metadata or {}
            if meta.get('async_follow_v1') is not True:
                return False  # older paired boards keep the synchronous protocol
            if (not self.operation or not self.actor or self.actor[3].is_set()
                    or self.stream is not None or self.clock_recovery is not None
                    or meta.get('follow_mode_with_target') is not True
                    or not self.timing['miss_budget']):
                raise RuntimeError('WiFi 异步跟随会话尚未就绪')
            self.stream = TargetStream(self.operation)
            return True

    def submit_target(self, frames, refresh_mode=False):
        """Send one new target without waiting for its ACK. Never retransmit it."""
        fields = dict(frames=[[cid, bytes(data).hex()] for cid, data in frames], follow=True)
        with self.lock:
            stream = self.stream
            if stream is None:
                raise RuntimeError('尚未启动异步跟随')
            stream.check(self, time.monotonic())
            recovery = self.clock_recovery
            clock = self.clock if recovery is None else recovery.clock
            if recovery is not None:
                if clock.uncertainty > self.timing['clock_uncertainty']:
                    return None
                fields['resume_token'] = recovery.token
                refresh_mode = False
                # Earlier send times belong to the abandoned clock estimate.
                stream.carried.clear()
            elif stream.carried and (self.metadata or {}).get('target_history_v1') is True:
                fields['history'] = list(stream.carried)
            if refresh_mode:
                fields['refresh_follow_mode'] = refresh_mode
            if len(stream.pending) >= 64:
                raise RuntimeError('WiFi 未确认目标过多，停止保护')
            # Only acknowledge verified CAN receipts from this operation.
            # A submitted or superseded sequence is never a receipt.
            if stream.confirmed and (self.metadata or {}).get('target_ack_tail_v1') is True:
                fields['ack_through'] = stream.confirmed
            request = uuid.uuid4().hex
            stream.seq += 1
            cycle = current_cycle()
            if cycle is not None:
                cycle.request(request)
            try:
                sent, estimate = self.send('TARGET', request=request, target_seq=stream.seq,
                                           clock_map=clock, **fields)
            except SendCongested:
                # Nothing left the host. The sequence gap looks like a lost
                # datagram to the Cat. The next cycle sends a fresh target;
                # this one is never resent. Continuous drops still meet the
                # deadline of the last confirmed target.
                if stream.deadline is None:
                    stream.deadline = time.monotonic() + self.timing['miss_budget']
                return None
            stream.pending[stream.seq] = _Outstanding(
                request, sent, estimate['target_offset'], estimate['target_uncertainty']*1000,
                bool(refresh_mode), fields.get('resume_token'))
            if estimate.get('raw_sent') is not None:
                stream.carried.append([stream.seq, estimate['raw_sent'], fields['frames']])
            if stream.deadline is None:
                stream.deadline = sent + self.timing['miss_budget']
            return stream.seq

    def drain_targets(self):
        with self.lock:
            if self.stream is None:
                return []
            self.stream.check(self, time.monotonic())
            ready = list(self.stream.ready)
            self.stream.ready.clear()
            return ready

    def require_ready(self, timeout=3):
        with self.lock:
            if self.clock_recovery is not None and (not self.actor or self.actor[3].is_set()):
                # A resume token is bound to the old claim. Require a completely
                # fresh clock fit before granting the next operation.
                self.clock = LinkClock.for_timing(self.timing)
                self.clock_recovery = None
        deadline = time.monotonic()+timeout
        while time.monotonic() < deadline:
            if self.healthy():
                return self.metadata
            time.sleep(.01)
        raise RuntimeError('从臂连接尚未就绪: ' + (self.route_error or self.error or str(self.last_status)))

    def healthy(self):
        now = time.monotonic()
        return (not getattr(self, 'rx_failure', None) and self.metadata is not None
                and self.clock.uncertainty <= self.timing['clock_uncertainty']
                and now-self.peer_seen.value <= self.timing['peer_timeout'] and self.route_error is None
                and now-self.route_checked <= .6 and self.tx_stalled(now) is None)

    def tx_stalled(self, now):
        """Seconds without any datagram leaving the host, once past peer_timeout."""
        since = self.tx_congested_since
        if since is None or now - since <= self.timing['peer_timeout']:
            return None
        return now - since

    def monitor_route(self):
        # ip/udev subprocesses must not delay command ACKs or timestamped CAN RX.
        # Packets remain pinned to the physical NIC on every send and receive.
        while not self.closed.wait(.25):
            try:
                try:
                    assert_wired(self.cfg)
                except (TimeoutError, socket.timeout):
                    # Retry the read-only kernel lookup once. Identity, route
                    # mismatches and link loss still fail on the very first check.
                    assert_wired(self.cfg)
                self.route_error = None
            except Exception as error:
                if isinstance(error, (TimeoutError, socket.timeout)):
                    self.route_error = '内核路由查询连续两次超时（单次 40 ms）'
                else:
                    self.route_error = '网口校验失败：' + (str(error) or type(error).__name__)
                self.stop_actor(self.route_error)
            finally:
                self.route_checked = time.monotonic()

    def stop_actor(self, reason):
        actor = self.actor
        if not actor or actor[3].is_set():
            return
        fail = actor[4] if len(actor) > 4 else None
        try:
            if fail:
                fail(reason)
        finally:
            actor[3].set()
        if self.trace:
            self.trace.write(2, 'LINK_STOP')
        if reason != getattr(self, '_last_stop_reason', None):
            self._last_stop_reason = reason
            try:
                print(json.dumps(dict(event='follow_stopped_by_link', reason=reason,
                                      invalid_packets=getattr(self, 'invalid_packets', 0),
                                      tx_retries=getattr(self, 'tx_retries', 0),
                                      tx_drops=self.tx_drops), ensure_ascii=False), flush=True)
            except OSError:
                pass  # logging must not terminate the ACK reader

    def follow_miss(self, kind, follow, recovery, reason):
        """A dropped WiFi target is never replayed or recorded as applied."""
        budget = self.timing['miss_budget']
        if not (budget and kind == 'CMD' and follow and recovery is None
                and self.actor and not self.actor[3].is_set()):
            return False
        elapsed = time.monotonic() - self.last_follow_ok
        if not 0 <= elapsed < budget:
            return False
        # Repeated 75 ms waits must not accumulate past the last confirmed
        # target's 250 ms budget even if mode refreshes are acknowledged.
        self.follow_deadline = self.last_follow_ok + budget
        try:
            print(json.dumps(dict(event='follow_command_missed', reason=reason,
                                  since_confirmed_ms=round(elapsed*1000, 2)), ensure_ascii=False), flush=True)
        except OSError:
            pass
        return True

    def rpc(self, kind, *, follow=False, **fields):
        timing = current_cycle() if follow and kind == 'CMD' else None
        if timing is not None:
            timing.mark('rpc_entered')
        recovery = self.clock_recovery if kind == 'CMD' and follow else None
        deadline = self.follow_deadline if kind == 'CMD' and follow else None
        if deadline is not None and time.monotonic() >= deadline:
            self.stop_actor('WiFi 跟随指令确认超时')
            raise RuntimeError('WiFi 跟随指令确认超时，停止保护')
        if recovery is not None:
            if time.monotonic() >= recovery.deadline:
                self.stop_actor('跟随重新校时超时，停止保护')
                raise RuntimeError('跟随重新校时超时，停止保护')
            if recovery.clock.uncertainty > self.timing['clock_uncertainty']:
                return None
            fields['resume_token'] = recovery.token
        if follow:
            fields['follow'] = True
        request = uuid.uuid4().hex
        done, result = threading.Event(), {}
        exchange = timing.request(request) if timing is not None else None
        if timing is not None:
            timing.mark('rpc_pending_lock_wait')
        with self.lock:
            self.pending[request] = (done, result, exchange, time.monotonic(),
                                     getattr(self, 'operation', None))
        if timing is not None:
            timing.mark('rpc_pending_registered')
        try:
            try:
                sent_at, estimate = self.send(kind, request=request,
                    clock_map=recovery.clock if recovery is not None else None, **fields)
            except SendCongested as exc:
                if timing is not None:
                    timing.mark('rpc_send_congested')
                # Same rule as a lost datagram: skip within the WiFi budget of
                # the last confirmed target, never resend this command.
                if self.follow_miss(kind, follow, recovery, 'send_congested'):
                    return None
                if not follow:
                    raise
                reason = '跟随指令发送拥塞：' + exc.strerror
                self.stop_actor(reason)
                raise RuntimeError(reason + '；停止并锁定本次跟随') from exc
            limit = self.timing['ack_wait']
            ack_wait = limit if recovery is None else min(limit, max(0.0, recovery.deadline-time.monotonic()))
            if deadline is not None:
                ack_wait = min(ack_wait, max(0., deadline-time.monotonic()))
            received = done.wait(ack_wait)
            if timing is not None:
                timing.mark('rpc_ack_wait_return' if received else 'rpc_ack_timeout')
            if deadline is not None and time.monotonic() >= deadline:
                self.stop_actor('WiFi 跟随指令确认超时')
                raise RuntimeError('WiFi 跟随指令确认超时，停止保护')
            if not received:
                if self.follow_miss(kind, follow, recovery, 'ack_timeout'):
                    return None
                reason = ('WiFi 指令 %.0f ms 未确认' if self.timing['miss_budget']
                          else '有线指令 %.0f ms 未确认') % (limit * 1000)
                self.stop_actor('重新校时后的新指令未获确认' if recovery else reason)
                if recovery is not None:
                    raise RuntimeError('重新校时后的新指令未获确认，停止保护')
                raise RuntimeError(reason + '；停止并锁定本次跟随')
            if not result.get('ok'):
                token = result.get('resume_token')
                if (kind == 'CMD' and follow and recovery is None and result.get('retry') == 'clock_resync'
                        and isinstance(token, str) and len(token) == 32
                        and all(c in '0123456789abcdef' for c in token)):
                    with self.lock:
                        self.clock_recovery = FollowClockRecovery(token, sent_at, self.timing)
                    print(json.dumps({'event': 'follow_clock_resync', 'reason': result.get('error'),
                                      **estimate}, ensure_ascii=False), flush=True)
                    return None
                if (result.get('retry') == 'stale_skip'
                        and self.follow_miss(kind, follow, recovery, result.get('error'))):
                    return None
                raise RuntimeError('从臂拒绝指令: ' + (result.get('stop_reason') or result.get('error') or '未知原因'))
            confirmed = time.monotonic()
            self.last_rpc_rtt_ms = (confirmed-sent_at)*1000
            if self.timing['miss_budget'] and follow and kind == 'CMD':
                # A mode refresh alone cannot extend the deadline for joint targets.
                if fields['frames'][0][0] in (0x155, 0x15A):
                    self.last_follow_ok = confirmed
                    self.follow_deadline = None
            if recovery is not None:
                with self.lock:
                    if self.clock_recovery is not recovery:
                        raise RuntimeError('重新校时期间连接已更换，停止保护')
                    self.clock = recovery.clock
                    self.clock_recovery = None
                print(json.dumps({'event': 'follow_clock_resumed', 'ack_rtt_ms': self.last_rpc_rtt_ms,
                                  **estimate}, ensure_ascii=False), flush=True)
            return result
        finally:
            with self.lock:
                self.pending.pop(request, None)
            if timing is not None:
                timing.mark('rpc_pending_cleared')

    def begin_control(self, heartbeat, ui_heartbeat, armed, stop, fail=None):
        with self.lock:
            if self.actor and not self.actor[3].is_set():
                raise RuntimeError('上一轮跟随仍在运行')
        self.require_ready()
        with self.lock:
            self.operation = uuid.uuid4().hex
            self.stream = None
            self.clock_recovery = None
            self.last_follow_ok = float('-inf')
            self.follow_deadline = None
            self._last_stop_reason = None
            self.actor = (heartbeat, ui_heartbeat, armed, stop, fail)
        try:
            self.rpc('CLAIM')
        except Exception:
            self.actor = None
            raise

    def _match_wifi_pong(self, message, arrived):
        # A high reply sequence alone is not proof of recent link progress.
        # Check the full trip against ClockMap's 100 ms sample limit, before
        # any sequence or watchdog update. No remote offset is needed here.
        if message.get('clock_domain') != RAW_CLOCK:
            return False
        t0, t2 = message.get('t0'), message.get('t2')
        start, rx, tx = (message.get(k) for k in ('raw_t0', 'raw_t1', 'raw_t2'))
        if not all(map(finite_number, (t0, t2, start, rx, tx))):
            return False
        elapsed = raw_time() - start
        if not (0 <= arrived - t0 <= .100 and 0 <= tx - rx <= elapsed <= .100):
            return False
        recovery = self.clock_recovery
        if recovery is not None and start < recovery.started_raw:
            return False
        key = (self.boot, self.operation, t0, start)
        try:
            index = self.wifi_pings.index(key)
        except ValueError:
            return False
        # A reply to any older probe is obsolete even if the peer assigned
        # it a higher reply number. Never count a probe twice.
        for _ in range(index + 1):
            self.wifi_pings.popleft()
        return True

    def _accept_reply(self, message, arrived):
        # Authenticate and verify the sender and boot before calling this.
        # Only global forward progress may refresh the independent watchdog.
        seq, kind = message.get('seq'), message['type']
        if type(seq) is not int or seq < 1:
            return False
        if self.cfg.get('connection_profile') != 'wifi':
            return seq > self.remote_sequence
        if not (self.metadata and self.metadata.get('wifi_order_v1') is True):
            return seq > self.remote_sequence and (
                kind != 'PONG' or self._match_wifi_pong(message, arrived))
        tx = message.get('tx_raw')
        if not finite_number(tx):
            return False
        if kind == 'HELLO':
            if seq <= self.remote_sequence:
                return False
            self.feedback_seq = dict.fromkeys(('HELLO', 'FRAMES', 'STATUS', 'PONG'), seq)
            self.can_progress.clear()
            return True
        # The two RAW clocks have different origins. Apply the signed
        # offset only after clock fit. PONG is needed to establish that fit.
        if kind != 'PONG' and not (kind == 'STATUS' and message.get('latched')):
            now = raw_time()
            offset, uncertainty = self.clock.estimate(now)
            if uncertainty <= self.timing['clock_uncertainty']:
                limit = (self.timing['ack_wait'] if kind == 'ACK' and 'target_seq' not in message
                         else self.timing['reply_age'])
                if not valid_age(now, tx, -offset, uncertainty, limit,
                                 self.timing['clock_uncertainty']):
                    return False
            elif kind != 'ACK':
                return False
        if kind == 'FRAMES':
            # Different batches carry different joints. Keep the newest data
            # per CAN ID, even if another joint or an ACK overtook this batch.
            if seq <= self.feedback_seq.get('HELLO', -1):
                return False
            fresh, progress = [], {}
            for item in message['frames']:
                cid, _, stamp = item
                if type(cid) is not int or not 0 <= cid <= 0x7ff or not finite_number(stamp):
                    return False
                prior, previous = self.can_progress.get(cid, (-1, -math.inf))
                if seq <= prior or stamp <= progress.get(cid, previous):
                    continue
                if seq <= self.feedback_seq.get('FRAMES', -1) and cid == 0x4AF:
                    continue  # multi-part firmware responses must stay in order
                fresh.append(item)
                progress[cid] = stamp
            if not fresh:
                return False
            for cid, stamp in progress.items():
                self.can_progress[cid] = (seq, stamp)
            message['frames'] = fresh
            self.feedback_seq[kind] = max(seq, self.feedback_seq.get(kind, -1))
            return True
        if kind in ('STATUS', 'PONG'):
            if seq <= self.feedback_seq.get(kind, -1):
                return False
            if kind == 'PONG' and not self._match_wifi_pong(message, arrived):
                return False
            self.feedback_seq[kind] = seq
            return True
        if kind != 'ACK':
            return seq > self.remote_sequence
        if message.get('operation') != self.operation:
            return False
        request = message.get('request')
        if not isinstance(request, str):
            return False
        with self.lock:
            if 'target_seq' in message:
                # TargetStream validates the receipt tail and original deadline.
                number = message['target_seq']
                stream = self.stream
                entry = stream.pending.get(number) if stream and type(number) is int else None
                return bool(entry and number > stream.confirmed and entry.request == request
                            and stream.operation == self.operation and self.actor
                            and not self.actor[3].is_set())
            pending = self.pending.get(request)
            return bool(pending and not pending[0].is_set() and pending[4] == self.operation
                        and 0 <= arrived - pending[3] < self.timing['ack_wait'])

    def observe_clock_reply(self, message, arrived):
        recovery = self.clock_recovery
        received = raw_time()
        if recovery is None:
            self.clock.observe_pong(message, received)
        elif message['raw_t0'] >= recovery.started_raw:
            recovery.clock.observe_pong(message, received)

    def _receive_loop(self):
        try:
            self.run()
        except Exception as exc:
            self.error = '从臂通信接收线程异常退出：%s %s' % (type(exc).__name__, exc)
            self.rx_failure = self.error
            self.stop_actor(self.error)
            raise

    def _probe(self, kind, **fields):
        """Periodic probes carry fresh times; the next one replaces a dropped
        one. A congested probe is never resent. Other errors propagate."""
        try:
            self.send(kind, **fields)
        except SendCongested:
            pass

    def run(self):
        request_realtime('ack')
        trace = self.trace
        last_ended = None
        hello_at = ping_at = heartbeat_at = 0.0
        while not self.closed.is_set():
            now = time.monotonic()
            try:
                if trace:
                    actor = self.actor
                    if actor and actor[3] is not last_ended and actor[3].is_set():
                        trace.write(2, 'CONTROL_END')
                        last_ended = actor[3]
                if self.stream is not None:
                    with self.lock:
                        if self.stream is not None and self.actor and not self.actor[3].is_set():
                            self.stream.check(self, now)
                stalled = self.tx_stalled(now)
                if stalled is not None and self.actor and not self.actor[3].is_set():
                    # Each probe is dropped alone, but no datagram at all for
                    # the peer timeout means the Cat's leases are expiring too.
                    self.stop_actor('%.0f ms 内未能发出任何报文（发送持续拥塞）' % (stalled * 1000))
                if now-hello_at >= .2 and (self.boot is None or now-self.peer_seen.value > self.timing['hello_after']):
                    hello_at = now
                    self._probe('HELLO')
                ping_interval = CLOCK_RECOVERY_PING_INTERVAL if self.clock_recovery is not None else .05
                if self.boot and now-ping_at >= ping_interval:
                    ping_at = now
                    self._probe('PING')
                if (self.actor and self.healthy() and self.clock_recovery is None
                        and now-heartbeat_at >= .02):
                    with self.lock:
                        if self.actor and self.clock_recovery is None:
                            control, ui, armed, stop = self.actor[:4]
                            heartbeat_at = now
                            self._probe('HB', control_age=max(0, now-control.value),
                                        ui_age=max(0, now-ui.value), stop=stop.is_set())
                ready, _, _ = select.select([self.sock], [], [], .001)
                if not ready:
                    continue
                for _ in range(128):
                    try:
                        packet, address = udp_receive(trace or self.sock, self.cfg)
                    except BlockingIOError:
                        break
                    except ValueError:
                        if trace:
                            trace.write(1, result=-5)
                        continue
                    if address != self.peer:
                        if trace:
                            trace.write(1, result=-5)
                        continue
                    try:
                        message = decode(packet, self.key)
                        if message.get('type') == 'FRAMES' and 'packed' in message:
                            if (self.metadata or {}).get('packed_feedback_v1') is not True:
                                raise ValueError('Unnegotiated feedback format')
                            message['frames'] = unpack_feedback(message['packed'])
                    except ValueError:
                        # Rejected datagrams must never renew the peer lease.
                        self.invalid_packets += 1
                        if trace:
                            trace.write(1, result=-1)
                        continue
                    arrived = time.monotonic()
                    if message['type'] == 'HELLO':
                        if (message.get('boot') == self.boot and self.boot is not None
                                and message['seq'] <= self.remote_sequence):
                            continue
                        if message['metadata'].get('connection_profile') != self.cfg.get('connection_profile', 'ethernet'):
                            self.metadata = None
                            raise RuntimeError('LubanCat 返回的连接方式与所选网口不符')
                        if message['metadata'].get('clock_domain') != RAW_CLOCK:
                            self.metadata = None
                            raise RuntimeError('LubanCat 未启用 RAW 控制时钟，请同步更新两端程序')
                        if self.boot is not None and self.boot != message['boot'] and self.actor:
                            self.stop_actor('LubanCat 已重启，停止保护')
                        if self.boot != message['boot']:
                            self.remote_sequence = -1
                            self.wifi_pings.clear()
                            with self.lock:
                                self.clock = LinkClock.for_timing(self.timing)
                                self.clock_recovery = None
                        self.boot = message['boot']
                        self.metadata = message['metadata']
                        if trace:
                            trace.pair(self.client, self.boot)
                    if not self.boot or message.get('boot') != self.boot or not self._accept_reply(message, arrived):
                        if trace:
                            trace.write(1, message, result=-3 if message.get('boot') != self.boot else -2)
                        continue
                    if self.peer_seen.value and arrived-self.peer_seen.value > self.timing['peer_timeout']:
                        self.stop_actor('%.1f ms 未收到 LubanCat 报文' % ((arrived-self.peer_seen.value)*1000))
                        with self.lock:
                            self.clock = LinkClock.for_timing(self.timing)
                            self.clock_recovery = None
                    advances = message['seq'] > self.remote_sequence
                    if advances:
                        self.remote_sequence = message['seq']
                        self.peer_seen.value = arrived
                    if trace:
                        trace.write(1, message, result=0 if advances else 1)
                    kind = message['type']
                    if kind == 'PONG':
                        if message.get('clock_domain') != RAW_CLOCK:
                            raise RuntimeError('LubanCat 校时时钟与当前连接不一致')
                        self.observe_clock_reply(message, arrived)
                        self.rtts.append((arrived-message['t0'])*1000)
                    elif kind == 'STATUS':
                        self.last_status = message
                        if (self.actor and message.get('operation') == self.operation
                                and message.get('latched')):
                            self.stop_actor('LubanCat 已锁停：' + (message.get('stop_reason') or '未返回详细原因'))
                    elif kind == 'ACK':
                        with self.lock:
                            if 'target_seq' in message:
                                if self.stream is not None and self.actor and not self.actor[3].is_set():
                                    self.stream.acknowledge(self, message, arrived)
                                continue
                            pending = self.pending.get(message.get('request'))
                            if pending and not pending[0].is_set():
                                pending[1].update(message)
                                if pending[2] is not None:
                                    pending[2].update(ack_decoded_mono=arrived,
                                                      ack_signal_mono=time.monotonic(),
                                                      ack_reader_tid=threading.get_native_id(),
                                                      ok=message.get('ok'))
                                pending[0].set()
                    elif kind == 'FRAMES' and self.clock.uncertainty <= self.timing['clock_uncertainty']:
                        import can
                        for cid, data, remote_stamp in message['frames']:
                            stamp = self.clock.local(remote_stamp)
                            frame = can.Message(arbitration_id=cid, data=bytes.fromhex(data),
                                                is_extended_id=False, is_rx=True,
                                                timestamp=stamp)
                            with self.lock:
                                for receiver in tuple(self.receivers):
                                    try:
                                        receiver.put_nowait(frame)
                                    except queue.Full:
                                        try:
                                            receiver.get_nowait()
                                        except queue.Empty:
                                            # The consumer drained the FIFO after Full.
                                            pass
                                        receiver.put_nowait(frame)
                    self.error = None
            except (OSError, ValueError, KeyError, RuntimeError) as error:
                self.error = str(error) or type(error).__name__
                self.stop_actor('链路线程异常：' + self.error)
                self.closed.wait(.01)

    def close(self):
        self.closed.set()
        self.thread.join(2)
        self.route_thread.join(1)
        self.sock.close()
        if self.trace:
            self.trace.close()
        with self.lock:
            for done, result, *_ in self.pending.values():
                result.update(ok=False, error='连接方式已切换')
                done.set()


def reset_link():
    """Called only after the stopped controller, cameras and reader are detached."""
    global _instance
    with _instance_lock:
        if _instance is not None:
            _instance.close()
            _instance = None


def get_link():
    global _instance
    with _instance_lock:
        if _instance is None:
            if _desktop_process:
                from motion_process import ProcessLink
                _instance = ProcessLink()
            else:
                _instance = Link()
        return _instance


class RemoteBus:
    async_enabled = False
    last_target_seq = None

    def __init__(self):
        self.receiver = None
        self.last_send_monotonic = None
        self.last_cat_sent = None

    def recv(self, timeout=None):
        link = get_link()
        if self.receiver is None:
            self.receiver = queue.Queue(maxsize=1024)
            with link.lock:
                link.receivers.add(self.receiver)
        try:
            return self.receiver.get(timeout=timeout)
        except queue.Empty:
            return None

    def follow_recovering(self):
        return get_link().clock_recovery is not None

    def supports_follow_mode_batch(self):
        return (get_link().metadata or {}).get('follow_mode_with_target') is True

    def send_batch(self, frames, *, follow=False, refresh_mode=False):
        # A skipped/failed target must never inherit the preceding ACK's key.
        self.last_cat_sent = None
        link = get_link()
        if not link.healthy():
            raise RuntimeError('连接或时钟已失效，拒绝控制')
        timing = current_cycle() if follow else None
        if timing is not None:
            timing.mark('command_framed_and_link_checked')
        if follow and self.async_enabled:
            self.last_send_monotonic = None
            self.last_target_seq = link.submit_target(frames, refresh_mode)
            return self.last_target_seq is not None
        fields = {'refresh_follow_mode': refresh_mode} if refresh_mode else {}  # True or 'mit'
        result = link.rpc('CMD', follow=follow, frames=[[cid, bytes(data).hex()] for cid, data in frames],
                          **fields)
        if result is None:
            self.last_send_monotonic = None
            return False
        sent = result['sent']
        self.last_send_monotonic = link.clock.local(sent)
        if finite_number(sent):
            self.last_cat_sent = float(sent)
        if follow:
            return True

    def send(self, message, timeout=None):
        if message.arbitration_id == 0x150 and bytes(message.data) == b'\x01'+bytes(7):
            send_stop()
        else:
            self.send_batch([(message.arbitration_id, bytes(message.data))])

    def shutdown(self):
        if self.receiver is not None:
            with get_link().lock:
                get_link().receivers.discard(self.receiver)
            self.receiver = None

    def __enter__(self):
        return self

    def __exit__(self, *unused):
        self.shutdown()


def open_bus(*args, **kwargs):
    if kwargs.get('channel') == 'netcan0':
        return RemoteBus()
    import can
    return can.Bus(*args, **kwargs)
