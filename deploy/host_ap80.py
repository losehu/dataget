#!/usr/bin/python3 -I
"""Standalone systemd helper for the paired hostapd radio. No installer imports."""
import configparser
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid


PROFILE = Path('/etc/NetworkManager/system-connections/piper-wifi-arm.nmconnection')
CONFIG = Path('/run/piper-host-ap/hostapd.conf')
ROOT_UID = 0
NET = Path('/sys/class/net')
IP = '/usr/sbin/ip'
IW = '/usr/sbin/iw'
NMCLI = '/usr/bin/nmcli'
LOCAL = '192.168.57.1'
PEER = '192.168.57.2'
ADDRESS = LOCAL + '/24'
SUBNET = ipaddress.ip_network(ADDRESS, strict=False)


def run(*args, check=True):
    return subprocess.run(args, check=check, text=True, capture_output=True, timeout=8,
                          env=dict(os.environ, LC_ALL='C.UTF-8', LANGUAGE='C')).stdout.strip()


def ssid_hex(value):
    # The installer uses NetworkManager's decimal byte array notation for
    # SSIDs containing semicolons or backslashes, including Unicode names.
    if ';' in value:
        if not re.fullmatch(r'(?:[0-9]{1,3};){1,32}', value):
            raise ValueError('Invalid SSID encoding')
        value = bytes(int(i) for i in value[:-1].split(';')).decode('utf-8')
    if not value.isprintable() or value.strip() != value or not 1 <= len(value.encode()) <= 32:
        raise ValueError('Invalid SSID')
    return value.encode().hex()


def _private(path, kind):
    s = path.lstat()
    if s.st_uid != ROOT_UID or not kind(s.st_mode) or (s.st_mode & 0o077):
        raise RuntimeError('热点配置必须由 root 独占，不能使用符号链接')


def profile(name, mac, uid):
    if (not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}', name)
            or not re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', mac)
            or int(mac[:2], 16) & 1 or mac == '00:00:00:00:00:00'
            or uid != str(uuid.uuid5(uuid.NAMESPACE_URL, 'piper:wifi:arm:' + mac))):
        raise RuntimeError('热点网卡标识无效')
    _private(PROFILE, stat.S_ISREG)
    cfg = configparser.ConfigParser(interpolation=None)
    try:
        with PROFILE.open(encoding='utf-8') as f:
            cfg.read_file(f)
        con, radio, key = cfg['connection'], cfg['wifi'], cfg['wifi-security']
        if (con['id'] != 'piper-wifi-arm' or con['type'] != 'wifi' or con['uuid'] != uid
                or con['interface-name'] != name or radio['mac-address'].lower() != mac
                or radio['mode'] != 'ap' or radio['band'] != 'a' or radio['channel'] != '149'
                or cfg['ipv4']['method'] != 'manual' or cfg['ipv4']['address1'] != ADDRESS
                or key['key-mgmt'] != 'wpa-psk' or not re.fullmatch('[0-9a-fA-F]{64}', key['psk'])):
            raise ValueError
        return ssid_hex(radio['ssid']), key['psk']
    except (configparser.Error, KeyError, ValueError):
        # ConfigParser syntax errors can include the complete offending line.
        raise RuntimeError('热点配置与配对网卡不符或密钥格式错误') from None


def radio_plan():
    # Site-specific systemd option, independent of the stored pairing key.
    selected = os.environ.get('PIPER_AP_CHANNEL', '149')
    if selected not in ('149', '157', '165'):
        raise RuntimeError('热点主信道配置无效')
    ch = int(selected)
    return ch, 5000 + 5*ch, 20 if ch == 165 else 80, 5825 if ch == 165 else 5775


def country():
    # Without a country the kernel may fall back to the world domain, where
    # 5 GHz AP channels are no-IR, or pick one from a neighbour's beacon.
    code = os.environ.get('PIPER_AP_COUNTRY', 'CN').upper()
    if not re.fullmatch('[A-Z]{2}', code) or code == '00':
        raise RuntimeError('热点国家码配置无效')
    return code


