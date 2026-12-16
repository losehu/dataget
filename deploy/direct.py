"""Short-lived Cat management on an explicitly selected, unused Ethernet cable.

Run on the ARM host only.  The deployment still confirms the SSH key and
validates the same board over USB.  No forwarding, DNS or persistent NM edits.
"""
from contextlib import contextmanager
import errno
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import time
import uuid

from . import devices, transaction

STATE = Path('/run/piper-direct')
NETWORK = ipaddress.IPv4Network('192.168.246.0/24')
LOCAL, HOST = str(NETWORK[1]), str(NETWORK[2])
MAC = re.compile(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}')


def reserve(tag):
    """Hold an abstract Linux socket for the lifetime of the desktop/CLI session.

    The sudo helper exits after each step. A PID or a timeout on that helper
    cannot tell us whether the user is still configuring cameras. The kernel
    releases this name even if the installer is killed without calling close().
    """
    if not isinstance(tag, str) or not transaction.ID.fullmatch(tag):
        raise ValueError('无效的安装批次')
    guard = socket.socket(socket.AF_UNIX)
    try:
        guard.bind('\0piper-direct-' + tag)
    except BaseException:
        guard.close()
        raise
    return guard


def _leased(tag):
    try:
        reserve(tag).close()
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            return True
        raise
    return False


def _run(*cmd, check=True, timeout=20):
    out = subprocess.run(cmd, stdin=subprocess.DEVNULL, text=True, capture_output=True,
                         env=dict(os.environ, LC_ALL='C'), timeout=timeout, errors='replace')
    if check and out.returncode:
        raise RuntimeError(' '.join(cmd[:2]) + ' 失败 ' + (out.stderr or out.stdout)[-400:])
    return out.stdout.strip()


def _port(dev):
    if (not isinstance(dev, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}', dev)
            or dev in ('lo', 'piperusb0', 'usb0')):
        raise ValueError('请明确选择直连 Cat 的空闲以太网口')
    matches = [r for r in devices.scan()['ethernet'] if r['name'] == dev and r['carrier']]
    if len(matches) != 1:
        raise RuntimeError('所选物理网口没有链路，请检查直连网线')
    return matches[0]['mac'].lower()


def _free(dev):
    mac = _port(dev)
    link, = json.loads(_run('ip', '-j', 'address', 'show', 'dev', dev))
    if link.get('master') or any(a['family'] != 'inet6' or a['scope'] != 'link'
                                 for a in link['addr_info']):
        raise RuntimeError('该网口已配置地址或属于其他网络，不能用作临时直连')
    for family in ('-4', '-6'):
        routes = json.loads(_run('ip', '-j', family, 'route', 'show', 'table', 'all'))
        for route in routes:
            dst = route.get('dst', 'default')
            if dst in ('default', '0.0.0.0/0', '::/0'):
                if (route.get('dev') == dev
                        or any(hop.get('dev') == dev for hop in route.get('nexthops', []))):
                    raise RuntimeError('不能更改承担默认路由的网口')
            elif family == '-4' and ipaddress.IPv4Network(dst, strict=False).overlaps(NETWORK):
                raise RuntimeError('临时管理网段与现有路由冲突，请手动指定 Cat 地址')
    return mac


def _current(dev):
    value = _run('nmcli', '-g', 'GENERAL.CON-UUID', 'device', 'show', dev)
    return str(uuid.UUID(value)) if value not in ('', '--') else ''


def _probe(dev, local_mac):
    # Count only responders to a fresh, interface-scoped link-local probe.
    # A cached neighbor alone might be from a previously attached computer.
    data = json.loads(_run('ip', '-j', '-6', 'addr', 'show', 'dev', dev))
    ours = {a['local'] for row in data for a in row['addr_info'] if a['scope'] == 'link'}
    if not ours:
        return None
    lines = _run('ping', '-6', '-n', '-I', dev, '-c', '2', '-W', '1', '-w', '3',
                 'ff02::1', check=False, timeout=5)
    # iputils also prints "PING ... from :: IFACE: ..." in the banner.
    replies = {s.split('%')[0] for s in re.findall(r'(?m)^\d+ bytes from (\S+):\s', lines)} - ours
    if len(replies) > 1:
        raise RuntimeError('直连网口发现多个对端，请将网线直接接到 Cat')
    if not replies:
        return None
    target = replies.pop()
    if not ipaddress.IPv6Address(target).is_link_local:
        raise RuntimeError('对端不是链路本地地址，未启用 DHCP')
    # Get a fresh NDP association even if the multicast response didn't add one.
    _run('ping', '-6', '-n', '-I', dev, '-c', '1', '-W', '1', target, check=False, timeout=3)
    rows = json.loads(_run('ip', '-j', '-6', 'neigh', 'show', 'dev', dev))
    neighbors = {r['dst']: r['lladdr'].lower() for r in rows if r.get('lladdr')
                 and not {'FAILED', 'INCOMPLETE'}.intersection(r.get('state', []))}
    if len(set(neighbors.values())) > 1:
        raise RuntimeError('管理网口存在多个设备，未启用 DHCP')
    mac = neighbors.get(target)
    if mac and (not MAC.fullmatch(mac) or int(mac[:2], 16) & 1
                or mac in (local_mac, '00:00:00:00:00:00')):
        raise RuntimeError('无效的直连设备 MAC')
    return mac


