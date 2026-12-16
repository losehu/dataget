"""Optional PiPER Wi-Fi. Keep wired control, management and the host's default route intact."""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import uuid

from . import ap80, devices, wifi_ap

IP = {'arm': '192.168.57.1', 'cat': '192.168.57.2'}
NET = ipaddress.ip_network('192.168.57.0/24')
MACHINE_ID = Path('/etc/machine-id')
DISPATCHER = '/etc/NetworkManager/dispatcher.d/92-piper-wifi'
NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}')
MAC = re.compile(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}')
UUID = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
PSK = re.compile(r'[a-fA-F0-9]{64}')


def _mac(value):
    return (isinstance(value, str) and MAC.fullmatch(value)
            and value != '00:00:00:00:00:00' and not int(value[:2], 16) & 1)


def _uid(role, mac):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'piper:wifi:' + role + ':' + mac))


def _read(*args):
    try:
        result = subprocess.run(args, text=True, capture_output=True, timeout=5,
                                env=dict(os.environ, LC_ALL='C.UTF-8', LANGUAGE='C'))
        return result.stdout.rstrip('\n') if result.returncode == 0 else ''
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return ''


def _permanent(dev, bus_path, current):
    """Do not pin a new pairing to NM's transient scanning address."""
    permanent = _read('ethtool', '-P', dev).rpartition(' ')[-1].lower()
    if not _mac(permanent):
        try:
            link, = json.loads(_read('ip', '-j', 'link', 'show', 'dev', dev))
            permanent = link.get('permaddr', '').lower()
        except (TypeError, ValueError, AttributeError):
            pass
    if not _mac(permanent) and re.fullmatch(r'/org/freedesktop/NetworkManager/Devices/[0-9]+', bus_path):
        # Older iproute2 may omit permaddr even when libnm can provide it.
        result = _read('busctl', 'get-property', 'org.freedesktop.NetworkManager', bus_path,
                       'org.freedesktop.NetworkManager.Device.Wireless', 'PermHwAddress')
        permanent = result.rpartition(' ')[-1].strip('"').lower()
    if _mac(permanent):
        return permanent
    if devices._read(devices.NET/dev/'addr_assign_type') in ('1', '3'):
        return ''  # Refuse a known random or overridden address without a stable identity.
    return current


def scan(role):
    """Read physical radios and cached NM data. Do not request a rescan or any secrets."""
    if role not in IP:
        raise ValueError('未知设备角色')
    ports = []
    for net in sorted(devices.NET.iterdir()):
        dev = net.name
        if (not NAME.fullmatch(dev) or not (net/'device').exists()
                or not ((net/'phy80211').exists() or (net/'wireless').exists())
                or devices._read(net/'type') != '1'):
            continue
        info = _read('nmcli', '-t', '-e', 'no', '-f',
                     'GENERAL.STATE,GENERAL.CON-UUID,GENERAL.DBUS-PATH,WIFI-PROPERTIES.AP',
                     'device', 'show', dev)
        fields = dict(row.split(':', 1) for row in info.splitlines() if ':' in row)
        state = fields.get('GENERAL.STATE', '').split(' ')[0]
        uid = fields.get('GENERAL.CON-UUID', '').lower()
        active = state == '100' and UUID.fullmatch(uid) is not None
        mac = devices._read(net/'address').lower()
        if not active:
            mac = _permanent(dev, fields.get('GENERAL.DBUS-PATH', ''), mac)
        if not _mac(mac):
            continue
        dedicated = (role == 'arm' and state == '10'
                     and ap80.owned(dev, mac, _uid('arm', mac)))
        if dedicated:
            # hostapd owns this interface, so NM no longer supplies its UUID.
            # Only a verified installer unit can make it a pairing candidate.
            active, uid = True, _uid('arm', mac)
        ssid = bssid = ''
        if active and not dedicated:
            # Read only the SSID, explicitly never use --show-secrets.
            ssid = _read('nmcli', '-e', 'no', '-g', '802-11-wireless.ssid',
                         'connection', 'show', 'uuid', uid)
            seen = _read('nmcli', '-t', '-e', 'no', '-f', 'IN-USE,BSSID,SSID',
                         'device', 'wifi', 'list', 'ifname', dev, '--rescan', 'no')
            for row in seen.splitlines():
                if row.startswith('*:') and _mac(row[2:19].lower()) and row[20:] == ssid:
                    bssid = row[2:19].lower()
        phy = (net/'phy80211').resolve() if (net/'phy80211').exists() else (net/'device').resolve()
        ports.append(dict(name=dev, mac=mac, connected=active, managed=state == '30' or active,
                          ap=dedicated or fields.get('WIFI-PROPERTIES.AP', '').lower() == 'yes',
                          host_ap80=dedicated,
                          uuid=uid if active else '', ssid=ssid, bssid=bssid, phy=phy.name))
    for port in ports:
        if any(p is not port and (p['mac'] == port['mac'] or p['phy'] == port['phy']) for p in ports):
            port['managed'] = False
    return ports


