"""Authenticated UTC reference on explicitly paired interfaces. Standalone stdlib tool.

On the Cat only this root-installed, isolated stdlib program runs with
CAP_SYS_TIME. It never changes the time zone, RTC or monotonic clock.
"""
import base64
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import threading
import time


SERVER_UNIT = 'piper-time-reference.service'
CLIENT_UNIT = 'piper-time-sync.service'
TIMER_UNIT = 'piper-time-sync.timer'
PROGRAM = '/usr/local/libexec/piper-timesync.py'
KEY_PATH = '/etc/piper/time.key'
FEED_LOCK = Path('/dev/shm/piper-base-command.lock')
ARM, CAT, PORT = '192.168.56.100', '192.168.56.1', 45448
ETH_ARM, ETH_CAT = '192.168.1.1', '192.168.1.3'
WIFI_ARM, WIFI_CAT = '192.168.57.1', '192.168.57.2'
NET = Path('/sys/class/net')

# Exit codes are exposed via systemd, not via a user-writable status file.
OK, SET, ARM_BUSY, CAT_BUSY, NTP, UNKNOWN, DELAY, OFFLINE, FAILED, INVALID = (0, *range(10, 19))
MESSAGES = {
    OK: '两端 UTC 时间差在 50 ms 内',
    SET: 'LubanCat 已按 ARM 的 UTC 时间校准',
    ARM_BUSY: 'ARM 正在采集、跟随、读取手柄或归档，空闲后重试',
    CAT_BUSY: 'LubanCat 有相机连接、未封口录制或归档任务，空闲后重试',
    NTP: '系统 NTP 已同步或其他校时服务正在管理时钟，未覆盖系统时间',
    UNKNOWN: '无法确认系统授时状态，暂缓校时',
    DELAY: '直连往返延迟过高或采样期间时钟变化，暂缓校时',
    OFFLINE: '未收到已认证的 ARM 时间，请检查直连网口、配对密钥与授时服务',
    FAILED: 'LubanCat 无法设置系统时钟，请检查校时服务权限',
    INVALID: 'ARM 日期不在 2020 至 2099 年范围内，请核对参考时钟',
}
TOLERANCE = 50_000_000  # nanoseconds
MAX_RTT = 40_000_000
PROBE, OFFER, COMMIT, BUSY, STAMP, DONE = range(6)
PAYLOAD = struct.Struct('!4sB16s16sQ')
PKTINFO = getattr(socket, 'IP_PKTINFO', 8)  # Linux in_pktinfo
IFACE = struct.Struct('=I4s4s')
EMPTY = bytes(16)


def units(role):
    return [SERVER_UNIT] if role == 'arm' else [TIMER_UNIT]


