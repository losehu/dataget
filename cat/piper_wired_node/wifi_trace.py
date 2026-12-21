"""Bounded link timing metadata. No credentials, control payloads or lease updates."""
import fcntl
import hashlib
import itertools
import json
import mmap
import os
from pathlib import Path
import socket
import stat
import struct
import tempfile
import termios
import time


MAGIC = b'PIPERLG1'
HEADER = struct.Struct('<8sII')
# Guard both ends with the same write number so a live read can skip torn rows.
ROW = struct.Struct('<QQQQQQqIhBBQ')
KINDS = ('OTHER', 'HELLO', 'PING', 'PONG', 'TARGET', 'ACK', 'HB', 'FRAMES', 'STATUS',
         'CLAIM', 'CMD', 'STOP', 'LINK_STOP', 'CONTROL_END', 'REJECT_TIME', 'TRIP')
KIND_ID = {name: i for i, name in enumerate(KINDS)}
DIRECTIONS = ('tx', 'rx', 'event')
STAMPS = getattr(socket, 'SO_TIMESTAMPNS', 35)
OVERFLOW = getattr(socket, 'SO_RXQ_OVFL', 40)
CAPACITY = 262144
BASE = Path('/dev/shm')


def trace_dir():
    return BASE / ('piper-wifi-%s' % os.getuid())


def _allocate(folder, role, capacity):
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError('unsafe diagnostic directory')
    name = folder / (role+'.bin')
    length = HEADER.size + capacity * ROW.size
    fd, temp = tempfile.mkstemp(dir=folder)
    try:
        # No sparse mappings: an exhausted tmpfs must not cause SIGBUS later.
        os.posix_fallocate(fd, 0, length)
        buf = mmap.mmap(fd, length)
        HEADER.pack_into(buf, 0, MAGIC, capacity, ROW.size)
        if name.exists():
            os.replace(name, folder/(role+'.previous.bin'))
        os.replace(temp, name)
        return buf
    finally:
        os.close(fd)
        Path(temp).unlink(missing_ok=True)


def attach(sock, role, enabled):
    if not enabled or not isinstance(sock, socket.socket):
        return None
    try:
        trace = Trace(sock, role)
        try:
            trace.notifier = _start_writer(role)
        except Exception as exc:
            print('自动停机快照不可用', type(exc).__name__, flush=True)
        return trace
    except Exception as exc:
        try:
            print('WiFi 时序诊断不可用', type(exc).__name__, flush=True)
        except OSError:
            pass
        return None