def render(name, ssid, psk):
    channel, _, width, center = radio_plan()
    code = country()
    ht = '[HT40+][SHORT-GI-20][SHORT-GI-40]' if width == 80 else '[SHORT-GI-20]'
    _private(CONFIG.parent, stat.S_ISDIR)
    content = f"""interface={name}
driver=nl80211
ssid2={ssid}
country_code={code}
ieee80211d=1
hw_mode=a
channel={channel}
wmm_enabled=1
# A Cat that misses a few ACKs during a microwave or USB hiccup must stay
# associated. Re-association costs seconds and trips the follow watchdog.
disassoc_low_ack=0
ap_max_inactivity=3600
skip_inactivity_poll=1
ieee80211n=1
ht_capab={ht}
ieee80211ac=1
vht_capab=[SHORT-GI-80]
vht_oper_chwidth={int(width == 80)}
vht_oper_centr_freq_seg0_idx={(center-5000)//5}
auth_algs=1
wpa=2
wpa_key_mgmt=WPA-PSK
rsn_pairwise=CCMP
wpa_psk={psk}
"""
    fd, tmp = tempfile.mkstemp(dir=CONFIG.parent)
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as f:
            f.write(content)
        os.replace(tmp, CONFIG)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _radio(name, mac, expected_index=None):
    if not (NET/name/'phy80211').exists():
        raise RuntimeError('未找到已配对的热点网卡')
    link, = json.loads(run(IP, '-j', 'link', 'show', 'dev', name))
    if (link.get('ifname') != name or link.get('master')
            or link.get('permaddr', link.get('address')) != mac):
        raise RuntimeError('热点网卡已更换或加入网桥')
    if expected_index is not None and link['ifindex'] != expected_index:
        raise RuntimeError('热点网卡已断开并重新插入')
    return link


def _exclusive(name):
    """Allow our address after a service restart, never take an existing uplink."""
    interface, = json.loads(run(IP, '-j', 'addr', 'show', 'dev', name))
    for addr in interface['addr_info']:
        if addr['family'] == 'inet6' and addr['scope'] == 'link':
            continue
        if (addr['family'], addr['local'], addr['prefixlen']) != ('inet', LOCAL, 24):
            raise RuntimeError('热点网卡已有其他地址')
    for family in ('-4', '-6'):
        for row in json.loads(run(IP, '-j', family, 'route', 'show', 'table', 'all')):
            dst = row.get('dst', 'default')
            if dst in ('default', '0.0.0.0/0', '::/0'):
                if row.get('dev') == name or any(h.get('dev') == name for h in row.get('nexthops', [])):
                    raise RuntimeError('热点网卡正在用于上网')
            elif family == '-4' and ipaddress.ip_network(dst, strict=False).overlaps(SUBNET):
                if (row.get('dev') != name or row.get('gateway') or row.get('nexthops')
                        or dst not in (str(SUBNET), LOCAL, str(SUBNET.network_address),
                                       str(SUBNET.broadcast_address))):
                    raise RuntimeError('无线采集网段与现有路由冲突')


def _nm(name, uid):
    raw = run(NMCLI, '-t', '-e', 'no', '-f', 'GENERAL.STATE,GENERAL.CON-UUID',
              'device', 'show', name, check=False)
    fields = dict(line.split(':', 1) for line in raw.splitlines() if ':' in line)
    state = fields.get('GENERAL.STATE', '').partition(' ')[0]
    current = fields.get('GENERAL.CON-UUID', '')
    if current not in ('', '--', uid):
        raise RuntimeError('热点网卡已连接其他网络')
    if state == '10':
        return 'unmanaged'
    if state == '30' or (state == '100' and current == uid):
        return 'available'
    return 'waiting'