def usable(role, port, mode):
    """Allow a spare radio, our own dedicated profile, or an unmodified ARM uplink."""
    if role not in IP or mode not in ('ap', 'lan', 'concurrent') or not isinstance(port, dict):
        return False
    if (port.get('managed') is not True or not isinstance(port.get('name'), str)
            or not NAME.fullmatch(port['name']) or port['name'] in ('lo','piperusb0','usb0')
            or not _mac(port.get('mac'))):
        return False
    own = port.get('uuid') == _uid(role, port['mac'])
    if role == 'arm' and mode in ('lan', 'concurrent'):
        return bool(port.get('connected') is True and not own and port.get('ssid')
                    and (mode == 'lan' or (port.get('ap') is True and port['name'] != wifi_ap.AP))
                    and isinstance(port.get('uuid'), str)
                    and UUID.fullmatch(port.get('uuid') or ''))
    return ((port.get('connected') is False or own) and (role == 'cat' or port.get('ap') is True))


def binding(plan, role):
    opts = plan.get('wifi') or {}
    if not isinstance(opts, dict) or not usable(role, opts.get(role), opts.get('mode')):
        raise ValueError('所选无线网卡不可用，热点需要空闲且支持 AP 的网卡，不能占用上网连接')
    if role == 'arm' and opts['mode'] == 'concurrent':
        return wifi_ap.virtual(opts[role])
    return dict(opts[role])


def _ssid(value):
    if (not isinstance(value, str) or not 1 <= len(value.encode()) <= 32
            or not value.isprintable() or value.strip() != value):
        raise ValueError('WiFi 名称必须为 1 到 32 字节，不能含控制字符或首尾空格')
    return value


def default_ssid(arm):
    """Use a stable host-specific SSID without broadcasting the underlying ID."""
    try:
        identity = MACHINE_ID.read_text(encoding='ascii').strip().lower()
    except (OSError, UnicodeError):
        identity = ''
    if not re.fullmatch(r'[0-9a-f]{32}', identity) or identity == '0' * 32:
        identity = arm['mac'].lower()
    digest = hashlib.sha256(('piper:wifi:ssid:v1:' + identity).encode('ascii')).hexdigest()
    return 'PiPER-' + digest[:12]


def build(arm, cat, *, mode='ap', ssid='', psk=''):
    """Build one private pairing. Keep the resulting Wi-Fi key out of logs and network.json."""
    opts = dict(arm=arm, cat=cat, mode=mode)
    for role in IP:
        binding({'wifi': opts}, role)
    if cat['mac'] in (arm['mac'], binding({'wifi':opts}, 'arm')['mac']):
        raise ValueError('两端无线网卡 MAC 地址重复')
    if mode == 'lan':
        if ssid and ssid != arm['ssid']:
            raise ValueError('请使用 ARM 当前连接的无线网络')
        ssid = arm['ssid']
        bssid = arm.get('bssid') or ''
    else:
        ssid = ssid or default_ssid(arm)
        psk = psk or secrets.token_urlsafe(24)
        bssid = binding({'wifi':opts}, 'arm')['mac']
    _ssid(ssid)
    if bssid and not _mac(bssid):
        raise ValueError('无线接入点地址无效')
    if not isinstance(psk, str) or not (PSK.fullmatch(psk) or re.fullmatch(r'[ -~]{8,63}', psk)):
        raise ValueError('请填写 WPA2 个人版密码（8 到 63 个 ASCII 字符或 64 位十六进制密钥）')
    # Accept arbitrary printable passphrases without ever interpolating them into a keyfile.
    key = psk if PSK.fullmatch(psk) else hashlib.pbkdf2_hmac('sha1', psk.encode(), ssid.encode(), 4096, 32).hex()
    return dict(opts, ssid=ssid, bssid=bssid, psk=key)