def _find_peer(dev, local_mac):
    for attempt in range(7):
        if attempt == 1:
            # Retry a timed-out DHCP client only on the confirmed unused port.
            _run('ethtool', '-r', dev)
        if attempt:
            time.sleep(1)
        peer = _probe(dev, local_mac)
        if peer:
            return peer
    raise RuntimeError('未发现唯一的 Cat，请核对管理网线或手动指定管理地址')


def _dhcp(unit, dev, mac, leases):
    # Use no system dnsmasq config, no DNS listener, no dynamic addresses,
    # no gateway or DNS options. Limit its lifetime even if the UI dies.
    _run('systemd-run', '--quiet', '--collect', '--unit=' + unit,
         '--property=RuntimeMaxSec=5400', '/usr/sbin/dnsmasq',
         '--conf-file=/dev/null', '--no-daemon', '--bind-interfaces',
         '--interface=' + dev, '--except-interface=lo', '--port=0', '--no-resolv',
         '--no-hosts', '--dhcp-leasefile=' + str(leases),
         '--dhcp-range=' + str(NETWORK.network_address) + ',static,255.255.255.0,4h',
         '--dhcp-host=' + mac + ',' + HOST, '--dhcp-ignore=tag:!known',
         '--dhcp-option=3', '--dhcp-option=6')


def _has_lease(leases, mac):
    if not leases.is_file():
        return False
    return any(row.split()[1:3] == [mac, HOST] for row in leases.read_text(errors='replace').lower().splitlines())


def _wait(dev, mac, unit, leases):
    for _ in range(30):
        time.sleep(1)
        if _run('systemctl', 'is-active', unit, check=False) not in ('activating', 'active'):
            raise RuntimeError('临时 DHCP 未启动，请检查 dnsmasq 和 UDP 67 端口占用')
        if not _has_lease(leases, mac):
            continue
        route, = json.loads(_run('ip', '-j', '-4', 'route', 'get', HOST))
        if route.get('dev') != dev or route.get('prefsrc') != LOCAL or route.get('gateway'):
            raise RuntimeError('管理网线直连路由与预期不符，停止连接')
        try:
            with socket.create_connection((HOST, 22), timeout=1, source_address=(LOCAL, 0)):
                pass
        except OSError:
            continue
        entries = json.loads(_run('ip', '-j', '-4', 'neigh', 'show', 'to', HOST, 'dev', dev))
        if len(entries) != 1 or entries[0].get('lladdr', '').lower() != mac:
            raise RuntimeError('Cat 的 DHCP 租约与实际直连设备不符')
        return
    raise RuntimeError('Cat 未取得管理地址或 SSH 未启动，请检查直连网线和板端服务')


