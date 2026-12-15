"""Provision the verified point-to-point Ethernet pair. No gateway, routing or DNS."""
import ipaddress
import hashlib
import json
from pathlib import Path
import uuid

from . import devices, direct

SUBNET = ipaddress.IPv4Network('192.168.1.0/24')
TEMP = {'arm':direct.LOCAL, 'cat':direct.HOST}
OTHER = {'arm':'cat', 'cat':'arm'}


def uid(role, mac):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'piper:ethernet:'+role+':'+mac))


def profile(role, port):
    dev, mac = port['name'], port['mac']
    return f"""[connection]
id=piper-gigabit-{role}
uuid={uid(role,mac)}
type=ethernet
interface-name={dev}
autoconnect=true
autoconnect-priority=990

[ethernet]
mac-address={mac}
cloned-mac-address=preserve

[ipv4]
method=manual
address1={devices.LAN_IP[role]}/24
never-default=true
may-fail=false
ignore-auto-dns=true
ignore-auto-routes=true

[ipv6]
method=link-local
never-default=true
"""


def check_routes(rows, dev, installed):
    for r in rows:
        dst = r.get('dst','default')
        if dst in ('default','0.0.0.0/0','::/0'):
            if dev == r.get('dev') or any(n.get('dev')==dev for n in r.get('nexthops',[])):
                raise RuntimeError('不能更改上网网口')
            continue
        if ':' not in dst and ipaddress.IPv4Network(dst,strict=False).overlaps(SUBNET):
            if not installed or dev != r.get('dev') or r.get('gateway'):
                raise RuntimeError('192.168.1.0/24 与已有网络冲突，未更改网卡')


def route(peer, run):
    rows = json.loads(run('ip','-j','-4','route','get',peer,check=False) or '[]')
    return rows[0] if len(rows)==1 else {}


def connected(dev, run):
    r = route(devices.LAN_IP['cat'],run)
    return (r.get('dev')==dev and r.get('prefsrc')==devices.LAN_IP['arm']
            and not r.get('gateway'))


def inspect(role, installed, run, *, dev='', peer_mac=''):
    addresses = devices.LAN_IP if installed else TEMP
    local, peer = addresses[role], addresses[OTHER[role]]
    r = route(peer, run)
    if (not r.get('dev') or r.get('gateway') or r.get('prefsrc')!=local
            or dev and r['dev']!=dev):
        raise RuntimeError('管理连接与所选千兆网线不一致')
    dev = r['dev']
    ports = [p for p in devices.scan()['ethernet'] if p['name']==dev]
    if len(ports)!=1:
        raise RuntimeError('未识别到独立的以太网口 '+dev)
    port = devices.lan_binding({'ethernet':{role:ports[0]}},role)
    links = json.loads(run('ip','-j','addr','show','dev',dev))
    if len(links)!=1 or links[0].get('master'):
        raise RuntimeError('不能将网桥成员用于直连采集')
    ips = [a for a in links[0]['addr_info'] if a['family']!='inet6' or a['scope']!='link']
    if len(ips)!=1 or ips[0]['local']!=local or ips[0]['prefixlen']!=24:
        raise RuntimeError('网口已有其他用途或未配置专用地址 '+dev)
    for family in ('-4','-6'):
        check_routes(json.loads(run('ip','-j',family,'route','show','table','all')),dev,installed)
    if peer_mac:
        neighbors=json.loads(run('ip','-j','-4','neigh','show','to',peer,'dev',dev))
        if len(neighbors)!=1 or neighbors[0].get('lladdr','').lower()!=peer_mac:
            raise RuntimeError('千兆网线对端 MAC 不匹配')
    return port


def verify(plan, role, run, *, installed=True):
    port = devices.lan_binding(plan, role)
    peer = devices.lan_binding(plan, OTHER[role])
    live = inspect(role,installed,run,dev=port['name'],peer_mac=peer['mac'])
    if live['mac']!=port['mac']:
        raise RuntimeError('直连网卡已变更，请重新连接')
    return port


def prepare(journal, role, plan, run):
    port=verify(plan,role,run,installed=False)
    dev,mac=port['name'],port['mac']
    path=Path(devices.NM)/('piper-gigabit-'+role+'.nmconnection')
    text=profile(role,port)
    if path.exists() and path.read_text()!=text:
        raise RuntimeError('已存在其他千兆网卡配置，未覆盖 '+str(path))
    previous=direct._current(dev)
    if role=='arm':
        state=json.loads((direct.STATE/'active.json').read_bytes())
        if state['tag']!=journal.tag or state['interface']!=dev or state['uuid']!=previous:
            raise RuntimeError('临时管理连接发生变化')
        previous=state['previous']
    journal.meta['lan']=dict(interface=dev,mac=mac,uuid=uid(role,mac),previous=previous)
    journal.save()
    journal.write(path,text,0o600,(0,0))
    run('nmcli','connection','load',path)
    if run('nmcli','-g','connection.uuid','connection','show','uuid',uid(role,mac))!=uid(role,mac):
        raise RuntimeError('NetworkManager 没有加载新的千兆网线配置')
    return {}


def activate(journal, role, run):
    data=journal.meta['lan']
    dev=data['interface']
    if direct._port(dev)!=data['mac']:
        raise RuntimeError('网卡已更换，终止切换')
    cmd=['/usr/bin/nmcli','-w','15','connection','up','uuid',data['uuid'],'ifname',dev]
    if role=='cat':
        # Finish the authenticated SSH request and release its staging directory first.
        run('systemd-run','--quiet','--collect','--on-active=3s','--timer-property=AccuracySec=100ms',
            '--unit=piper-lan-'+journal.tag,*cmd)
    else:
        run(*cmd,timeout=20)
    return {}


def deferred(journal):
    return [path for path,item in journal.meta['files'].items()
            if path in (devices.NM+'piper-gigabit-arm.nmconnection',
                        devices.NM+'piper-gigabit-cat.nmconnection')
            and not item['backup'] and item.get('installed')]


_RELEASE = """
import hashlib,sys,subprocess
from pathlib import Path
dev,mac,uid,previous,path,digest=sys.argv[1:]
def nm(*args):
    return subprocess.check_output(['/usr/bin/nmcli',*args],text=True).strip()
file=Path(path)
if (file.is_symlink() or hashlib.sha256(file.read_bytes()).hexdigest()!=digest
        or (Path('/sys/class/net')/dev/'address').read_text().strip().lower()!=mac):
    sys.exit('Network profile or adapter changed during rollback')
active=nm('-g','GENERAL.CON-UUID','device','show',dev)
nm('-w','10','connection','delete','uuid',uid)
if active==uid and previous and previous in nm('-g','UUID','connection','show').splitlines():
    if nm('-g','GENERAL.CON-UUID','device','show',dev) in ('','--'):
        nm('-w','0','connection','up','uuid',previous,'ifname',dev)
"""


def restore(journal, run):
    data=journal.meta.get('lan')
    paths=deferred(journal)
    if not data or not paths:
        return {}
    path,=paths
    if not Path(path).exists():
        return {}
    digest=journal.meta['files'][path]['installed']
    if Path(path).is_symlink() or hashlib.sha256(Path(path).read_bytes()).hexdigest()!=digest:
        raise RuntimeError('千兆网口配置已被修改，保留当前连接')
    run('systemd-run','--quiet','--collect','--on-active=6s','--timer-property=AccuracySec=100ms',
        '--unit=piper-lan-restore-'+journal.tag,'/usr/bin/python3','-I','-c',_RELEASE,
        data['interface'],data['mac'],data['uuid'],data['previous'],path,digest)
    return {'scheduled':True}