def tune_queue(dev):
    """Only upgrade the default single FIFO. Preserve mq and custom policies."""
    tc = '/usr/sbin/tc'
    if not os.access(tc, os.X_OK):
        return
    try:
        result = subprocess.run([tc, 'qdisc', 'show', 'dev', dev],
                                capture_output=True, text=True, timeout=2, check=True)
        if result.stdout.startswith('qdisc pfifo_fast 0: root '):
            subprocess.run([tc, 'qdisc', 'replace', 'dev', dev, 'root', 'fq_codel'],
                           capture_output=True, timeout=2, check=True)
    except (OSError, subprocess.SubprocessError):
        pass


def keep_awake(name):
    """Best effort: USB autosuspend can stall a radio for tens of ms."""
    device = NET/name/'device'
    try:
        node = device.resolve()
    except OSError:
        return
    for path in [node, *node.parents][:4]:
        control = path/'power'/'control'
        if (path/'idVendor').exists() and control.exists():
            try:
                control.write_text('on')
            except OSError:
                pass
            break


def prepare(name, mac, uid):
    ssid, psk = profile(name, mac, uid)
    _private(CONFIG.parent, stat.S_ISDIR)
    index = _radio(name, mac)['ifindex']
    # On hotplug NetworkManager can be running before it has seen this radio.
    requested = False
    for _ in range(50):
        state = _nm(name, uid)
        if state == 'unmanaged':
            break
        if state == 'available' and not requested:
            _exclusive(name)
            _radio(name, mac, index)
            run(NMCLI, 'device', 'set', name, 'managed', 'no')
            requested = True
        time.sleep(.1)
    else:
        raise RuntimeError('NetworkManager 未释放热点网卡')
    _exclusive(name)
    _radio(name, mac, index)
    render(name, ssid, psk)
    keep_awake(name)
    run(IP, 'link', 'set', name, 'down')
    # Only undo scanning randomization on the verified permanent adapter.
    if (NET/name/'address').read_text().strip().lower() != mac:
        _radio(name, mac, index)
        run(IP, 'link', 'set', name, 'address', mac)


def verify(name, mac, uid):
    profile(name, mac, uid)
    channel, freq, width, center = radio_plan()
    expected = (rf'^\s*channel {channel} \({freq}(?:\.0+)? MHz\), '
                rf'width: {width} MHz, center1: {center}(?:\.0+)? MHz\b')
    for _ in range(56):
        info = run(IW, 'dev', name, 'info', check=False)
        if re.search(r'^\s*type AP\s*$', info, re.M) and re.search(expected, info, re.M):
            break
        time.sleep(.2)
    else:
        raise RuntimeError(f'未能在 {channel} 信道建立 {width} MHz 热点')
    if _radio(name, mac)['address'] != mac or _nm(name, uid) != 'unmanaged':
        raise RuntimeError('热点接口已改变')
    _exclusive(name)
    run(IP, '-4', 'addr', 'replace', ADDRESS, 'dev', name)
    # An existing NetworkManager address can keep the noprefixroute flag.
    # Add only a missing direct route, never replace another connection.
    routes = json.loads(run(IP, '-j', '-4', 'route', 'show', 'exact', str(SUBNET)))
    if any(row.get('dev') != name or row.get('gateway') or row.get('nexthops') for row in routes):
        raise RuntimeError('热点路由已被其他设备占用')
    if not routes:
        run(IP, '-4', 'route', 'add', str(SUBNET), 'dev', name, 'scope', 'link', 'src', LOCAL)
    route, = json.loads(run(IP, '-j', '-4', 'route', 'get', PEER))
    if route.get('dev') != name or route.get('gateway') or route.get('prefsrc') != LOCAL:
        raise RuntimeError('热点路由与配对接口不符')
    tune_queue(name)


if __name__ == '__main__':
    action, iface, mac, uid = sys.argv[1:]
    {'prepare': prepare, 'verify': verify}[action](iface, mac, uid)