class Trace:
    def __init__(self, sock, role, *, directory=None, capacity=CAPACITY):
        if role not in ('host', 'cat'):
            raise ValueError('Invalid endpoint')
        self.notifier = None
        self.socket = sock
        self.buf = _allocate(directory or trace_dir(), role, capacity)
        self.capacity = capacity
        self.numbers = itertools.count(1)
        self.session = self.kernel = self.length = 0
        self.drops = -1
        self.outq = getattr(termios, 'TIOCOUTQ', None)
        for option in (STAMPS, OVERFLOW):
            try:
                sock.setsockopt(socket.SOL_SOCKET, option, 1)
                if option == OVERFLOW:
                    self.drops = 0
            except OSError:
                pass  # Unknown kernel timing/counters stay explicitly unavailable.

    def pair(self, client, boot):
        # Correlate within a negotiated pair only, never store the raw tokens.
        self.session = 0
        if isinstance(client, str) and isinstance(boot, str):
            key = (client + '/' + boot).encode('utf-8', 'replace')
            self.session = int.from_bytes(hashlib.sha256(key).digest()[:8], 'little')

    def recvmsg(self, size, space):
        # Same recvmsg, same checks by wired_common. No second UDP reader.
        data = self.socket.recvmsg(size, max(space, 192))
        self.kernel = 0
        self.length = len(data[0])
        for level, kind, raw in data[1]:
            if level != socket.SOL_SOCKET:
                continue
            if kind == STAMPS and len(raw) >= 16:
                sec, ns = struct.unpack_from('=qq', raw)
                if 0 <= ns < 10**9 and 0 < sec < 10**10:
                    self.kernel = sec*10**9+ns
            elif kind == OVERFLOW and len(raw) >= 4:
                self.drops = struct.unpack_from('=I', raw)[0]
        return data

    def outgoing_bytes(self):
        # Linux UDP socket memory still owned by the kernel, not RF airtime
        # or proof of delivery. No sysfs, subprocesses or polling thread.
        if self.outq is not None:
            try:
                raw = fcntl.ioctl(self.socket, self.outq, b'\0' * 4)
                return struct.unpack('=I', raw)[0]
            except (ValueError, OSError):
                self.outq = None
        return -1

    def write(self, direction, msg=None, size=0, result=0):
        try:
            if isinstance(msg, dict):
                seq, kind = msg.get('seq', 0), msg.get('type', '')
            else:
                seq, kind = 0, msg
            if type(seq) is not int or not 0 <= seq < 2**64:
                seq = 0
            wall = time.time_ns()
            mono = time.monotonic_ns()
            rx = direction == 1
            n = next(self.numbers)
            session = self.session
            counter = self.drops if rx else self.outgoing_bytes() if direction == 0 else -1
            pos = HEADER.size + ((n-1) % self.capacity)*ROW.size
            ROW.pack_into(self.buf, pos, n, session, seq, mono, wall,
                          self.kernel if rx else 0, counter,
                          self.length if rx else size, result, direction, KIND_ID.get(kind, 0), n)
        except Exception:
            # Diagnostics never decide whether a command or heartbeat is valid.
            pass

    def close(self):
        if self.notifier is not None:
            notify(self.notifier, 'close', time.monotonic())
            self.notifier.close()
            self.notifier = None
        self.buf.close()


def read_trace(path):
    """Return a consistent snapshot of the latest rows, oldest first."""
    if str(path).endswith('.json.gz'):
        import gzip
        with gzip.open(path, 'rt') as f:
            report = json.load(f)
        if report.get('version') != 1:
            raise ValueError('Unknown capture format')
        for n, session, seq, mono, wall, kernel, count, size, result, d, k in report['rows']:
            yield dict(n=n, session=session, seq=seq, mono_ns=mono, wall_ns=wall,
                       kernel_ns=kernel, drops=count if d == 1 else -1,
                       outq_bytes=count if d == 0 else -1, size=size, result=result,
                       direction=report['directions'][d], kind=report['kinds'][k])
        return
    with open(path, 'rb') as f:
        header = f.read(HEADER.size)
        if len(header) != HEADER.size:
            raise ValueError('Incomplete trace')
        magic, count, size = HEADER.unpack(header)
        if magic != MAGIC or size != ROW.size or not 1 <= count <= CAPACITY:
            raise ValueError('Invalid trace header')
        data = f.read(count*size + 1)
    if len(data) != count*size:
        raise ValueError('Wrong trace length')
    rows = []
    for i, row in enumerate(ROW.iter_unpack(data)):
        if row[0] and row[0] == row[-1] and (row[0]-1) % count == i:
            rows.append(row)
    rows.sort()
    for n, session, seq, mono, wall, kernel, drops, length, result, direction, kind, _ in rows:
        yield dict(n=n, session=session, seq=seq, mono_ns=mono, wall_ns=wall,
                   kernel_ns=kernel, drops=drops if direction == 1 else -1,
                   outq_bytes=drops if direction == 0 else -1, size=length, result=result,
                   direction=DIRECTIONS[direction], kind=KINDS[kind])


# A separate, low-priority process owns compression and all diagnostic files.
# The safety processes only post a best-effort, nonblocking local datagram.
def notify(channel, event, at, **values):
    if channel is None:
        return
    try:
        body = json.dumps(dict(event=event, mono_ns=int(at*1e9), **values),
                          allow_nan=False, separators=(',', ':')).encode()
        if len(body) <= 2048:
            channel.send(body, socket.MSG_DONTWAIT)
    except Exception:
        pass