@contextmanager
def _locked(tag):
    if not isinstance(tag, str) or not transaction.ID.fullmatch(tag):
        raise ValueError('无效的安装批次')
    STATE.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(STATE, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != os.geteuid() or os.fstat(fd).st_mode & 0o077:
            raise RuntimeError('管理网线状态目录权限不正确')
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield STATE / 'active.json'
    finally:
        os.close(fd)


def _cleanup(path, state):
    dev, uid, previous = state['interface'], state['uuid'], state['previous']
    unit = 'piper-cat-direct-' + uid
    if _run('systemctl', 'is-active', unit, check=False) in ('active', 'activating'):
        _run('systemctl', 'stop', unit)
    (STATE / (uid + '.leases')).unlink(missing_ok=True)
    ids = _run('nmcli', '-g', 'UUID', 'connection', 'show').splitlines()
    if uid in ids:
        _run('nmcli', '-w', '10', 'connection', 'delete', 'uuid', uid)
    # Avoid waiting for an original DHCP connection which may have no server.
    # Never replace a connection selected by the operator while we were busy.
    if (previous and previous in ids and any(r['name'] == dev and r['carrier']
                                             for r in devices.scan()['ethernet'])
            and not _current(dev)):
        _run('nmcli', '-w', '0', 'connection', 'up', 'uuid', previous, 'ifname', dev)
    path.unlink()


def down(tag):
    """Stop only this deployment's transient service and in-memory profile."""
    with _locked(tag) as path:
        if path.is_file():
            state = json.loads(path.read_bytes())
            if state['tag'] == tag:
                _cleanup(path, state)
    return {}


def up(tag, interface):
    """Start a fresh management cable, returning the only allowed SSH endpoint."""
    with _locked(tag) as path:
        if not _leased(tag):
            raise RuntimeError('本批次部署助手已退出，未配置管理网线')
        for tool in ('nmcli', 'ip', 'ping', 'ethtool', 'dnsmasq', 'systemd-run', 'systemctl'):
            if not shutil.which(tool):
                raise RuntimeError('临时管理网线缺少 ' + tool)
        dev = interface
        if path.exists():
            old = json.loads(path.read_bytes())
            # Reclaim only an abandoned session on this same physical port.
            # Missing ownership information or unexpected bind errors must
            # never be interpreted as permission to stop another session.
            if (not old.get('guarded') or old['interface'] != dev
                    or _leased(old['tag']) or old.get('local_mac') != _port(dev)):
                raise RuntimeError('已有临时管理网线，请先关闭原部署助手')
            _cleanup(path, old)
        local_mac = _free(dev)
        uid = str(uuid.uuid4())
        previous = _current(dev)
        state = dict(tag=tag, interface=dev, uuid=uid, previous=previous,
                     guarded=True, local_mac=local_mac)
        transaction.atomic(path, state)
        try:
            name = 'piper-cat-direct-' + tag
            add = ('nmcli', 'connection', 'add', 'type', 'ethernet', 'ifname', dev,
                   'con-name', name, 'save', 'no', 'autoconnect', 'no')
            settings = ('ipv4.method', 'disabled', 'ipv6.method', 'link-local',
                        'ipv6.addr-gen-mode', 'eui64', 'ipv6.never-default', 'yes')
            try:
                _run(*add, 'connection.uuid', uid, *settings)
            except RuntimeError as exc:
                # Ubuntu 22.04 nmcli 1.36 refuses a caller-supplied UUID even
                # on add. Record the generated UUID before activating the link.
                if "failed to modify connection.uuid: the property can't be changed" not in str(exc):
                    raise
                result = _run(*add, *settings)
                match = re.search(r"Connection '" + re.escape(name) + r"' \(([0-9a-fA-F-]{36})\)", result)
                if not match:
                    raise RuntimeError('无法确认临时网络连接的 UUID，未启用网口')
                state['uuid'] = uid = str(uuid.UUID(match[1]))
                transaction.atomic(path, state)
            _run('nmcli', '-w', '15', 'connection', 'up', 'uuid', uid, 'ifname', dev)
            mac = _find_peer(dev, local_mac)
            if _free(dev) != local_mac or _current(dev) != uid:
                raise RuntimeError('临时管理网口已变更，未启动 DHCP')
            _run('nmcli', 'connection', 'modify', '--temporary', 'uuid', uid, 'ipv4.method',
                 'manual', 'ipv4.addresses', LOCAL + '/24', 'ipv4.never-default', 'yes',
                 'ipv4.may-fail', 'no', 'ipv4.dad-timeout', '1200')
            _run('nmcli', '-w', '15', 'connection', 'up', 'uuid', uid, 'ifname', dev)
            unit = 'piper-cat-direct-' + uid
            leases = STATE / (uid + '.leases')
            _dhcp(unit, dev, mac, leases)
            _run('ethtool', '-r', dev)
            _wait(dev, mac, unit, leases)
            if _current(dev) != uid or _port(dev) != local_mac:
                raise RuntimeError('管理网口在部署准备期间已变更')
            return dict(host=HOST, interface=dev, mac=mac)
        except BaseException:
            _cleanup(path, state)
            raise
