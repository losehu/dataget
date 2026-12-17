"""Bounded WiFi timing metadata. No credentials, control payloads or lease updates."""
import fcntl
import hashlib
import itertools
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
        return Trace(sock, role)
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
        self.buf.close()


def read_trace(path):
    """Return a consistent snapshot of the latest rows, oldest first."""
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
