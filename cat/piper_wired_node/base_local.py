#!/usr/bin/env python3
"""Read the restricted X1W joystick feed directly on Cat. No robot or CAN API.

Data is always the normalized operator input (x, y, yaw), without conversion.
Like arm/base_feed.py the CSV contains the source monotonic clock. Translate
using a 20 s minimum-delay window. A sample must also have *arrived* on Cat by
the action timestamp. SSH backlog cannot retroactively fill a gap in a demo.
"""
import argparse
from collections import deque, namedtuple
import fcntl
import json
import math
import mmap
import os
from pathlib import Path
import select
import signal
import stat
import struct
import subprocess
import threading
import time
import zlib


DEFAULT_RING = '/dev/shm/piper-x1w-%d.ring' % os.getuid()
CAPACITY = 8192                  # ~164 seconds at 50 Hz
FIRST_SAMPLE_TIMEOUT = 65.      # ROS discovery and X1W private SDK can take >35 s.
STREAM_TIMEOUT = 5.
MAX_AGE = .300
STALE_NAN = 1.0
BATTERY_MAX_AGE = 60.
LIMIT = 1.5                      # Same input validation as ARM base_feed.py.
NAN = float('nan')
MISSING = ((NAN, NAN, NAN), NAN)
STATES = ('offline', 'warming', 'invalid', 'live')
MAGIC = b'X1WCAT01'
HEAD = struct.Struct('<8sQQ')    # version, latest committed row, writer pid
ROW = struct.Struct('<QdddfffIffffQQQ')
CRC = struct.Struct('<I')
SLOT = 128
SIZE = (CAPACITY + 1) * SLOT
Row = namedtuple('Row', 'seq received source mapped x y yaw flag hz latency_max '
                         'arrival_gap_max source_gap_max lines rejected restarts')


def _publish(buf, offset, body):
    # Two independent processes on arm64. Don't rely on Python's GIL for
    # ordering. Guard each row AND the published cursor against torn reads.
    buf[offset:offset+len(body)+CRC.size] = body + CRC.pack(zlib.crc32(body))


def _read(buf, offset, fmt):
    for _ in range(3):
        blob = buf[offset:offset+fmt.size+CRC.size]
        body = blob[:fmt.size]
        if zlib.crc32(body) == CRC.unpack_from(blob, fmt.size)[0]:
            return fmt.unpack(body)
    raise ValueError('incomplete joystick record')


def _safe_file(fd):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        raise PermissionError('unsafe joystick ring')
    return info