def _start_writer(role):
    import subprocess
    import sys
    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    with receiver, open(trace_dir() / (role+'.bin'), 'rb') as ring:
        sender.setblocking(False)
        args = [sys.executable, '-B', str(Path(__file__).resolve()), role,
                str(receiver.fileno()), str(ring.fileno()), str(os.getpid())]
        child = subprocess.Popen(args, pass_fds=(receiver.fileno(), ring.fileno()),
                                 stdin=subprocess.DEVNULL, start_new_session=True)
    # Reap even if the operator closes and reopens the window during capture.
    import threading
    threading.Thread(target=child.wait, name='trace-reaper', daemon=True).start()
    return sender


WINDOW_NS = 10_000_000_000
MAX_REPORTS = 8


def _save(folder, role, ring, events, final):
    import gzip
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError('unsafe incident directory')
    start = min(e['mono_ns'] for e in events) - WINDOW_NS
    end = max(e['mono_ns'] for e in events) + WINDOW_NS
    magic, count, size = HEADER.unpack_from(ring)
    if magic != MAGIC or size != ROW.size or not 0 < count <= CAPACITY:
        raise ValueError('invalid trace')
    # Same consistency guards as read_trace. Do not pin the producer's mmap.
    rows = [r[:-1] for i, r in enumerate(ROW.iter_unpack(ring[HEADER.size:]))
            if r[0] and r[0] == r[-1] and (r[0]-1) % count == i and start <= r[3] <= end]
    rows.sort()
    name = folder / ('%s-%d-%d.json.gz' % (role, os.getpid(), events[0]['mono_ns']))
    fd, temp = tempfile.mkstemp(dir=folder)
    try:
        with os.fdopen(fd, 'wb') as dest, gzip.GzipFile(fileobj=dest, mode='wb', compresslevel=1) as gz:
            data = dict(version=1, role=role, final=final, events=events, start_ns=start, end_ns=end,
                        saved_ns=time.monotonic_ns(), directions=DIRECTIONS, kinds=KINDS,
                        fields='n session seq mono_ns wall_ns kernel_ns drops_or_outq size result direction kind'.split(),
                        rows=rows)
            if role == 'cat':
                from effort_trace import read_effort
                data['joint_current_fields'] = ['mono_s', 'can_id', 'current_raw', 'payload_hex']
                data['joint_current'] = read_effort(trace_dir(), start/1e9, end/1e9)
            gz.write(json.dumps(data, separators=(',', ':')).encode())
        os.replace(temp, name)
        paths = sorted(folder.glob(role+'-*.json.gz'), key=lambda p: p.stat().st_mtime_ns)
        for old in paths[:-MAX_REPORTS]:
            old.unlink(missing_ok=True)
    finally:
        Path(temp).unlink(missing_ok=True)


def _writer(role, receiver, ring, parent, folder):
    # Save immediately in case of restart, then replace after the post-roll.
    # An overlapping stop joins the same bounded capture.
    receiver.settimeout(.25)
    events = []
    def save(final):
        try:
            _save(folder, role, ring, events, final)
        except Exception as error:
            print('保存停机时序失败', type(error).__name__, flush=True)
    while True:
        try:
            event = json.loads(receiver.recv(2048))
        except socket.timeout:
            event = None
        if event and event['event'] != 'close':
            if len(events) < 32:
                events.append(event)
                if len(events) == 1:
                    save(False)
        closing = (event and event['event'] == 'close') or os.getppid() != parent
        due = events and time.monotonic_ns() >= max(e['mono_ns'] for e in events) + WINDOW_NS
        if events and (closing or due):
            save(bool(due))
            events.clear()
        if closing:
            return


if __name__ == '__main__':
    import sys
    _, role, rx, fd, parent = sys.argv
    try:
        if hasattr(os, 'sched_setscheduler'):
            os.sched_setscheduler(0, os.SCHED_OTHER, os.sched_param(0))
        os.nice(10)
    except OSError:
        pass
    with socket.socket(fileno=int(rx)) as channel, mmap.mmap(int(fd), 0, access=mmap.ACCESS_READ) as ring:
        _writer(role, channel, ring, int(parent), Path.home()/'.cache'/'piper-stop-traces')
