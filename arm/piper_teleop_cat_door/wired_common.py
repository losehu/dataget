"""Authenticated direct transport and small, independently testable safety rules."""
import base64
import hashlib
import hmac
import json
import math
from pathlib import Path
import socket
import struct
import subprocess
import time
from wired_route import check_ipv4_route

MAGIC = b'PIPERW1\0'
CAN_FRAME = struct.Struct('=IB3x8s')
STOP_FRAME = (0x150, b'\x01' + bytes(7))
MIT_MODE_BYTES = bytes([1, 6, 0, 0xAD, 0, 0, 0, 0])  # CAN ctrl, MOVE M (V3: 0x06), MIT
MIT_IDS = list(range(0x15A, 0x160))
LEGACY_GRIPPER_LIMIT = 500
GRIPPER_PROTOCOL_MAX = 5000  # PiPER V3, units of 0.001 N·m


def mit_frame_ok(data):
    """JointMitCtrl payload (piper_sdk V3 layout): gains/torque inside the bridge limits."""
    b = data
    pos = ((b[0] << 8) | b[1]) * 25.0 / 65535 - 12.5
    kp = (((b[3] & 0xF) << 8) | b[4]) * 500.0 / 4095
    kd = ((b[5] << 4) | (b[6] >> 4)) * 10.0 / 4095 - 5.0
    torque = (((b[6] & 0xF) << 8) | b[7]) * 32.0 / 4095 - 16.0
    return abs(pos) <= 6.2832 and kp <= 300.0 and -0.01 <= kd <= 5.0 and abs(torque) <= 8.0
ROOT = Path(__file__).resolve().parent.parent / 'piper_teleop_cat'  # door copy: share network.json/link.key with original


def config():
    return json.loads((ROOT / 'network.json').read_text())


def key_bytes(cfg):
    key = (ROOT / cfg.get('key_file', 'link.key')).read_bytes()
    if len(key) != 32:
        raise RuntimeError('Invalid link key')
    return key


# Preserve every bus timestamp as a binary64 value. 36 rows fit within
# a normal MTU including the authenticated JSON envelope and base64.
FRAME_ROW = struct.Struct('!HB8sd')
FRAME_BATCH = 36


def pack_feedback(rows):
    return base64.b64encode(b''.join(
        FRAME_ROW.pack(cid, len(data)//2, bytes.fromhex(data), stamp)
        for cid, data, stamp in rows)).decode('ascii')


def unpack_feedback(payload):
    if not isinstance(payload, str) or len(payload) > FRAME_BATCH * FRAME_ROW.size * 4 // 3:
        raise ValueError('Invalid feedback size')
    data = base64.b64decode(payload, validate=True)
    if not data or len(data) % FRAME_ROW.size:
        raise ValueError('Truncated feedback')
    rows = []
    for cid, length, raw, stamp in FRAME_ROW.iter_unpack(data):
        if length > 8 or cid > 0x7ff or not math.isfinite(stamp):
            raise ValueError('Invalid feedback')
        rows.append([cid, raw[:length].hex(), stamp])
    return rows


def encode(message, key):
    body = json.dumps(message, separators=(',', ':'), allow_nan=False).encode()
    return MAGIC + body + hmac.digest(key, MAGIC + body, 'sha256')


def decode(packet, key):
    if not 42 <= len(packet) <= 16384 or not packet.startswith(MAGIC):
        raise ValueError('Invalid packet')
    body, signature = packet[:-32], packet[-32:]
    if not hmac.compare_digest(hmac.digest(key, body, 'sha256'), signature):
        raise ValueError('Invalid authentication')
    result = json.loads(body[len(MAGIC):])
    if not isinstance(result, dict):
        raise ValueError('Invalid message')
    return result


def assert_wired(cfg):
    """Only the selected WiFi profile may use a wireless interface."""
    interface = cfg['interface']
    net = Path('/sys/class/net') / interface
    wireless = (net / 'wireless').exists() or (net / 'phy80211').exists()
    if wireless != (cfg.get('connection_profile') == 'wifi'):
        raise RuntimeError('所选连接方式与网口类型不符: ' + interface)
    if wireless and (cfg.get('transport_role') not in ('arm', 'nvidia') or not cfg.get('paired_profiles')):
        raise RuntimeError('WiFi 接口尚未配对')
    if (net / 'carrier').read_text().strip() != '1':
        raise RuntimeError('所选连接未接通: ' + interface)
    from transport_profiles import validate_arm_device
    validate_arm_device(cfg)
    check_ipv4_route(cfg)


def can_socket(channel):
    sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
    sock.setsockopt(socket.SOL_SOCKET, 35, 1)  # Linux SO_TIMESTAMPNS, kernel RX time.
    sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_ERR_FILTER, struct.pack('=I', 0x1fffffff))
    sock.bind((channel,))
    sock.setblocking(False)
    return sock


