"""Same-channel STA + AP. Also installed as a standalone, root-owned boot helper."""
from collections import Counter
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import sys
import time

AP = 'piperap0'
PROGRAM = '/usr/local/libexec/piper-wifi-ap.py'
DISPATCHER = '/etc/NetworkManager/dispatcher.d/93-piper-wifi-ap'
PROFILE = '/etc/NetworkManager/system-connections/piper-wifi-arm.nmconnection'
MARKER = Path('/run/piper-wifi-ap.json')
NET = Path('/sys/class/net')


def virtual(parent):
    # A distinct, locally administered unicast MAC, deterministic for a paired STA.
    mac = bytearray.fromhex(parent['mac'].replace(':',''))
    mac[0] |= 2
    mac[-1] ^= 1
    return dict(name=AP, mac=mac.hex(':'))


def channel(info, link, types):
    """The same combination must permit all existing interfaces plus one AP."""
    if types.count('managed') != 1 or any(t not in ('managed','P2P-device') for t in types):
        raise RuntimeError('此无线网卡已有其他虚拟接口，无法安全添加热点')
    counts = Counter(types + ['AP'])
    for line in re.findall(r'\*\s*(#\{[^*]*?#channels\s*<=\s*\d+)', info):
        total = re.search(r'total\s*<=\s*(\d+)',line)
        if not total or int(total[1]) < sum(counts.values()) or int(line.split('<=')[-1]) < 1:
            continue
        allowed = set()
        for group, limit in re.findall(r'#\{([^}]+)\}\s*<=\s*(\d+)',line):
            modes = {name.strip() for name in group.split(',')}
            if sum(counts[t] for t in modes) > int(limit):
                break
            allowed |= modes
        else:
            if set(counts) <= allowed:
                break
    else:
        raise RuntimeError('网卡未声明可同时保留当前连接并开热点，请使用独立网卡或当前 WiFi')
    freq = re.search(r'^\s*freq:\s*(\d+)(?:\.0+)?\s*$',link,re.M)
    if not freq:
        raise RuntimeError('未获得正在使用的无线信道')
    row = re.search(r'^\s*\*\s*'+freq[1]+r'(?:\.0+)? MHz \[(\d+)\]([^\n]*)',info,re.M)
    if (not row or re.search(r'disabled|radar|no IR|no[- ]ibss|passive|dfs|no 20MHz',row[2],re.I)
            or not (2412 <= int(freq[1]) <= 2472 or 5180 <= int(freq[1]) <= 5825)):
        raise RuntimeError('当前无线信道不可启动同频热点，未调整上网连接')
    return int(row[1])


def _iw(run,*args):
    try:
        return run('iw',*args,timeout=5)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        raise RuntimeError('无线并发热点需要安装 iw，并确认驱动支持虚拟接口') from None


def _snapshot(port,run):
    dev = port['name']
    if (run('nmcli','-g','GENERAL.CON-UUID','device','show',dev) != port['uuid']
            or (NET/dev/'address').read_text().strip().lower() != port['mac']):
        raise RuntimeError('上网连接已变化，取消并发热点')
    links = json.loads(run('ip','-j','-4','address','show','dev',dev))
    ips = sorted(a['local'] for a in links[0]['addr_info'] if a['family']=='inet'
                 and a['local'] != '192.168.57.1')
    if not ips or links[0].get('master'):
        raise RuntimeError('无法确认主机上网地址')
    routes = {}
    for fam in ('-4','-6'):
        rows = json.loads(run('ip','-j',fam,'route','show','default'))
        routes[fam] = [{k:r.get(k) for k in ('dev','gateway','table','metric','nexthops')} for r in rows]
    return ips, routes


def inspect(port,run):
    dev = port['name']
    _snapshot(port,run)
    phy = (NET/dev/'phy80211').resolve().name
    if not re.fullmatch('phy[0-9]+',phy):
        raise RuntimeError('未找到无线物理设备')
    listing = _iw(run,'dev')
    block = re.search(r'^phy#'+phy[3:]+r'\s*\n(.*?)(?=^phy#|\Z)',listing,re.M|re.S)
    if not block or (NET/AP).exists() or any(
            p.read_text().strip().lower() == virtual(port)['mac'] for p in NET.glob('*/address')):
        raise RuntimeError('并发热点接口或 MAC 地址已占用，请核对原有热点配置')
    types = re.findall(r'^\s*type\s+(\S+)',block[1],re.M)
    return channel(_iw(run,'phy',phy,'info'),_iw(run,'dev',dev,'link'),types)


