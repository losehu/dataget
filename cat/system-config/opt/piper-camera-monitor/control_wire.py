"""Passively timestamp PiPER command and acknowledgement packets at both NICs."""
from collections import deque
import argparse
import ctypes
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import selectors
import signal
import socket
import struct
import time

from monitor import compact, publish, stamp

MAGIC = b'PIPERW1\0'
SO_ATTACH_FILTER = 26
SO_TIMESTAMPNS = 35
SOL_PACKET = 263
PACKET_STATISTICS = 6
PACKET_OUTGOING = 4
ETH_P_ALL = 3
ROOT = Path('/var/log/piper-camera-monitor')
BOOT_ID = Path('/proc/sys/kernel/random/boot_id')
FIELDS = ['interface', 'request_id', 'kind', 'direction', 'mono_ns',
          'application_sent_ns', 'arm_to_cat_offset_ns', 'seq', 'ok',
          'clock_uncertainty_ns', 'udp_payload_bytes']
STOP = False


def stop(*unused):
    global STOP
    STOP = True


class Instruction(ctypes.Structure):
    _fields_ = [('code', ctypes.c_ushort), ('jt', ctypes.c_ubyte),
                ('jf', ctypes.c_ubyte), ('k', ctypes.c_uint)]


class Filter(ctypes.Structure):
    _fields_ = [('length', ctypes.c_ushort), ('instructions', ctypes.POINTER(Instruction))]


def attach_filter(sock, port):
    # Ethernet IPv4/UDP with either local or remote port 45440. The reader then
    # checks the direct IPv4 pair and extracts timing fields from CMD and ACK.
    code = (Instruction * 12)(
        (0x28, 0, 0, 12), (0x15, 0, 9, 0x0800),
        (0x30, 0, 0, 23), (0x15, 0, 7, 17),
        (0xb1, 0, 0, 14), (0x48, 0, 0, 14),
        (0x15, 3, 0, port), (0x48, 0, 0, 16),
        (0x15, 1, 0, port), (0x06, 0, 0, 0),
        (0x06, 0, 0, 16384), (0x06, 0, 0, 0),
    )
    program = Filter(len(code), code)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.setsockopt(sock.fileno(), socket.SOL_SOCKET, SO_ATTACH_FILTER,
                       ctypes.byref(program), ctypes.sizeof(program)):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def ns(value):
    return round(value * 1e9) if type(value) in (int, float) and math.isfinite(value) else None


def decode(frame, outgoing, local, peer, port):
    if len(frame) < 42 or frame[12:14] != b'\x08\x00' or frame[23] != 17:
        return None
    addresses = (frame[26:30], frame[30:34])
    if addresses != ((local, peer) if outgoing else (peer, local)):
        return None
    if frame[20] & 0x3f or frame[21]:  # Exclude fragmented UDP.
        return None
    start = 14 + (frame[14] & 15) * 4
    if start < 34 or len(frame) < start+8:
        return None
    source, destination, length = struct.unpack_from('!3H', frame, start)
    end = start+length
    if port not in (source,destination) or length < 8 or end > len(frame):
        return None
    packet = frame[start+8:end]
    if len(packet) < len(MAGIC)+34 or not packet.startswith(MAGIC):
        return None
    try:
        message = json.loads(packet[len(MAGIC):-32])
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(message, dict):
        return None
    kind, request = message.get('type'), message.get('request')
    if kind not in ('CMD','ACK') or not isinstance(request,str) or len(request)!=32:
        return None
    try:
        token = hashlib.blake2s(bytes.fromhex(request), digest_size=8).hexdigest()
    except ValueError:
        return None
    seq, ok = message.get('seq'), message.get('ok')
    return (token, kind, 'tx' if outgoing else 'rx',
            ns(message.get('sent')), ns(message.get('offset')),
            seq if type(seq) is int else None, ok if type(ok) is bool else None,
            ns(message.get('uncertainty')), len(packet))


def timestamp(ancillary):
    for level, type_, data in ancillary:
        if level == socket.SOL_SOCKET and type_ == SO_TIMESTAMPNS and len(data) >= 16:
            sec, nanos = struct.unpack_from('=qq', data)
            return sec*1_000_000_000+nanos
    return None


def clock_offset():
    before = time.monotonic_ns()
    wall = time.time_ns()
    after = time.monotonic_ns()
    return wall-(before+after)//2


def configured_endpoints(path):
    cfg = json.loads(path.read_text())
    return {
        entry['interface']: (socket.inet_aton(entry['local_ip']),
                             socket.inet_aton(entry['peer_ip']), int(entry['control_port']))
        for profile in cfg.get('listen_profiles') or [{}]
        for entry in [dict(cfg, **profile)]
    }


def bind(interface, port):
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, 0)
    try:
        attach_filter(sock, port)
        sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512<<10)
        sock.bind((interface, ETH_P_ALL))
        sock.setblocking(False)
    except OSError:
        sock.close()
        raise
    return sock


def retain(folder, pattern, max_bytes, age):
    files = []
    for p in folder.glob(pattern):
        s = p.stat()
        files.append((s.st_mtime,s.st_size,p))
    total = sum(x[1] for x in files)
    cutoff = time.time()-age
    for modified,size,p in sorted(files):
        if modified<cutoff or total>max_bytes:
            p.unlink()
            total -= size