def udp_socket(cfg, port=0):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
    sock.setsockopt(socket.IPPROTO_IP, 8, 1)  # Linux IP_PKTINFO.
    tos = 0xC0 if cfg.get('connection_profile') == 'wifi' else 0xB8
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, tos)
    sock.bind((cfg['local_ip'], port))
    sock.setblocking(False)
    return sock


def endpoint_socket(port):
    """One CAN owner, explicitly paired interfaces; ingress checked per datagram."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
    sock.setsockopt(socket.IPPROTO_IP, 8, 1)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
    sock.bind(('0.0.0.0', port))
    sock.setblocking(False)
    return sock


def receive_endpoint(sock, profiles):
    data, ancillary, flags, address = sock.recvmsg(16384, 128)
    if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
        raise ValueError('Truncated packet')
    for level, kind, value in ancillary:
        if level != socket.IPPROTO_IP or kind != 8 or len(value) < 12:
            continue
        index, local, destination = struct.unpack('=I4s4s', value[:12])
        for cfg in profiles:
            if address[0] != cfg['peer_ip'] or destination != socket.inet_aton(cfg['local_ip']):
                continue
            try:
                expected = socket.if_nametoindex(cfg['interface'])
            except OSError:
                continue
            if index == expected:
                return data, address, cfg
    raise ValueError('Packet not on an allowlisted direct transport')


def udp_send(sock, data, address, cfg, tos=None):
    info = struct.pack('=I4s4s', socket.if_nametoindex(cfg['interface']),
                       socket.inet_aton(cfg['local_ip']), bytes(4))
    ancillary = [(socket.IPPROTO_IP, 8, info)]
    if tos is not None:
        ancillary.append((socket.IPPROTO_IP, socket.IP_TOS, struct.pack('=i', tos)))
    sock.sendmsg([data], ancillary, 0, address)


def udp_receive(sock, cfg):
    data, ancillary, flags, address = sock.recvmsg(16384, 128)
    expected = socket.if_nametoindex(cfg['interface'])
    if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or address[0] != cfg['peer_ip']:
        raise ValueError('Unexpected peer or truncated packet')
    if not any(level == socket.IPPROTO_IP and kind == 8 and len(value) >= 4
               and struct.unpack('=I', value[:4])[0] == expected
               for level, kind, value in ancillary):
        raise ValueError('Packet did not arrive through the selected interface')
    return data, address


def send_can(sock, frames):
    # Nonblocking writes prevent a blocked USB/CAN driver from holding the guard lock.
    for cid, data in frames:
        if len(data) != 8:
            raise ValueError('CAN command must contain 8 bytes')
        sock.send(CAN_FRAME.pack(cid, 8, data))


def damping_stop(sock):
    """Official latched damped emergency stop; never DisableArm or reset."""
    send_can(sock, [STOP_FRAME] * 3)


def checked_gripper_effort(value):
    if type(value) is not int or not 0 <= value <= GRIPPER_PROTOCOL_MAX:
        raise ValueError('夹爪扭矩指令必须为 0 到 5000 的整数，单位为 0.001 N·m')
    return value


def validate_frames(frames, *, gripper_limit=LEGACY_GRIPPER_LIMIT):
    if not 1 <= len(frames) <= 7:   # 7 = six JointMitCtrl + gripper
        raise ValueError('Invalid batch length')
    decoded = []
    for cid, text in frames:
        if not isinstance(cid, int) or not isinstance(text, str):
            raise ValueError('Invalid frame type')
        data = bytes.fromhex(text)
        if len(data) != 8:
            raise ValueError('Invalid CAN length')
        valid = False
        if cid == 0x150:
            valid = data in [b'\x01' + bytes(7), b'\x02' + bytes(7)]
        elif cid == 0x151:
            valid = ((data[0:2] == b'\x01\x01' and 0 < data[2] <= 100
                      and data[3] in (0, 0xAD) and not any(data[4:])) or data == MIT_MODE_BYTES)
        elif 0x15A <= cid <= 0x15F:
            valid = mit_frame_ok(data)
        elif cid in (0x155, 0x156, 0x157):
            valid = all(abs(v) <= 360000 for v in struct.unpack('>ii', data))
        elif cid == 0x159:
            width, effort, enabled, zero = struct.unpack('>iHBB', data)
            valid = (0 <= width <= 100000 and 0 <= effort <= checked_gripper_effort(gripper_limit)
                     and enabled == 1 and zero == 0)
        elif cid == 0x470:
            valid = data == b'\xfc' + bytes(7)
        elif cid == 0x471:
            valid = data == b'\x07\x02' + bytes(6)
        elif cid == 0x4AF:
            valid = data == b'\x01' + bytes(7)
        if not valid:
            raise ValueError('Disallowed CAN command: ' + hex(cid))
        decoded.append((cid, data))
    if any(cid in (0x155, 0x156, 0x157) for cid, _ in decoded):
        if [cid for cid, _ in decoded] not in [[0x155, 0x156, 0x157],
                                               [0x155, 0x156, 0x157, 0x159]]:
            raise ValueError('Joint targets require a complete atomic batch')
    if any(0x15A <= cid <= 0x15F for cid, _ in decoded):
        if [cid for cid, _ in decoded] not in [MIT_IDS, MIT_IDS + [0x159]]:
            raise ValueError('MIT targets require a complete atomic batch')
    return decoded


MAX_CLOCK_UNCERTAINTY = .0025
CLOCK_SAMPLE_TTL = 1.0
# A longer TTL never loosens the command gate: each sample's bound still grows
# by CLOCK_RELATIVE_DRIFT and the packet uncertainty stays capped by the
# route's clock_uncertainty. Past the cap, drift and not TTL ends the sample.
CLOCK_SAMPLE_TTL_MAX = 10.0
CLOCK_MAX_SAMPLES = 128
CLOCK_RELATIVE_DRIFT = .0015  # seconds per second, budgeted for both hosts
CLOCK_MEASUREMENT_MARGIN = .0001
CLOCK_FUTURE_MARGIN = .001
CLOCK_RECOVERY_OVERRUN = .001
CLOCK_RECOVERY_WINDOW = .070
CLOCK_RECOVERY_MIN_WINDOW = .030
CLOCK_RECOVERY_COOLDOWN = 1.0
CLOCK_RECOVERY_PING_INTERVAL = .008
CLOCK_STABLE_SAMPLES = 3
RAW_CLOCK = 'raw_v1'


def raw_time():
    """Cross-host control age must be independent of kernel clock discipline."""
    return time.clock_gettime(time.CLOCK_MONOTONIC_RAW)


def clock_pair():
    """Contemporaneous (local monotonic, raw) for conversion at the data boundary."""
    for _ in range(3):
        before = raw_time()
        mono = time.monotonic()
        after = raw_time()
        if 0 <= after - before <= CLOCK_MEASUREMENT_MARGIN:
            return mono, (before + after) / 2
    raise ValueError('本机时钟配对采样被延迟')


def finite_number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def age_rejection(now, sent, offset, uncertainty, limit=.025, max_uncertainty=MAX_CLOCK_UNCERTAINTY):
    """Preserve the command gate and distinguish the reason for a rejection."""
    if not all(map(finite_number, (now, sent, offset, uncertainty))):
        return '指令时间字段无效'
    age = now - (sent + offset)
    if not math.isfinite(age) or uncertainty < 0:
        return '指令时间字段无效'
    if uncertainty > max_uncertainty:
        return '校时不确定度超限（%.2f ms，上限 %.2f ms）' % (uncertainty*1000, max_uncertainty*1000)
    if age < -uncertainty - CLOCK_FUTURE_MARGIN:
        return '指令时间戳超前（计算年龄 %.2f ms，校时不确定度 %.2f ms）' % (age*1000, uncertainty*1000)
    if age > limit:
        return '指令已过期（计算年龄 %.2f ms，上限 %.2f ms）' % (age*1000, limit*1000)
    return None


def valid_age(now, sent, offset, uncertainty, limit=.025, max_uncertainty=MAX_CLOCK_UNCERTAINTY):
    return age_rejection(now, sent, offset, uncertainty, limit, max_uncertainty) is None


def mild_future_error(now, sent, offset, uncertainty, max_uncertainty=MAX_CLOCK_UNCERTAINTY):
    """Classify only the narrow band just outside the usual future limit."""
    if not all(map(finite_number, (now, sent, offset, uncertainty))):
        return False
    if not 0 <= uncertainty <= max_uncertainty:
        return False
    age = now - (sent + offset)
    limit = -uncertainty - CLOCK_FUTURE_MARGIN
    return limit - CLOCK_RECOVERY_OVERRUN <= age < limit


class ClockMap:
    def __init__(self, stable_samples=1, max_uncertainty=MAX_CLOCK_UNCERTAINTY,
                 sample_ttl=CLOCK_SAMPLE_TTL):
        if not finite_number(sample_ttl) or not 0 < sample_ttl <= CLOCK_SAMPLE_TTL_MAX:
            raise ValueError('校时样本有效期无效')
        self.sample_ttl = sample_ttl
        self.max_uncertainty = max_uncertainty
        self.samples = []
        self.stable_samples = stable_samples
        # Publish one immutable sample for the concurrent send and receive paths.
        self._sample = (0.0, float('inf'), 0.0)  # arrival, RTT, remote minus local

    def observe(self, t0, t1, t2, t3):
        """Return True only after publishing a consistent offset estimate."""
        if not all(map(finite_number, (t0, t1, t2, t3))) or t0 > t3 or t1 > t2:
            return
        rtt = (t3 - t0) - (t2 - t1)
        if not 0 <= rtt <= .1:
            return
        offset = ((t1 - t0) + (t2 - t3)) / 2
        if not math.isfinite(offset):
            return
        if self.samples and t3 <= self.samples[-1][0]:
            return
        self.samples = [x for x in self.samples if 0 <= t3-x[0] < self.sample_ttl]
        self.samples.append((t3, rtt, offset))
        del self.samples[:-CLOCK_MAX_SAMPLES]
        candidates = self.samples
        if self.stable_samples > 1:
            candidates = [sample for sample in self.samples
                          if self.bound(sample, t3) <= self.max_uncertainty][-self.stable_samples:]
            if len(candidates) < self.stable_samples:
                return
            lower = max(sample[2] - self.bound(sample, t3) for sample in candidates)
            upper = min(sample[2] + self.bound(sample, t3) for sample in candidates)
            if lower > upper:
                # Correct bounds always overlap. Disjoint ones mean the drift
                # budget or a timestamp failed, so the published estimate is
                # suspect too. Fail closed until a consistent group arrives.
                self._sample = (0.0, float('inf'), 0.0)
                return
        self._sample = min(candidates, key=lambda sample: (
            self.bound(sample, t3), -sample[0]))
        return True

    def bound(self, sample, now):
        arrival, rtt, _ = sample
        age = max(0, now - arrival)
        if age >= self.sample_ttl:
            return float('inf')
        return rtt/2 + age*CLOCK_RELATIVE_DRIFT + CLOCK_MEASUREMENT_MARGIN

    def estimate(self, now=None):
        sample = self._sample
        return sample[2], self.bound(sample, time.monotonic() if now is None else now)

    def packet_estimate(self, now):
        """Timestamp diagnostics from the same atomic sample used in a packet."""
        sample = self._sample
        arrival, rtt, offset = sample
        diagnostics = {'offset_ms': offset * 1000, 'rtt_ms': rtt * 1000,
                       'sample_age_ms': max(0.0, now - arrival) * 1000}
        return offset, self.bound(sample, now), diagnostics

    @property
    def offset(self):
        return self._sample[2]

    @property
    def rtt(self):
        return self._sample[1]

    @property
    def uncertainty(self):
        return self.estimate()[1]

    def local(self, remote_stamp):
        return remote_stamp - self.offset
