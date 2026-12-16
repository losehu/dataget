"""Raw time for control age, local monotonic time for data and watchdogs."""
import collections
import errno
import json
import multiprocessing as mp
import queue
import select
import socket
import threading
import time
import uuid

from control_timing import current_cycle, request_realtime
from link_timing import WIRED_TIMING, timing as link_timing
from wired_common import (ClockMap, MAX_CLOCK_UNCERTAINTY,
                          RAW_CLOCK, raw_time, clock_pair, finite_number,
                          CLOCK_RECOVERY_PING_INTERVAL, CLOCK_STABLE_SAMPLES,
                          assert_wired, config, decode, encode, key_bytes,
                          udp_receive, udp_send, udp_socket)

_instance = None
_instance_lock = threading.Lock()


def send_stop():
    """Independent watchdogs use this path without a live client thread or session."""
    cfg = config()
    sock = udp_socket(cfg)
    try:
        packet = encode({'type': 'STOP', 'request': uuid.uuid4().hex}, key_bytes(cfg))
        for _ in range(3):
            udp_send(sock, packet, (cfg['peer_ip'], cfg['control_port']), cfg)
    finally:
        sock.close()


class LinkClock(ClockMap):
    """Fit raw-to-raw only. Keep camera, CAN and HDF5 timestamps monotonic.

    Cat_mono - ARM_mono = raw_offset + Cat(mono-raw) - ARM(mono-raw).
    Refresh the Cat conversion on each valid PONG and sample the ARM side
    locally at use time, including during an NTP frequency adjustment.
    """
    def __init__(self, max_uncertainty=MAX_CLOCK_UNCERTAINTY):
        super().__init__(CLOCK_STABLE_SAMPLES, max_uncertainty)
        self._cat_delta = 0.0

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
        self.clock = LinkClock(timing['clock_uncertainty'])