def stock_offline_ntp(run):
    """Identify the unmodified, disconnected Bullseye ntpd. Never change its state."""
    try:
        release = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines()
                       if '=' in line)
        if release['ID'].strip('"') != 'debian' or release['VERSION_ID'].strip('"') != '11':
            return False
        expected = dict(LoadState='loaded', ActiveState='active', UnitFileState='enabled',
                        FragmentPath='/lib/systemd/system/ntp.service', DropInPaths='', NeedDaemonReload='no')
        props = run('systemctl', 'show', 'ntp.service', '--all', '-p', ','.join([*expected, 'MainPID']))
        state = dict(line.split('=', 1) for line in props.splitlines())
        pid = state.pop('MainPID')
        if state != expected or not re.fullmatch('[1-9][0-9]*', pid):
            return False
        # Debian's wrapper can override the packaged file with a DHCP-generated
        # configuration. Only accept the exact default launch, including no -c.
        argv = Path('/proc', pid, 'cmdline').read_bytes().split(b'\0')
        if (argv[:5] != [b'/usr/sbin/ntpd', b'-p', b'/var/run/ntpd.pid', b'-g', b'-u']
                or len(argv) != 7 or argv[6] or not re.fullmatch(rb'[1-9][0-9]*:[1-9][0-9]*', argv[5])):
            return False
        if run('dpkg-query', '-W', '-f=${Status}', 'ntp') != 'install ok installed' or run('dpkg', '--verify', 'ntp'):
            return False
        rows = [line.split() for line in run('dpkg-query', '-W', '-f=${Conffiles}', 'ntp').splitlines()]
        config = {}
        for name in ('/etc/ntp.conf', '/etc/default/ntp'):
            path = Path(name)
            if path.is_symlink() or not path.is_file():
                return False
            raw = path.read_bytes()
            # dpkg stores MD5 for conffiles. Use it only to detect local edits.
            digest = hashlib.md5(raw, usedforsecurity=False).hexdigest()
            if [row for row in rows if row[:1] == [name]] != [[name, digest]]:
                return False
            config[name] = [line.split('#', 1)[0].strip() for line in raw.decode().splitlines()]
        if list(filter(None, config['/etc/default/ntp'])) != ["NTPD_OPTS='-g'"]:
            return False
        sources = [line.split() for line in config['/etc/ntp.conf']
                   if re.match(r'(?i)^(pool|server|peer|includefile|manycastclient|multicastclient|broadcastclient)\b', line)]
        if sources != [['pool', f'{i}.debian.pool.ntp.org', 'iburst'] for i in range(4)]:
            return False
        for family in ('-4', '-6'):
            if json.loads(run('ip', '-j', family, 'route', 'show', 'table', 'all', 'default')) != []:
                return False
        return run('timedatectl', 'show', '-p', 'NTPSynchronized', '--value') == 'no'
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return False


def _endpoint(role, profile, device):
    """Use the same fixed addresses when rendering systemd and running in isolation."""
    if role not in ('arm', 'cat'):
        raise ValueError('Invalid time sync role')
    if profile == 'usb_rndis' and device is None:
        return (ARM, CAT, 'piperusb0') if role == 'arm' else (CAT, ARM, 'usb0')
    if (profile not in ('ethernet', 'wifi') or not isinstance(device, str)
            or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}', device)
            or device in ('lo', 'piperusb0', 'usb0')):
        raise ValueError('Invalid time sync profile or interface')
    if profile == 'wifi':
        return (WIFI_ARM, WIFI_CAT, device) if role == 'arm' else (WIFI_CAT, WIFI_ARM, device)
    return (ETH_ARM, ETH_CAT, device) if role == 'arm' else (ETH_CAT, ETH_ARM, device)


def _routes(role, args):
    """Parse root-owned service arguments. Never read mutable UI/network settings here."""
    args = list(args) or ['usb_rndis']  # Original USB-only unit has no extra arguments.
    if args[0] not in ('ethernet', 'usb_rndis'):
        raise ValueError('Time sync requires a wired pairing')
    routes, names, interfaces = [], set(), set()
    while args:
        name = args.pop(0)
        device = None if name == 'usb_rndis' or not args else args.pop(0)
        _, _, dev = _endpoint(role, name, device)
        if name in names or dev in interfaces:
            raise ValueError('Duplicate time sync route')
        names.add(name)
        interfaces.add(dev)
        mac = None
        if name == 'wifi':
            if (len(args) != 1 or not re.fullmatch(r'(?:[a-f0-9]{2}:){5}[a-f0-9]{2}', args[0])
                    or args[0] == '00:00:00:00:00:00' or int(args[0][:2], 16) & 1):
                raise ValueError('Invalid WiFi time sync binding')
            mac = args.pop()
        routes.append((name, device, mac))
    return routes