def _path(role):
    return Path(devices.NM) / ('piper-wifi-' + role + '.nmconnection')


def _keyfile(role, opts, port):
    dev, mac = port['name'], port['mac']
    ssid, key = _ssid(opts['ssid']), opts['psk']
    if not isinstance(key, str) or not PSK.fullmatch(key):
        raise ValueError('无线配对密钥格式无效')
    # Ambiguous semicolon strings can be parsed by NM as a decimal byte list.
    if ';' in ssid or '\\' in ssid:
        ssid = ''.join(str(b) + ';' for b in ssid.encode())
    radio = 'mode=ap\nband=bg\nchannel=6' if role == 'arm' else 'mode=infrastructure'
    identity = 'mac-address=' + mac + '\ncloned-mac-address=permanent'
    autoconnect = 'true'
    if role == 'arm' and ap80.enabled(opts):
        radio = 'mode=ap\nband=a\nchannel=149'
        autoconnect = 'false'
    if role == 'arm' and opts['mode'] == 'concurrent':
        ch = int(opts['_channel'])
        radio = 'mode=ap\nband=' + ('bg' if ch < 15 else 'a') + '\nchannel=' + str(ch)
        identity = 'cloned-mac-address=' + mac
        autoconnect = 'false'  # Boot helper checks channel and STA identity before activating.
    if role == 'cat' and opts.get('bssid'):
        if not _mac(opts['bssid']):
            raise ValueError('无线接入点地址无效')
        radio += '\nbssid=' + opts['bssid']
    return f"""[connection]
id=piper-wifi-{role}
uuid={_uid(role, mac)}
type=wifi
interface-name={dev}
autoconnect={autoconnect}
autoconnect-priority=900
autoconnect-retries=0

[wifi]
ssid={ssid}
{radio}
{identity}
powersave=2
security=802-11-wireless-security

[wifi-security]
key-mgmt=wpa-psk
proto=rsn;
pairwise=ccmp;
group=ccmp;
psk={key}

[ipv4]
method=manual
address1={IP[role]}/24
never-default=true
may-fail=false
ignore-auto-dns=true
ignore-auto-routes=true

[ipv6]
method=disabled
never-default=true
"""


def _dispatcher(port):
    """Match the exact uplink and connection. Refuse new subnet conflicts after reboot."""
    return f"""#!/usr/bin/python3 -I
# PiPER Wi-Fi secondary address
import ipaddress, json, os, subprocess, sys
from pathlib import Path
dev = '{port['name']}'
addr = '{IP["arm"]}/24'
if (sys.argv[1:] not in ([dev, 'up'], [dev, 'dhcp4-change'])
        or os.environ.get('CONNECTION_UUID') != '{port['uuid']}'
        or Path('/sys/class/net', dev, 'address').read_text().strip().lower() != '{port['mac']}'):
    sys.exit(0)
ip = '/usr/sbin/ip'
for route in json.loads(subprocess.check_output([ip, '-j', '-4', 'route', 'show', 'table', 'all'])):
    dst = route.get('dst', 'default')
    if dst not in ('default', '0.0.0.0/0') and ipaddress.ip_network(dst, strict=False).overlaps(ipaddress.ip_interface(addr).network):
        sys.exit(0)
subprocess.run([ip, '-4', 'address', 'add', addr, 'dev', dev], check=True)
"""