class Writer:
    def __init__(self, path=DEFAULT_RING):
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CREAT, 0o600)
        try:
            info = _safe_file(fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if info.st_size not in (0, SIZE):
                raise ValueError('wrong joystick ring size')
            if hasattr(os, 'posix_fallocate'):
                os.posix_fallocate(fd, 0, SIZE)
            else:  # offline tests on macOS
                os.ftruncate(fd, SIZE)
            self.buf = mmap.mmap(fd, SIZE)
            self.fd = fd
        except BaseException:
            os.close(fd)
            raise
        self.path = path
        self.seq = 0
        self.pid = os.getpid()
        self.lines = self.rejected = self.restarts = 0
        self.clock = deque(maxlen=4096)
        self.recent = deque(maxlen=200)
        self.last = None
        self._event('offline', time.monotonic())

    def _emit(self, state, arrived, source=NAN, mapped=NAN, u=MISSING[0]):
        self.seq += 1
        q = self.recent
        hz = latency = arrival_gap = source_gap = 0.
        if q:
            span = q[-1][0] - q[0][0]
            hz = (len(q) - 1) / span if span > 0 else 0.
            latency, arrival_gap, source_gap = (max(col) for col in list(zip(*q))[1:])
        body = ROW.pack(self.seq, arrived, source, mapped, *u, STATES.index(state),
                        hz, latency, arrival_gap, source_gap, self.lines, self.rejected, self.restarts)
        _publish(self.buf, (1 + (self.seq - 1) % CAPACITY) * SLOT, body)
        _publish(self.buf, 0, HEAD.pack(MAGIC, self.seq, self.pid))

    def _event(self, state, stamp):
        self.last = None
        self.clock.clear()
        self.recent.clear()
        self._emit(state, stamp)

    def offline(self):
        self.restarts += 1
        self._event('offline', time.monotonic())

    def accept(self, line, arrived):
        try:
            source, x, y, yaw = (float(v) for v in line.strip().split(b','))
            if (not 0 < source < 1e11 or
                    not all(math.isfinite(v) and abs(v) <= LIMIT for v in (x, y, yaw))
                    or (self.last and source <= self.last[1])
                    or (self.clock and source + self.clock[0][1] > arrived + .25)):
                raise ValueError('invalid joystick line')
        except (ValueError, OverflowError):
            self.rejected += 1
            # Never keep using the preceding value across a malformed sample
            # or interpret a backwards timestamp as new operator input.
            self._event('invalid', arrived)
            return False

        # Sliding minimum of arrival - source, as in ARM base_feed.ClockMap.
        while self.clock and arrived - self.clock[0][0] > 20.:
            self.clock.popleft()
        delta = arrived - source
        while self.clock and self.clock[-1][1] >= delta:
            self.clock.pop()
        self.clock.append((arrived, delta))
        mapped = min(arrived, source + self.clock[0][1])
        previous = self.last or (arrived, source)
        self.last = (arrived, source)
        self.lines += 1
        self.recent.append((arrived, arrived - mapped, arrived - previous[0], source - previous[1]))
        while self.recent and arrived - self.recent[0][0] > 2.:
            self.recent.popleft()
        # Initial buffered SSH lines do not establish freshness. Reacquire after
        # a reconnect or malformed input, with multiple distinct arrival times.
        if len(self.recent) < 3 or arrived - self.recent[0][0] < .025:
            self._emit('warming', arrived)
        else:
            self._emit('live', arrived, source, mapped, (x, y, yaw))
        return True

    def battery(self, line, arrived):
        """'battery,<source time>,<percent>': kept beside the ring, not a joystick sample."""
        try:
            percent = float(line.split(b',')[2])
            if not 0 <= percent <= 100:
                return
            temporary = '%s.battery.%d' % (self.path, self.pid)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w') as out:
                json.dump(dict(percent=percent, t=arrived), out)
            os.replace(temporary, '%s.battery' % self.path)
        except (ValueError, IndexError, OSError):
            pass

    def close(self):
        if self.fd is not None:
            self._event('offline', time.monotonic())
            self.buf.close()
            os.close(self.fd)
            self.fd = None


class Reader:
    """Passive, bounded reader. A missing writer must never block the recorder."""

    def __init__(self, path=DEFAULT_RING):
        self.path = path
        self._mapping = None

    def close(self):
        self._mapping = None

    def battery(self, now=None):
        """Percent and age in seconds, (None, None) without a recent value."""
        now = time.monotonic() if now is None else now
        try:
            fd = os.open('%s.battery' % self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as source:
                _safe_file(source.fileno())
                saved = json.loads(source.read(256))
            percent, age = float(saved['percent']), now - saved['t']
            if 0 <= percent <= 100 and 0 <= age <= BATTERY_MAX_AGE:
                return percent, round(age, 1)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None, None

    def _snapshot(self):
        try:
            info = os.lstat(self.path)
            if not stat.S_ISREG(info.st_mode) or info.st_size != SIZE:
                return None
            key = (info.st_dev, info.st_ino)
            cached = self._mapping
            if cached is None or cached[0] != key:
                fd = os.open(self.path, os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK)
                try:
                    actual = _safe_file(fd)
                    if actual.st_size != SIZE or key != (actual.st_dev, actual.st_ino):
                        return None
                    cached = (key, mmap.mmap(fd, SIZE, access=mmap.ACCESS_READ))
                    self._mapping = cached
                finally:
                    os.close(fd)
            buf = cached[1]
            magic, high, pid = _read(buf, 0, HEAD)
            if magic != MAGIC or not high or not pid:
                return None
            # Signal zero only checks liveness. A crashed service cannot publish
            # the offline barrier, so don't serve a last live row from it.
            os.kill(pid, 0)
            return buf, high, pid
        except (ValueError, OSError, OverflowError, struct.error):
            return None

    @staticmethod
    def _at(snap, stamp):
        if not snap or not math.isfinite(stamp):
            return None
        buf, high, _ = snap
        low = max(1, high - CAPACITY + 1)
        found = None
        try:
            while low <= high:
                mid = (low + high) // 2
                row = Row(*_read(buf, (1 + (mid - 1) % CAPACITY) * SLOT, ROW))
                if row.seq != mid or row.flag >= len(STATES):
                    return None  # Wrapped during lookup. Don't cross an unknown boundary.
                if row.received <= stamp:
                    found = row
                    low = mid + 1
                else:
                    high = mid - 1
        except (ValueError, struct.error):
            return None
        return found

    def samples(self, stamps):
        snap = self._snapshot()
        result = []
        for stamp in stamps:
            r = self._at(snap, stamp)
            if r and STATES[r.flag] == 'live' and 0 <= stamp - r.mapped <= STALE_NAN:
                result.append(((r.x, r.y, r.yaw), r.mapped))
            else:
                result.append(MISSING)
        return result

    def sample(self, stamp):
        return self.samples((stamp,))[0]

    def status(self, now=None, max_age=MAX_AGE):
        now = time.monotonic() if now is None else now
        snap = self._snapshot()
        r = self._at(snap, now)
        state = STATES[r.flag] if r else 'offline'
        age = None
        if state == 'live':
            age = now - r.mapped
            limit = min(MAX_AGE, max_age)
            if not now - limit <= r.mapped <= now:
                state = 'stale'
        def ms(seconds):
            return None if seconds is None else round(seconds * 1000., 3)
        return dict(state=state, fresh=state == 'live', age_ms=ms(age),
                    u=[r.x, r.y, r.yaw] if state == 'live' else None,
                    source_monotonic=r.source if age is not None else None,
                    hz=round(r.hz, 2) if r else 0., expected_hz=50.,
                    latency_ms=ms(r.received - r.mapped) if age is not None else None,
                    latency_max_ms=ms(r.latency_max) if r else None,
                    arrival_gap_max_ms=ms(r.arrival_gap_max) if r else None,
                    source_gap_max_ms=ms(r.source_gap_max) if r else None,
                    lines=r.lines if r else 0, rejected=r.rejected if r else 0,
                    restarts=r.restarts if r else 0)

    def fresh(self, now=None, max_age=MAX_AGE):
        info = self.status(now, max_age)
        return info['fresh'], None if info['age_ms'] is None else info['age_ms'] / 1000.


def pump(writer, command, stop):
    """Bound parser memory and heartbeat writes even if SSH stalls or goes silent."""
    p = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, bufsize=0)
    try:
        os.set_blocking(p.stdin.fileno(), False)
        beat = time.monotonic()
        expiry = beat + FIRST_SAMPLE_TIMEOUT
        tail = b''
        while not stop.is_set():
            now = time.monotonic()
            if now >= expiry:
                break
            if now >= beat:
                # The remote read-only program requires a heartbeat on stdin.
                # B: this side understands battery lines. Older scripts ignore it.
                os.write(p.stdin.fileno(), b'B\n')
                beat = now + 2.
            if not select.select([p.stdout], [], [], .2)[0]:
                continue
            data = os.read(p.stdout.fileno(), 4096)
            arrived = time.monotonic()
            if not data:
                break
            lines = (tail + data).split(b'\n')
            tail = lines.pop()
            if len(tail) > 256:
                break
            for line in lines:
                if len(line) > 256:
                    return
                if line.startswith(b'battery,'):
                    writer.battery(line, arrived)
                elif writer.accept(line, arrived):
                    expiry = arrived + STREAM_TIMEOUT
    finally:
        writer.offline()
        p.stdin.close()
        p.stdout.close()
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=2.)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ssh-config', type=Path, required=True)
    parser.add_argument('--ring', default=DEFAULT_RING)
    args = parser.parse_args()
    command = ['/usr/bin/ssh', '-F', str(args.ssh_config), '-T', 'x1w-ipc-feed']
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    writer = Writer(args.ring)
    try:
        while not stop.is_set():
            try:
                pump(writer, command, stop)
            except OSError as exc:
                print('X1W 本地采集连接中断', type(exc).__name__, flush=True)
            stop.wait(1.)
    finally:
        writer.close()


if __name__ == '__main__':
    main()