class History:
    def __init__(self, folder, role):
        self.folder, self.role = folder, role
        self.rows = []
        self.recent = deque(maxlen=1800)
        self.pending = {}
        self.slow = []
        self.counters = {'records':0,'matched':0,'slow':0,'drops':0,'no_timestamp':0,'saved_incidents':0}
        self.started = time.monotonic()
        self.boot_id = BOOT_ID.read_text().strip()
        self.latest = None

    def add(self, interface, data, when):
        token, kind, direction, *_ = data
        row = [interface, token, kind, direction, when, *data[3:]]
        self.rows.append(row)
        self.recent.append(row)
        self.counters['records'] += 1
        key = (interface,token)
        target = 'tx' if self.role=='arm' else 'rx'
        if kind=='CMD' and direction==target:
            self.pending[key] = when
            return
        first = self.pending.pop(key, None)
        if first is None:
            return
        self.counters['matched'] += 1
        elapsed = (when-first)/1e6
        self.latest = [token,round(elapsed,3),when]
        limit = 8 if self.role=='arm' else 4
        if elapsed>=limit:
            self.slow.append([token,interface,first,when,round(elapsed,3)])
            self.counters['slow'] += 1

    def write(self, prefix, data):
        publish(self.folder/f'{prefix}-{stamp()}.json.gz',
                gzip.compress(compact(data).encode(),compresslevel=1))

    def flush(self, now, interfaces):
        header = dict(schema=2,role=self.role,boot_id=self.boot_id,fields=FIELDS,unit='ns',
                      timestamp='Linux packet tap timestamp converted to local monotonic')
        if self.rows:
            self.write('wire',dict(header,rows=self.rows))
            self.rows.clear()
            retain(self.folder,'wire-*.json.gz',32<<20,3600)
        for incident in self.slow:
            token, interface, start, end, elapsed = incident
            rows = [r for r in self.recent if start-150_000_000<=r[4]<=end+150_000_000]
            self.write('incident',dict(header,incident=incident,rows=rows))
            self.counters['saved_incidents'] += 1
        if self.slow:
            retain(self.folder,'incident-*.json.gz',16<<20,7*86400)
            self.slow.clear()
        cutoff = time.monotonic_ns()-2_000_000_000
        self.pending = {k:t for k,t in self.pending.items() if t>=cutoff}
        publish(self.folder/'health.json',compact(dict(
            mono=now,started=self.started,role=self.role,boot_id=self.boot_id,interfaces=interfaces,
            counters=self.counters,latest_interval=self.latest)).encode())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('role',choices=('arm', 'cat'))
    parser.add_argument('network',type=Path)
    args = parser.parse_args()
    folder = ROOT/'control-wire'
    folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    history = History(folder,args.role)
    sockets = {}
    config_version = None
    wanted = {}
    offset = clock_offset()
    refresh = flush = time.monotonic()
    with selectors.DefaultSelector() as selector:
        try:
            while not STOP:
                now = time.monotonic()
                if now>=refresh:
                    offset = clock_offset()
                    try:
                        version = args.network.stat().st_mtime_ns
                        if version != config_version:
                            wanted = configured_endpoints(args.network)
                            config_version = version
                    except (OSError, KeyError, ValueError) as error:
                        print(f'Waiting for control network configuration: {error}', flush=True)
                    for name, (packet_sock, identity) in tuple(sockets.items()):
                        if interface_index(name) != identity[0] or wanted.get(name) != identity[1]:
                            selector.unregister(packet_sock)
                            packet_sock.close()
                            del sockets[name]
                    for name, endpoint in wanted.items():
                        index = interface_index(name)
                        if name in sockets or index is None:
                            continue
                        try:
                            packet_sock = bind(name, endpoint[2])
                        except OSError as error:
                            print(f'Waiting for control interface {name}: {error}', flush=True)
                            continue
                        selector.register(packet_sock,selectors.EVENT_READ,(name,*endpoint))
                        sockets[name] = (packet_sock, (index, endpoint))
                    refresh = now+1
                for key,_ in selector.select(.1):
                    name,local,peer,port = key.data
                    for _ in range(64):
                        try:
                            packet,controls,flags,source = key.fileobj.recvmsg(16384,128)
                        except BlockingIOError:
                            break
                        if flags:
                            continue
                        data = decode(packet,source[2]==PACKET_OUTGOING,local,peer,port)
                        if data is None:
                            continue
                        when = timestamp(controls)
                        if when is None:
                            history.counters['no_timestamp'] += 1
                            continue
                        history.add(name,data,when-offset)
                if now>=flush:
                    for sock, _ in sockets.values():
                        _,lost = struct.unpack('=II',sock.getsockopt(SOL_PACKET,PACKET_STATISTICS,8))
                        history.counters['drops'] += lost
                    history.flush(now,list(sockets))
                    flush = now+5
        finally:
            for sock, _ in sockets.values():
                sock.close()
            history.flush(time.monotonic(),list(sockets))


def interface_index(name):
    try:
        return socket.if_nametoindex(name)
    except OSError:
        return None


if __name__=='__main__':
    main()