def files(role, plan):
    port = binding(plan, role)
    opts = plan['wifi']
    if role == 'arm' and opts['mode'] == 'lan':
        yield DISPATCHER, _dispatcher(port), 0o755
    else:
        if role == 'arm' and opts['mode'] == 'concurrent':
            yield from wifi_ap.files(opts['arm'], _uid(role,port['mac']), opts['_channel'])
        yield str(_path(role)), _keyfile(role, opts, port), 0o600
        if role == 'arm' and ap80.enabled(opts):
            yield from ap80.files(port, _uid(role, port['mac']))


def _addresses(run, dev):
    links = json.loads(run('ip', '-j', 'addr', 'show', 'dev', dev))
    if len(links) != 1 or links[0].get('master'):
        raise RuntimeError('无线网口不存在或已加入网桥')
    return [a for a in links[0]['addr_info'] if a['family'] != 'inet6' or a['scope'] != 'link']


def _occupied(run, role, dev, shared, owned, retiring=None):
    """An uplink can keep all its own addresses, but never claim an existing PiPER subnet."""
    has_address = False
    for addr in _addresses(run, dev):
        if addr['family'] == 'inet' and ipaddress.ip_address(addr['local']) in NET:
            if not owned or addr['local'] != IP[role] or addr['prefixlen'] != 24:
                raise RuntimeError('192.168.57.0/24 与无线网口地址冲突')
            has_address = True
        elif not shared:
            raise RuntimeError('无线网卡已有其他地址，请使用空闲网卡')
    for family in ('-4', '-6'):
        for row in json.loads(run('ip', '-j', family, 'route', 'show', 'table', 'all')):
            dst = row.get('dst', 'default')
            if dst in ('default', '0.0.0.0/0', '::/0'):
                if not shared and (row.get('dev') == dev or any(
                        hop.get('dev') == dev for hop in row.get('nexthops', []))):
                    raise RuntimeError('不能将上网连接改成专用热点或采集网口')
            elif family == '-4' and ipaddress.ip_network(dst, strict=False).overlaps(NET):
                allowed = ((has_address and row.get('dev') == dev) or
                           (retiring and retiring['present'] and row.get('dev') == retiring['name']))
                if not (allowed and not row.get('gateway') and not row.get('nexthops')
                        and dst in (str(NET), IP[role], str(NET.network_address), str(NET.broadcast_address))):
                    raise RuntimeError('192.168.57.0/24 与已有网络冲突')
    return has_address


def _prior_uplink(port, run):
    """Recognize our exact dispatcher, never a user-provided script at the same path."""
    path = Path(DISPATCHER)
    if path.is_symlink():
        raise RuntimeError('拒绝更改 WiFi 配置链接')
    if not path.exists():
        return None
    script = path.read_text()
    name = re.search(r"^dev = '([^']+)'$", script, re.M)
    mac = MAC.search(script)
    uid = UUID.search(script)
    if not (name and NAME.fullmatch(name[1]) and mac and _mac(mac[0]) and uid):
        raise RuntimeError('无法核实原 WiFi 配置')
    old = dict(name=name[1], mac=mac[0], uuid=uid[0])
    if script != _dispatcher(old):
        raise RuntimeError('原 WiFi 配置已被修改，未覆盖')
    if old['name'] == port['name'] or old['mac'] == port['mac']:
        raise RuntimeError('请为专用热点选择另一张空闲无线网卡')
    old['present'] = False
    if (_active(old['name'], run) == old['uuid']
            and devices._read(devices.NET/old['name']/'address').lower() == old['mac']):
        old['present'] = _occupied(run, 'arm', old['name'], True, True)
    return old


def _retire_uplink(old, journal, run):
    """Remove only the managed overlay, after the new radio and recovery state are validated."""
    if journal is None or journal.meta.get('wifi', {}).get('retiring') != old:
        raise RuntimeError('切换专用热点之前请重新确认部署和备份')
    path = Path(DISPATCHER)
    entry = journal.record(path)
    if entry.get('digest') != hashlib.sha256(_dispatcher(old).encode()).hexdigest():
        raise RuntimeError('原 WiFi 配置已变化，未移除')
    entry['generated'] = True
    journal.save()
    path.unlink()
    if old['present']:
        if (_active(old['name'], run) != old['uuid']
                or devices._read(devices.NET/old['name']/'address').lower() != old['mac']):
            raise RuntimeError('上网网卡已改变，取消切换')
        run('ip', '-4', 'address', 'del', IP['arm'] + '/24', 'dev', old['name'])


