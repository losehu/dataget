"""Decide how fast recordings may move while the arm is following.

The archiver sends small ICMP echoes with the control traffic's priority. The rate
drops to zero as soon as the round trip grows, and climbs back slowly. The LubanCat
only sends during following while fresh `pace` messages arrive, so a dead or blocked
archiver, a lost link or an older LubanCat all mean "paused", as before.
"""
from collections import deque
import json
import socket
import struct
import threading
import time

import follow_gate

SETTLE_S = 60.                  # homing holds the same lock: let it finish first
PROBE_S = .05
LOST_MS = 150.
SOFT_MS, SOFT_COUNT = 10., 3    # clock sync needs round trips well below ~16 ms
HARD_MS = 25.
HOLD_S = 2.
START, FLOOR, RAMP = 1e6, .5e6, .5e6
SO_TIMESTAMPNS = 35


class Policy:
    """Rate in bytes/s from recent round trips. No I/O, so it can be tested alone."""

    def __init__(self, limit):
        self.limit = limit
        self.reset()

    def reset(self):
        self.samples = deque()
        self.value, self.next = 0., min(START, self.limit)
        self.hold = self.last = 0.
        self.backoffs = 0

    def add(self, now, ms):
        """ms is None for a probe that was not answered in time."""
        self.samples.append((now, ms))

    def rate(self, now):
        while self.samples and now - self.samples[0][0] > 1:
            self.samples.popleft()
        values = [ms for _, ms in self.samples]
        bad = (any(ms is None or ms > HARD_MS for ms in values)
               or sum(ms > SOFT_MS for ms in values if ms is not None) >= SOFT_COUNT)
        if bad:
            if self.value:
                self.next = min(self.limit, max(FLOOR, self.value / 2))
                self.backoffs += 1
            self.value, self.hold = 0., now + HOLD_S
        elif len(values) < 10 or now < self.hold:
            self.value = 0.
        elif not self.value:
            self.value = self.next
        else:
            self.value = min(self.limit, self.value + RAMP * (now - self.last))
        self.last = now
        return self.value


class Probe:
    """Unprivileged ICMP echo. Kernel receive stamps keep our own low priority out of it."""

    def __init__(self, peer, local):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP)
        try:
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
            except OSError:
                pass
            self.sock.bind((local, 0))
            self.sock.connect((peer, 0))
            self.sock.setblocking(False)
        except BaseException:
            self.sock.close()
            raise
        self.seq = 0
        self.waiting = {}

    def send(self):
        self.seq = (self.seq + 1) & 0xffff
        self.waiting[self.seq] = time.time_ns()
        try:
            self.sock.send(struct.pack('!BBHHH', 8, 0, 0, 0, self.seq) + bytes(56))
        except OSError:
            pass                # counted as lost when it times out

    def collect(self):
        done = []
        while True:
            try:
                data, extra, _, _ = self.sock.recvmsg(256, 128)
            except OSError:
                break
            now = time.time_ns()
            for level, kind, value in extra:
                if level == socket.SOL_SOCKET and kind == SO_TIMESTAMPNS and len(value) == 16:
                    sec, ns = struct.unpack('=qq', value)
                    now = sec * 10**9 + ns
            if len(data) < 8 or data[0] != 0:
                continue
            sent = self.waiting.pop(struct.unpack('!H', data[6:8])[0], None)
            if sent is not None:
                ms = (now - sent) / 1e6
                done.append(ms if 0 <= ms <= LOST_MS else None)
        limit = time.time_ns() - LOST_MS * 1e6
        for seq in [k for k, sent in self.waiting.items() if sent < limit]:
            del self.waiting[seq]
            done.append(None)
        return done

    def close(self):
        self.sock.close()


class Guard(threading.Thread):
    """Runs beside the transfer loop. `rate` is 0 whenever moving data is not allowed."""

    def __init__(self, probe, limit, send):
        super().__init__(name='follow-pace', daemon=True)
        self.probe, self.send = probe, send
        self.policy = Policy(limit)
        self.rate = 0.
        self.sending = False
        self.events = deque(maxlen=64)
        self.closed = threading.Event()

    def run(self):
        held = None
        told, told_at, backoffs = 0., 0., 0
        try:
            while not self.closed.wait(PROBE_S):
                now = time.monotonic()
                if not follow_gate.active():
                    if held is not None:
                        self.policy.reset()
                        self.probe.waiting.clear()
                        backoffs = 0
                    held, self.rate = None, 0.
                    continue
                held = now if held is None else held
                if now - held < SETTLE_S - 2:
                    continue
                for ms in self.probe.collect():
                    self.policy.add(now, ms)
                self.probe.send()
                seen = [ms for _, ms in self.policy.samples]
                rate = self.policy.rate(now)
                self.rate = rate if now - held >= SETTLE_S else 0.
                if self.policy.backoffs != backoffs:
                    backoffs = self.policy.backoffs
                    self.events.append(dict(event='follow_backoff', count=backoffs, next=self.policy.next,
                                            lost=seen.count(None),
                                            max_ms=max((x for x in seen if x is not None), default=None)))
                if self.sending and (self.rate or told) and (
                        now - told_at >= .1 or bool(self.rate) != bool(told)):
                    self.send(json.dumps(dict(op='pace', rate=self.rate)).encode() + b'\n')
                    told, told_at = self.rate, now
        except (OSError, ValueError) as error:       # the ssh session is gone
            if not self.closed.is_set():
                self.events.append(dict(event='follow_pace_stopped', error=str(error)))
        finally:
            self.rate = 0.
            self.probe.close()

    def close(self):
        self.closed.set()
        self.rate = 0.
        if self.ident is not None and self is not threading.current_thread():
            self.join(1)