def files(role, plan, *, link=None):
    """Journal.write(path, data, mode) tuples. No original link key is installed here."""
    # This package is available to the installer only, never to the isolated clock service.
    from . import devices
    args = []
    try:
        for name in devices.enabled_links(plan):
            args.append(name)
            if name == 'wifi':
                port = devices.wireless_binding(plan, role)
                args.extend([port['name'],port['mac']])
            elif name != 'usb_rndis':
                args.append(plan[name][role]['name'])
    except (KeyError, TypeError) as exc:
        raise ValueError('Missing paired time sync interface') from exc
    routes = _routes(role, args)
    profile = routes[0][0]
    dev = ', '.join(_endpoint(role, name, device)[2] for name, device, _ in routes)
    other = 'cat' if role == 'arm' else 'arm'
    allow = '\n'.join('IPAddressAllow=' + devices.LINK_IPS[name][other] + '/32'
                      for name, _, _ in routes)
    extra = '' if args == ['usb_rndis'] else ' ' + ' '.join(args)
    user, home = plan[role + '_user'], plan[role + '_home']
    if (not re.fullmatch('[a-z_][a-z0-9_-]{0,30}', user) or user == 'root'
            or home != '/home/' + user):
        raise ValueError('Invalid operator for time sync')
    if link is None:
        link = base64.b64decode(plan['link'], validate=True)
    if not isinstance(link, bytes) or len(link) != 32:
        raise ValueError('Invalid link key')
    context = b'piper/ethernet/utc-time/v1' if profile == 'ethernet' else b'piper/usb-rndis/utc-time/v1'
    key = hmac.digest(link, context, 'sha256')
    result = [(PROGRAM, Path(__file__).read_text(), 0o644), (KEY_PATH, key, 0o600)]
    client = role == 'cat'
    sudo_commands = (f'/usr/bin/systemctl start {CLIENT_UNIT}' if client else
                     f'/usr/bin/systemctl stop piper-cat-archive@{user}.service, '
                     f'/usr/bin/systemctl start piper-cat-archive@{user}.service')
    result.append(('/etc/sudoers.d/piper-startup-clock',
                   f'{user} ALL=(root) NOPASSWD: {sudo_commands}\n', 0o440))
    cap = 'CAP_SYS_TIME' if client else ''
    service = f"""[Unit]
Description=PiPER UTC {role} ({dev})
After=NetworkManager.service
StartLimitIntervalSec=0

[Service]
Type={'oneshot' if client else 'simple'}
User={user}
WorkingDirectory=/
UMask=0077
ExecStart=/usr/bin/python3 -I -S -B {PROGRAM} {role} {home}{extra}
LoadCredential=clock.key:{KEY_PATH}
NoNewPrivileges=yes
CapabilityBoundingSet={cap}
AmbientCapabilities={cap}
ProtectSystem=strict
ProtectHome=read-only
ProtectKernelTunables=yes
ProtectControlGroups=yes
PrivateTmp=yes
RestrictAddressFamilies=AF_INET AF_UNIX
IPAddressDeny=any
{allow}
Nice=10
"""
    if client:
        service += ('PrivateDevices=yes\nTimeoutStartSec=12s\nSuccessExitStatus=' +
                    ' '.join(str(v) for v in MESSAGES if v) + '\n')
        result.append(('/etc/systemd/system/' + TIMER_UNIT, f"""[Unit]
Description=Retry PiPER UTC alignment on {dev}

[Timer]
OnBootSec=15s
OnUnitInactiveSec=30s
AccuracySec=1s
Unit={CLIENT_UNIT}

[Install]
WantedBy=timers.target
""", 0o644))
    else:
        service += ('ProtectClock=yes\nRestart=always\nRestartSec=4s\n'
                    '\n[Install]\nWantedBy=multi-user.target\n')
    result.append(('/etc/systemd/system/' + (CLIENT_UNIT if client else SERVER_UNIT), service, 0o644))
    return result