def preflight(role, plan, run):
    """Recheck immediately before writing. Return only non-secret rollback metadata."""
    port = binding(plan, role)
    opts = plan['wifi']
    dev, mac = port['name'], port['mac']
    if role == 'arm' and opts['mode'] == 'concurrent':
        parent = opts['arm']
        matches = [p for p in scan(role) if p['name']==parent['name'] and p['mac']==parent['mac']]
        if len(matches)!=1 or not usable(role,matches[0],'concurrent') or matches[0]['uuid']!=parent['uuid']:
            raise RuntimeError('并发热点需要一张已连接上网且支持 AP 的无线网卡')
        opts['_channel'] = wifi_ap.inspect(parent,run)
        uid = _uid(role,mac)
        for path,content,_ in files(role,plan):
            p=Path(path)
            if p.is_symlink() or (p.exists() and p.read_text()!=content):
                raise RuntimeError('发现已有热点配置，请先核对或回退上一次部署')
        retiring = _prior_uplink(port,run)
        _occupied(run,role,parent['name'],True,bool(retiring))
        info = {k:parent[k] for k in ('name','mac','uuid')}
        return dict(name=dev,mac=mac,uuid=uid,previous='',shared=False,present=False,
                    retiring=retiring,parent=info,channel=opts['_channel'])
    shared = role == 'arm' and opts['mode'] == 'lan'
    matches = [p for p in scan(role) if p['name'] == dev and p['mac'] == mac]
    if len(matches) != 1 or not usable(role, matches[0], opts['mode']):
        raise RuntimeError('无线网卡已变更、被占用或未就绪，请重新搜索')
    live = matches[0]
    if shared and (port.get('uuid') != live['uuid'] or live['ssid'] != opts['ssid']
                   or opts.get('bssid') and live.get('bssid') != opts['bssid']):
        raise RuntimeError('ARM 上网热点已变化，请重新确认网络')
    path = Path(DISPATCHER) if shared else _path(role)
    uid = _uid(role, mac)
    if path.is_symlink():
        raise RuntimeError('无线配置路径不应是符号链接')
    if path.exists():
        marker = _dispatcher(port) if shared else f'[connection]\nid=piper-wifi-{role}\nuuid={uid}\n'
        if not path.read_text().startswith(marker):
            raise RuntimeError('已有其他无线配置，未覆盖 ' + str(path))
    if shared and _path(role).exists():
        raise RuntimeError('已有另一种热点配置，请先回退旧的 WiFi 部署')
    retiring = _prior_uplink(port, run) if role == 'arm' and not shared else None
    previous = live['uuid'] if live['connected'] else ''
    owned = path.exists() and (shared or previous == uid)
    present = _occupied(run, role, dev, shared, owned, retiring)
    state = dict(name=dev, mac=mac, uuid=uid, shared=shared, previous=previous,
                 present=present, retiring=retiring)
    if role == 'arm' and ap80.enabled(opts):
        ap80.preflight(port, uid, run)
        state.update(ap80=True, previous_ap80=bool(live.get('host_ap80')))
    elif role == 'arm' and (live.get('host_ap80') or ap80.UNIT.exists()):
        raise RuntimeError('已有独立 80 MHz 热点，请先回退后再更换模式')
    return state


def _active(dev, run):
    return run('nmcli', '-g', 'GENERAL.CON-UUID', 'device', 'show', dev, check=False)