class Link:
    timing = WIRED_TIMING
    follow_deadline = None

    def __init__(self):
        self.cfg = config()
        assert_wired(self.cfg)
        # A transport switch closes this Link. No disk reads in the control loop.
        self.timing = link_timing(self.cfg.get('connection_profile'))
        self.last_follow_ok = float('-inf')
        self.key = key_bytes(self.cfg)
        self.sock = udp_socket(self.cfg)
        self.peer = (self.cfg['peer_ip'], self.cfg['control_port'])
        self.client = uuid.uuid4().hex
        self.operation = None
        self.boot = None
        self.sequence = 0
        self.remote_sequence = -1
        self.clock = LinkClock(self.timing['clock_uncertainty'])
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
        self.route_checked = time.monotonic()
        self.rtts = collections.deque(maxlen=1000)
        self.last_rpc_rtt_ms = None
        self.route_thread = threading.Thread(target=self.monitor_route, name='Ethernet-route-check', daemon=True)
        self.route_thread.start()
        self.thread = threading.Thread(target=self.run, name='Ethernet-CAN', daemon=True)
        self.thread.start()

    def send(self, kind, *, clock_map=None, **fields):
        timing = current_cycle() if kind == 'CMD' else None
        if timing is not None:
            timing.mark('tx_lock_wait')
        with self.tx_lock:
            if timing is not None:
                timing.mark('tx_lock_acquired')
            self.sequence += 1
            message = {'type': kind, 'client': self.client, 'boot': self.boot,
                       'seq': self.sequence, 'operation': self.operation,
                       **fields}
            sent, raw = clock_pair()
            message.update(clock_domain=RAW_CLOCK, sent=sent, raw_sent=raw)
            estimate = None
            # HELLO/PING can obtain the initial estimate. Timed control cannot.
            if kind not in ('HELLO', 'PING'):
                clock = clock_map or self.clock
                offset, uncertainty, estimate = clock.packet_estimate(raw)
                estimate['clock_domain'] = RAW_CLOCK
                if uncertainty > self.timing['clock_uncertainty']:
                    self.stop_actor('ARM 校时超限：%.2f ms' % (uncertainty * 1000))
                    raise RuntimeError('ARM 校时样本不足或误差超过 %.2f ms，停止保护'
                                       % (self.timing['clock_uncertainty'] * 1000))
                # Existing passive monitors read the original MONOTONIC fields.
                message.update(offset=clock.data_offset(sent, raw, offset),
                               raw_offset=offset, uncertainty=uncertainty)
            packet = encode(message, self.key)
            if timing is not None:
                timing.mark('udp_encoded')
            try:
                udp_send(self.sock, packet, self.peer, self.cfg)
            except OSError as exc:
                # ENOBUFS: nothing was queued. One immediate retry only, with
                # the original timestamp, sequence number and authorization.
                if exc.errno != errno.ENOBUFS:
                    raise
                self.tx_retries += 1
                udp_send(self.sock, packet, self.peer, self.cfg)
            if timing is not None:
                timing.mark('udp_sent')
            return sent, estimate

    def require_ready(self, timeout=3):
        with self.lock:
            if self.clock_recovery is not None and (not self.actor or self.actor[3].is_set()):
                # A resume token is bound to the old claim. Require a completely
                # fresh clock fit before granting the next operation.
                self.clock = LinkClock(self.timing['clock_uncertainty'])
                self.clock_recovery = None
        deadline = time.monotonic()+timeout
        while time.monotonic() < deadline:
            if self.healthy():
                return self.metadata
            time.sleep(.01)
        raise RuntimeError('从臂连接尚未就绪: ' + (self.route_error or self.error or str(self.last_status)))

    def healthy(self):
        now = time.monotonic()
        return (self.metadata is not None and self.clock.uncertainty <= self.timing['clock_uncertainty']
                and now-self.peer_seen.value <= self.timing['peer_timeout'] and self.route_error is None
                and now-self.route_checked <= .6)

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
        if reason != getattr(self, '_last_stop_reason', None):
            self._last_stop_reason = reason
            try:
                print(json.dumps(dict(event='follow_stopped_by_link', reason=reason,
                                      invalid_packets=getattr(self, 'invalid_packets', 0),
                                      tx_retries=getattr(self, 'tx_retries', 0)), ensure_ascii=False), flush=True)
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
            self.pending[request] = (done, result, exchange)
        if timing is not None:
            timing.mark('rpc_pending_registered')
        try:
            sent_at, estimate = self.send(kind, request=request,
                clock_map=recovery.clock if recovery is not None else None, **fields)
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
            self.last_follow_ok = float('-inf')
            self.follow_deadline = None
            self._last_stop_reason = None
            self.actor = (heartbeat, ui_heartbeat, armed, stop, fail)
        try:
            self.rpc('CLAIM')
        except Exception:
            self.actor = None
            raise

    def observe_clock_reply(self, message, arrived):
        recovery = self.clock_recovery
        received = raw_time()
        if recovery is None:
            self.clock.observe_pong(message, received)
        elif message['raw_t0'] >= recovery.started_raw:
            recovery.clock.observe_pong(message, received)

    def run(self):
        request_realtime('ack')
        hello_at = ping_at = heartbeat_at = 0.0
        while not self.closed.is_set():
            now = time.monotonic()
            try:
                if now-hello_at >= .2 and (self.boot is None or now-self.peer_seen.value > self.timing['hello_after']):
                    self.send('HELLO')
                    hello_at = now
                ping_interval = CLOCK_RECOVERY_PING_INTERVAL if self.clock_recovery is not None else .05
                if self.boot and now-ping_at >= ping_interval:
                    self.send('PING')
                    ping_at = now
                if (self.actor and self.healthy() and self.clock_recovery is None
                        and now-heartbeat_at >= .02):
                    with self.lock:
                        if self.actor and self.clock_recovery is None:
                            control, ui, armed, stop = self.actor[:4]
                            self.send('HB', control_age=max(0, now-control.value),
                                      ui_age=max(0, now-ui.value), stop=stop.is_set())
                            heartbeat_at = now
                ready, _, _ = select.select([self.sock], [], [], .001)
                if not ready:
                    continue
                for _ in range(128):
                    try:
                        packet, address = udp_receive(self.sock, self.cfg)
                    except BlockingIOError:
                        break
                    except ValueError:
                        continue
                    if address != self.peer:
                        continue
                    try:
                        message = decode(packet, self.key)
                    except ValueError:
                        # Rejected datagrams must never renew the peer lease.
                        self.invalid_packets += 1
                        continue
                    arrived = time.monotonic()
                    if message['type'] == 'HELLO':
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
                            with self.lock:
                                self.clock = LinkClock(self.timing['clock_uncertainty'])
                                self.clock_recovery = None
                        self.boot = message['boot']
                        self.metadata = message['metadata']
                    if message.get('boot') != self.boot or message['seq'] <= self.remote_sequence:
                        continue
                    if self.peer_seen.value and arrived-self.peer_seen.value > self.timing['peer_timeout']:
                        self.stop_actor('%.1f ms 未收到 LubanCat 报文' % ((arrived-self.peer_seen.value)*1000))
                        with self.lock:
                            self.clock = LinkClock(self.timing['clock_uncertainty'])
                            self.clock_recovery = None
                    self.remote_sequence = message['seq']
                    self.peer_seen.value = arrived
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
                            pending = self.pending.get(message.get('request'))
                            if pending:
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
                                                timestamp=time.time()-(time.monotonic()-stamp))
                            with self.lock:
                                for receiver in tuple(self.receivers):
                                    try:
                                        receiver.put_nowait(frame)
                                    except queue.Full:
                                        receiver.get_nowait()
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
        with self.lock:
            for done, result, _ in self.pending.values():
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
            _instance = Link()
        return _instance


class RemoteBus:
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