def status(role, run):
    """Run a fresh Cat verification when both sides have finished installing."""
    try:
        if run('systemctl', 'is-active', units(role)[0], check=False) != 'active':
            return False, '时间服务未启动，请检查 ' + units(role)[0]
        if role == 'arm':
            return True, 'ARM 直连授时服务已启动'
        run('systemctl', 'start', CLIENT_UNIT, timeout=16)
        code = int(run('systemctl', 'show', CLIENT_UNIT, '-p', 'ExecMainStatus', '--value'))
        return code in (OK, SET), MESSAGES.get(code, '校时服务返回未知状态 ' + str(code))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return False, '校时检查失败：' + str(exc)


def verify(role, run):
    good, message = status(role, run)
    return [] if good else [message]


class Link:
    """Require IP_PKTINFO on Linux to bind ingress and egress without CAP_NET_RAW."""
    def __init__(self, sock, role, key, profile='usb_rndis', device=None, mac=None):
        self.sock, self.key = sock, key
        self.local, self.peer, self.dev = _endpoint(role, profile, device)
        self.mac = mac
        if profile == 'wifi' and not mac:
            raise ValueError('Missing WiFi time sync MAC')
        self.client = role == 'cat'
        self.addr = socket.inet_aton(self.local)
        sock.setsockopt(socket.IPPROTO_IP, PKTINFO, 1)
        sock.bind((self.local, PORT if role == 'arm' else 0))

    def _paired(self, peer):
        return peer[0] == self.peer and (not self.client or peer[1] == PORT)

    def _interface(self):
        if self.mac is not None:
            port = NET / self.dev
            if (not ((port/'phy80211').exists() or (port/'wireless').exists())
                    or (port/'address').read_text().strip().lower() != self.mac):
                raise OSError('Paired wireless interface unavailable')
        return socket.if_nametoindex(self.dev)

    def send(self, peer, kind, nonce, challenge=EMPTY, stamp=0):
        if not self._paired(peer):
            raise ValueError('Unexpected time sync peer')
        data = PAYLOAD.pack(b'UTC1', kind, nonce, challenge, stamp)
        packet = data + hmac.digest(self.key, data, 'sha256')
        index = self._interface()
        info = IFACE.pack(index, self.addr, bytes(4))
        self.sock.sendmsg([packet], [(socket.IPPROTO_IP, PKTINFO, info)], 0, peer)

    def receive(self, timeout):
        until = time.monotonic() + timeout
        while True:
            left = until - time.monotonic()
            if left <= 0:
                raise TimeoutError
            self.sock.settimeout(left)
            packet, anc, flags, peer = self.sock.recvmsg(PAYLOAD.size + 32, socket.CMSG_SPACE(IFACE.size))
            if flags or len(packet) != PAYLOAD.size + 32 or not self._paired(peer):
                continue
            interface = self._interface()
            if not any((proto, tag) == (socket.IPPROTO_IP, PKTINFO) and len(raw) == IFACE.size
                       and IFACE.unpack(raw)[::2] == (interface, self.addr) for proto, tag, raw in anc):
                continue
            if not hmac.compare_digest(packet[-32:], hmac.digest(self.key, packet[:-32], 'sha256')):
                continue
            magic, kind, nonce, challenge, stamp = PAYLOAD.unpack(packet[:-32])
            if magic == b'UTC1':
                return peer, kind, nonce, challenge, stamp