def verify(role, plan, run):
    """Verify the bound local link. Peer reachability is checked after both sides activate."""
    port = binding(plan, role)
    dev = port['name']
    shared = role == 'arm' and plan['wifi']['mode'] == 'lan'
    if role == 'arm' and plan['wifi']['mode'] == 'concurrent':
        parent = plan['wifi']['arm']
        if (_active(parent['name'],run) != parent['uuid']
                or devices._read(devices.NET/parent['name']/'address').lower()!=parent['mac']):
            raise RuntimeError('主机上网连接发生了变化')
    uid = port['uuid'] if shared else _uid(role, port['mac'])
    dedicated = ap80.enabled(plan['wifi'])
    if ((not (role == 'arm' and dedicated) and _active(dev, run) != uid)
            or devices._read(devices.NET/dev/'address').lower() != port['mac']):
        raise RuntimeError('无线设备或已连接的网络与配对不一致')
    peer = IP['cat' if role == 'arm' else 'arm']
    route = json.loads(run('ip', '-j', '-4', 'route', 'get', peer))
    if (len(route) != 1 or route[0].get('dev') != dev or route[0].get('gateway')
            or route[0].get('prefsrc') != IP[role]):
        raise RuntimeError('未建立正确的 WiFi 采集路由')
    if dedicated:
        port['verified_ap80'] = ap80.verify(role, port, run)
    return port


def activate(role, plan, run, *, wait=True, journal=None):
    """Apply after files() have been installed. No Wi-Fi disconnect or global NM reload."""
    state = preflight(role, plan, run)
    dev, uid = state['name'], state['uuid']
    if state['retiring']:
        _retire_uplink(state['retiring'], journal, run)
        if not state.get('parent'):
            _occupied(run, role, dev, False, False)
    if state.get('parent'):
        wifi_ap.start(state['parent'],uid,state['channel'],run)
    elif state.get('ap80'):
        ap80.activate(run)
    elif state['shared']:
        if not state['present']:
            run('ip', '-4', 'address', 'add', IP[role] + '/24', 'dev', dev)
    else:
        try:
            run('nmcli', 'connection', 'load', str(_path(role)))
            if run('nmcli', '-g', 'connection.uuid', 'connection', 'show', 'uuid', uid) != uid:
                raise RuntimeError('NetworkManager 未加载无线连接')
            if _active(dev, run) not in ('', '--', uid):
                raise RuntimeError('网卡正用于其他网络')
            run('nmcli', '-w', '22' if wait else '0', 'connection', 'up', 'uuid', uid,
                'ifname', dev, timeout=28)
        except (RuntimeError, subprocess.TimeoutExpired):
            # NM errors can include profile details. Never echo them into the installer log.
            raise RuntimeError('WiFi 连接未建立，请检查网卡是否空闲、热点与密码是否正确') from None
    if wait or state['shared']:
        verify(role, plan, run)
    return {}


def deactivate(role, plan, run, state=None):
    """Undo only bindings created by this operation. Leave wired management alone."""
    if state is None:
        state = plan['wifi']
    dev = state['name']
    if state.get('parent'):
        return wifi_ap.stop(state['parent'],state['uuid'],run)
    if state['shared']:
        if (not state['present'] and _active(dev, run) == state['previous']
                and devices._read(devices.NET/dev/'address').lower() == state['mac']
                and any(a['local'] == IP[role] and a['prefixlen'] == 24 for a in _addresses(run, dev))):
            run('ip', '-4', 'address', 'del', IP[role] + '/24', 'dev', dev)
    elif _active(dev, run) == state['uuid']:
        run('nmcli', '-w', '10', 'connection', 'down', 'uuid', state['uuid'], timeout=15)


def restore(role, state, run):
    """After the journal restored files, reactivate only a previous PiPER-owned profile."""
    if state['shared']:
        return
    if state.get('ap80'):
        ap80.release(state, run)
    run('nmcli', 'connection', 'reload')
    if (not state.get('previous_ap80') and state['previous'] == state['uuid'] and _path(role).exists()
            and _active(state['name'], run) in ('', '--')):
        run('nmcli', '-w', '0', 'connection', 'up', 'uuid', state['uuid'], 'ifname', state['name'])
    old = state.get('retiring')
    if (role == 'arm' and old and old['present'] and Path(DISPATCHER).is_file()
            and Path(DISPATCHER).read_text() == _dispatcher(old)
            and _active(old['name'], run) == old['uuid']
            and devices._read(devices.NET/old['name']/'address').lower() == old['mac']
            and not _occupied(run, role, old['name'], True, True)):
        run('ip', '-4', 'address', 'add', IP[role] + '/24', 'dev', old['name'])