def files(parent, uid, ch):
    """No secrets in dispatcher arguments. Activation belongs to the exact paired STA."""
    yield PROGRAM, Path(__file__).read_text(), 0o755
    yield DISPATCHER, f"""#!/bin/sh
# PiPER concurrent hotspot
[ "$1" = "{parent['name']}" ] && [ "$2" = up ] && [ "$CONNECTION_UUID" = "{parent['uuid']}" ] || exit 0
exec /usr/bin/systemd-run --quiet --no-block --collect --unit=piper-wifi-ap \\
    /usr/bin/python3 -I {PROGRAM} {parent['name']} {parent['mac']} {parent['uuid']} {uid} {ch}
""", 0o755


def _identity(port):
    vif = NET/AP
    if (vif/'phy80211').resolve() != (NET/port['name']/'phy80211').resolve():
        raise RuntimeError('热点不属于配对网卡，未操作')
    return dict(mac=(vif/'address').read_text().strip().lower(),
                ifindex=(vif/'ifindex').read_text().strip())


def stop(port,uid,run):
    """Never delete an interface by name alone, even after an interrupted installation."""
    if not MARKER.exists() or not (NET/AP).exists():
        return
    identity = _identity(port)
    if (json.loads(MARKER.read_text()) != dict(identity, uuid=uid)
            or identity['mac'] != virtual(port)['mac']):
        raise RuntimeError('热点接口身份已改变，保留现有连接')
    current = run('nmcli','-g','GENERAL.CON-UUID','device','show',AP,check=False)
    if current == uid:
        run('nmcli','-w','8','connection','down','uuid',uid,check=False)
    elif current not in ('','--'):
        raise RuntimeError('热点接口已被其他网络占用')
    if (NET/AP).exists() and _identity(port) == identity:
        _iw(run,'dev',AP,'del')
    MARKER.unlink(missing_ok=True)


def start(port,uid,ch,run):
    """No action ever changes the parent interface, its channel or its NM profile."""
    if inspect(port,run) != ch:
        raise RuntimeError('上网信道已变化，未切换热点')
    for row in json.loads(run('ip','-j','-4','route','show','table','all')):
        dst = row.get('dst','default')
        if dst not in ('default','0.0.0.0/0') and ipaddress.ip_network(dst, strict=False).overlaps(
                ipaddress.ip_network('192.168.57.0/24')):
            raise RuntimeError('无线采集网段冲突')
    before = _snapshot(port,run)
    mac = virtual(port)['mac']
    _iw(run,'dev',port['name'],'interface','add',AP,'type','__ap','addr',mac)
    identity = _identity(port)
    if identity['mac'] != mac:
        _iw(run,'dev',AP,'del')
        raise RuntimeError('驱动不支持为虚拟热点分配独立 MAC')
    MARKER.write_text(json.dumps(dict(identity, uuid=uid)))
    try:
        if before != _snapshot(port,run):
            raise RuntimeError('原上网连接发生变化')
        run('nmcli','connection','load',PROFILE)
        for _ in range(20):
            state = run('nmcli','-g','GENERAL.STATE','device','show',AP,check=False)
            if state.startswith('30'):
                break
            time.sleep(.15)
        else:
            raise RuntimeError('NetworkManager 未接管虚拟接口')
        run('nmcli','-w','18','connection','up','uuid',uid,'ifname',AP,timeout=22)
        ap_info = _iw(run,'dev',AP,'info')
        if (before != _snapshot(port,run) or _identity(port) != identity
                or not re.search(r'\btype AP\b',ap_info)
                or not re.search(r'\bchannel '+str(ch)+r'\b',ap_info)):
            raise RuntimeError('未能在保持上网连接的条件下建立同频热点')
    except Exception:
        stop(port,uid,run)
        raise RuntimeError('启动并发热点失败，已撤销虚拟接口') from None


def _run(*cmd, timeout=10, check=True):
    return subprocess.run(cmd, text=True, capture_output=True, check=check, timeout=timeout).stdout.strip()


if __name__ == '__main__':
    name,mac,parent_uid,uid,ch = sys.argv[1:]
    start(dict(name=name,mac=mac,uuid=parent_uid),uid,int(ch),_run)