def lock_idle(stack, path):
    """Never wait on a real application lock or follow a substituted file."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stack.callback(os.close, fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise BlockingIOError
    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)


def check_recordings(stack, data):
    # Check live video before touching a potentially large catalog. The
    # diagnostics directory is created lazily on older installations.
    for line in Path('/proc/net/tcp').read_text().splitlines()[1:]:
        row = line.split()
        if row[1].endswith(':%04X' % 45441) and row[3] == '01':
            raise BlockingIOError
    partials = []
    for directory in ('raw', 'diagnostics'):
        try:
            with os.scandir(data / directory) as items:
                partials.extend(Path(p.path) for p in items if p.name.endswith('.partial.hdf5'))
        except FileNotFoundError:
            continue
    if not partials:
        return
    # Never infer age from the wall clock we are about to correct. Only
    # explicitly quarantined raw files can be exempted. The journal, a
    # conflicting entry, or an HDF5 writer still holding a lock vetoes a step.
    if (data / 'manifest.jsonl').exists():
        raise BlockingIOError
    for part in partials:
        lock_idle(stack, part)
    fd = os.open(data / 'manifest.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise BlockingIOError
        rows = json.load(source)['episodes']
    index = {r['id']: r for r in rows}
    if len(index) != len(rows):
        raise BlockingIOError
    for part in partials:
        rel = str(part.relative_to(data))
        match = re.fullmatch(r'raw/episode_(\d+)\.partial\.hdf5', rel)
        row = index.get(int(match[1]), {}) if match else {}
        if row.get('status') != 'quarantined' or row.get('file') not in ('', None, rel):
            raise BlockingIOError


@contextmanager
def idle(role, home):
    """Retain the application's shared locks until the short final exchange ends."""
    with ExitStack() as stack:
        try:
            if role == 'arm':
                paths = [home / 'piper_teleop_cat/.app.lock', home / 'piper_calibration/.netcan0.lock',
                         home / '.cache/piper-live-archive/lock', FEED_LOCK]
                for log in ('operations.jsonl', 'logs/ui.log'):
                    try:
                        age = time.time() - (home / 'piper_teleop_cat_door' / log).stat().st_mtime
                        if 0 <= age < 5:
                            raise BlockingIOError
                    except FileNotFoundError:
                        pass
            else:
                data = home / 'Piper网线遥操数据'
                paths = [data / '.live-archive.lock']
            for path in paths:
                try:
                    lock_idle(stack, path)
                except FileNotFoundError:
                    continue
            if role == 'cat':
                check_recordings(stack, data)
        except (OSError, IndexError, ValueError, TypeError, KeyError):
            yield False
        else:
            yield True


def ntp_gate():
    """Leave an actually synchronized system clock alone, including third-party NTP."""
    def read(*cmd):
        return subprocess.check_output(cmd, timeout=2, encoding='utf-8', errors='replace',
                                       env={'LC_ALL': 'C', 'PATH': '/usr/bin:/bin'}).strip()
    try:
        sync = read('/usr/bin/timedatectl', 'show', '-p', 'NTPSynchronized', '--value')
        if sync == 'yes':
            return NTP
        if sync != 'no':
            return UNKNOWN
        # Query loaded units once. Missing alternative daemons must not
        # trigger an error or a permanent deferral on a stock Ubuntu image.
        active = read('/usr/bin/systemctl', 'list-units', '--no-pager', '--no-legend', '--plain',
                      '--type=service', '--state=active,activating,reloading')
        daemons = {'chrony.service', 'chronyd.service', 'ntp.service', 'ntpd.service',
                   'ntpsec.service', 'openntpd.service'}
        return NTP if any(row.split()[0] in daemons for row in active.splitlines() if row.strip()) else OK
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN


def respond(link, home, pending):
    peer, kind, nonce, challenge, _ = link.receive(30)
    now = time.monotonic()
    if kind == PROBE:
        if len(pending) >= 16:
            pending.pop(next(iter(pending)))
        token = secrets.token_bytes(16)
        pending[peer, nonce] = (token, now)
        link.send(peer, OFFER, nonce, token, max(time.time_ns(), 0))
    elif kind == COMMIT:
        ticket = pending.pop((peer, nonce), None)
        if not ticket or now - ticket[1] > 6 or ticket[0] != challenge:
            return
        with idle('arm', home) as ready:
            if not ready:
                link.send(peer, BUSY, nonce, challenge)
                return
            link.send(peer, STAMP, nonce, challenge, max(time.time_ns(), 0))
            # Hold the UI and archive locks across the final exchange only.
            # No waiting for the client on a normal probe or if the UI is open.
            until = time.monotonic() + .12
            while time.monotonic() < until:
                reply = link.receive(until - time.monotonic())
                if reply[:4] == (peer, DONE, nonce, challenge):
                    break


def serve(home, key, profile='usb_rndis', device=None, mac=None):
    while True:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                link = Link(sock, 'arm', key, profile, device, mac)
                pending = {}
                while True:
                    try:
                        respond(link, home, pending)
                    except (TimeoutError, socket.timeout):
                        continue
        except OSError:
            # Recreate the binding when the paired interface comes up.
            time.sleep(4)


def sample(link, nonce, challenge=EMPTY):
    start = time.monotonic_ns()
    before = time.time_ns()
    link.send((link.peer, PORT), PROBE if challenge == EMPTY else COMMIT, nonce, challenge)
    _, kind, echo, token, stamp = link.receive(.35)
    stop = time.monotonic_ns()
    rtt = stop - start
    local = time.time_ns()
    if echo != nonce or token == EMPTY or (challenge != EMPTY and token != challenge):
        return OFFLINE, None
    if kind == BUSY:
        return ARM_BUSY, None
    if kind != (OFFER if challenge == EMPTY else STAMP):
        return OFFLINE, None
    if not 1577836800 <= stamp // 10**9 < 4102444800:
        return INVALID, None
    if not 0 <= rtt <= MAX_RTT or abs(local - before - rtt) > TOLERANCE:
        return DELAY, None
    return OK, (token, stamp + rtt // 2 - local, start, stop, local)


def align(link, home):
    nonce = secrets.token_bytes(16)
    code, first = sample(link, nonce)
    if code != OK or abs(first[1]) <= TOLERANCE:
        return code
    with idle('cat', home) as ready:
        if not ready:
            return CAT_BUSY
        code = ntp_gate()
        if code != OK:
            return code
        code, second = sample(link, nonce, first[0])
        if code != OK:
            return code
        try:
            token, offset, start, stop, local = second
            elapsed = time.monotonic_ns() - stop
            # The reference releases its shared locks after 120 ms even on loss.
            if (abs(offset - first[1]) > TOLERANCE or stop + elapsed - start > MAX_RTT
                    or abs(time.time_ns() - local - elapsed) > TOLERANCE):
                return DELAY
            if abs(offset) <= TOLERANCE:
                return OK
            target = local + offset + elapsed
            try:
                time.clock_settime_ns(time.CLOCK_REALTIME, target)
            except OSError:
                return FAILED
            if abs(time.time_ns() - target) > TOLERANCE:
                return FAILED
            print('UTC correction %.3f ms, RTT %.3f ms' % (offset / 1e6, (stop - start) / 1e6))
            return SET
        finally:
            try:
                link.send((link.peer, PORT), DONE, nonce, token)
            except OSError:
                pass


def main():
    role, home = sys.argv[1], Path(sys.argv[2])
    routes = _routes(role, sys.argv[3:])
    key = (Path(os.environ['CREDENTIALS_DIRECTORY']) / 'clock.key').read_bytes()
    if len(key) != 32:
        raise ValueError('Invalid clock credential')
    # Keep the original primary credential and isolate each additional path's
    # signed packets and challenge state, even when both interfaces are up.
    bindings = [(key if i == 0 else hmac.digest(key, b'utc/paired/' + name.encode(), 'sha256'),
                 name, device, mac) for i, (name, device, mac) in enumerate(routes)]
    if role == 'arm':
        # Each binding can independently disappear and reappear while the
        # reference remains available on the other paired interfaces.
        for binding in bindings[1:]:
            threading.Thread(target=serve, args=(home, *binding), daemon=True).start()
        return serve(home, key, routes[0][0], routes[0][1])
    for binding in bindings:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                result = align(Link(sock, 'cat', *binding), home)
        except OSError:
            result = OFFLINE
        # A busy guard, active NTP, bad time or high RTT defers *all* routes.
        if result != OFFLINE:
            break
    print(MESSAGES[result])
    return result


if __name__ == '__main__':
    sys.exit(main())
