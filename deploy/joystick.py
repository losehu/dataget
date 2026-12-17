"""X1W provisioning. Only the public halves of two purpose-specific keys leave ARM."""
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
import uuid

from . import devices, layout, transport

DEFAULT_HOST = '192.168.99.106'
DEFAULT_CIDR = '192.168.99.238/24'
MANAGED = '.config/piper-x1w'
PROFILE = 'piper-x1w-direct'
LINK_FILE = '/etc/NetworkManager/system-connections/'+PROFILE+'.nmconnection'
PUBLIC = re.compile(r'ssh-ed25519 [A-Za-z0-9+/]{65,100}={0,2}')


def relay_profiles(request):
    primary=devices.profile(request)
    names=request.get('relay_profiles',[primary])
    if (not isinstance(names,list) or not names or names[0]!=primary
            or any(not isinstance(n,str) or n not in devices.LINK_IPS for n in names)
            or len(names)!=len(set(names))):
        raise ValueError('底盘手柄转发链路无效')
    return names


def target(options):
    """Validate before assembling a key restriction, SSH command or NM profile."""
    profile = devices.profile(options)
    host = ipaddress.IPv4Address(transport.host_ip(options.get('ipc_host',DEFAULT_HOST)))
    cidr = ipaddress.IPv4Interface(options.get('ipc_cidr',DEFAULT_CIDR))
    user = options.get('ipc_user','galileo')
    interface = options.get('ipc_interface','').strip()
    if not layout.USER.fullmatch(user) or user=='root':
        raise ValueError('请填写工控机普通用户名')
    if interface and (not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}',interface)
                      or interface in ('lo','usb0','piperusb0')):
        raise ValueError('请填 Cat 的独立有线网口，或留空自动选择')
    # Keep the USB network reserved even when this installation uses Ethernet.
    protected = [devices.USB_IP, devices.WIFI_IP]
    if profile == 'ethernet':
        protected.append(devices.LAN_IP)
    if (host not in cidr.network or host==cidr.ip or not 8<=cidr.network.prefixlen<=30
            or not cidr.network.is_private
            or any(cidr.network.overlaps(ipaddress.ip_network(ips['arm']+'/24', strict=False))
                   for ips in protected)
            or any(ip in (cidr.network.network_address,cidr.network.broadcast_address) for ip in (host,cidr.ip))):
        raise ValueError('工控机与 Cat 有线地址须在同一私有网段，不能与采集或 USB 网段重叠或使用相同地址')
    cfg = dict(ipc_host=str(host),ipc_cidr=str(cidr),cat_ip=str(cidr.ip),
               ipc_user=user,ipc_interface=interface)
    if profile == 'ethernet':
        cfg['connection_profile'] = profile
    return cfg


def route_info(run, host):
    family = '-6' if ':' in host else '-4'
    rows = json.loads(run('ip','-j',family,'route','get',host,check=False) or '[]')
    return rows[0] if len(rows)==1 else {}


def configure_network(journal, opts, management, run):
    """Reuse a correct wired route, otherwise configure one free port with no gateway."""
    cfg = target(opts)
    host, source, chosen = cfg['ipc_host'],cfg['cat_ip'],cfg['ipc_interface']
    if management:
        management = ipaddress.ip_address(management)
        if management in ipaddress.ip_interface(cfg['ipc_cidr']).network:
            raise RuntimeError('手柄地址与部署管理连接冲突，未修改手柄网络')
    ports = {row['name']:row for row in devices.scan()['ethernet']
             if row['name'] not in ('lo','usb0','piperusb0') and row['carrier']}
    # Exclude both paths before considering an already configured IPC route.
    # The upload may still be using a different management interface.
    if devices.profile(cfg) == 'ethernet':
        capture = route_info(run, devices.LAN_IP['arm'])
        if (capture.get('dev') not in ports or capture.get('gateway')
                or capture.get('prefsrc') != devices.LAN_IP['cat']):
            raise RuntimeError('无法确认 Cat 到 ARM 的千兆采集网口，未修改手柄网络')
        ports.pop(capture['dev'])
    if management:
        protected = route_info(run, str(management)).get('dev')
        if not protected:
            raise RuntimeError('无法确认部署管理网口，未修改手柄网络')
        ports.pop(protected, None)
    route = route_info(run,host)
    if route.get('dev') and route['dev'] not in ports and not route.get('gateway'):
        raise RuntimeError('手柄目标已直连其他受保护的网口，未修改手柄网络')
    if (route.get('dev') in ports and not route.get('gateway') and route.get('prefsrc')==source
            and (not chosen or route.get('dev')==chosen)):
        return dict(cfg,ipc_interface=route['dev'])
    choices = []
    for dev in ports:
        if chosen and dev!=chosen:
            continue
        if run('ip','-4','route','show','default','dev',dev):
            continue
        addresses = run('ip','-4','-o','addr','show','dev',dev,'scope','global')
        if not addresses:
            choices.append(dev)
    if len(choices)!=1:
        raise RuntimeError('请接好 Cat 到工控机的专用网线，核对网口和地址。多口时请指定网口，不能覆盖管理口、默认路由或其他已配置地址')
    dev = choices[0]
    uid = str(uuid.uuid5(uuid.NAMESPACE_DNS,'piper.x1w.'+dev))
    previous = run('nmcli','-g','GENERAL.CON-UUID','device','show',dev,check=False)
    text = ('[connection]\nid='+PROFILE+'\nuuid='+uid+'\ntype=ethernet\ninterface-name='+dev+
            '\nautoconnect=true\nautoconnect-priority=100\n\n[ipv4]\nmethod=manual\naddress1='+
            cfg['ipc_cidr']+'\nnever-default=true\nmay-fail=false\ndad-timeout=1200\n\n[ipv6]\nmethod=disabled\n')
    journal.meta['ipc_network']=dict(dev=dev,uuid=uid,previous=previous)
    journal.save()
    journal.write(LINK_FILE,text,0o600)
    run('nmcli','connection','reload')
    run('nmcli','-w','15','connection','up','uuid',uid,'ifname',dev)
    check = route_info(run,host)
    if check.get('gateway') or check.get('dev')!=dev or check.get('prefsrc')!=source:
        raise RuntimeError('手柄专用链路未生效，请核对 IP 或冲突的网段')
    return dict(cfg,ipc_interface=dev)


def undo_network(journal, run, *, restored=False):
    net=journal.meta.get('ipc_network')
    if not net:
        return
    if not restored:
        current=run('nmcli','-g','GENERAL.CON-UUID','device','show',net['dev'],check=False)
        if current==net['uuid']:
            run('nmcli','connection','down','uuid',current)
            net['deactivated']=True
            journal.save()
    elif net.get('deactivated') and re.fullmatch('[a-fA-F0-9-]{36}',net['previous']):
        run('nmcli','-w','15','connection','up','uuid',net['previous'],'ifname',net['dev'])


def material(home, owner, journal, key_name, run):
    # Generate in root's private transaction directory, then copy only to the ARM user's home.
    dest=home/MANAGED/key_name
    if not dest.exists():
        with tempfile.TemporaryDirectory(dir=journal.folder) as temp:
            key=Path(temp)/'id'
            run('ssh-keygen','-q','-t','ed25519','-N','','-f',key)
            journal.write(dest,key,0o600,owner)
    if dest.is_symlink() or dest.stat().st_uid!=owner[0] or dest.stat().st_mode & 0o077:
        raise RuntimeError('手柄专用密钥权限或所有者异常')
    pub=' '.join(run('ssh-keygen','-y','-P','','-f',dest).split()[:2])
    if not PUBLIC.fullmatch(pub):
        raise RuntimeError('手柄专用公钥格式错误')
    return pub


def arm_install(journal, home, owner, request, run, owner_dir):
    cfg=target(request)
    names=relay_profiles(request)
    for key in ('cat_key','ipc_key'):
        if not PUBLIC.fullmatch(request[key]):
            raise ValueError('主机公钥格式无效')
    layout.account(request['cat_user'],'/home/'+request['cat_user'])
    directory=home/MANAGED
    owner_dir(directory,owner)
    pubs={name:material(home,owner,journal,name,run) for name in ('relay','feed')}
    if pubs['relay']==pubs['feed']:
        raise RuntimeError('跳板和手柄源不能共用私钥')
    hosts = ''.join(devices.LINK_IPS[n]['cat']+' '+request['cat_key']+'\n' for n in names)
    hosts += cfg['ipc_host']+' '+request['ipc_key']+'\n'
    journal.write(directory/'hosts',hosts,0o600,owner)
    proxy=f'/usr/bin/ssh -F {directory}/ssh_config -T x1w-cat-jump'
    if len(names)>1:
        # Read the saved capture profile on each connection, including reconnects.
        # The profile selects an alias, never an arbitrary host or shell command.
        cfg['relay_profiles']=names
        proxy=f'/usr/bin/python3 -I -B {directory}/relay.py'
        journal.write(directory/'relay.py', Path(__file__).with_name('joystick_relay.py'),0o600,owner)
    ssh = f"""Host x1w-ipc-feed
    HostName {cfg['ipc_host']}
    User {cfg['ipc_user']}
    IdentityFile {directory}/feed
    ProxyCommand {proxy}
"""
    for name in names:
        jump=devices.LINK_IPS[name]
        alias='x1w-cat-'+name if len(names)>1 else 'x1w-cat-jump'
        ssh+=f"""

Host {alias}
    HostName {jump['cat']}
    User {request['cat_user']}
    BindAddress {jump['arm']}
    IdentityFile {directory}/relay
"""
    ssh+=f"""
Host *
    BatchMode yes
    IdentitiesOnly yes
    RequestTTY no
    ForwardAgent no
    ClearAllForwardings yes
    ConnectTimeout 8
    UserKnownHostsFile {directory}/hosts
    GlobalKnownHostsFile /dev/null
    StrictHostKeyChecking yes
    HostKeyAlgorithms ssh-ed25519
    ServerAliveInterval 5
    ServerAliveCountMax 2
"""
    journal.write(directory/'ssh_config',ssh,0o600,owner)
    journal.write(directory/'connection.json',cfg,0o600,owner)
    return pubs


def relay_authorization(journal, home, owner, request, owner_dir):
    cfg=target(request)
    names=relay_profiles(request)
    pub=request['relay']
    if not PUBLIC.fullmatch(pub):
        raise ValueError('无效跳板公钥')
    if not os.access('/usr/bin/nc',os.X_OK):
        raise RuntimeError('Cat 缺少 netcat-openbsd。请使用完整部署或安装该系统包')
    owner_dir(home/'.ssh',owner)
    if (home/'.ssh').stat().st_mode & 0o022:
        raise RuntimeError('Cat 的 ~/.ssh 可被其他账户写入，请先核对权限')
    auth=home/'.ssh/authorized_keys'
    lines=auth.read_text().splitlines() if auth.exists() else []
    label='piper-install-x1w-'+request['pair_id']
    if not re.fullmatch('[a-f0-9]{16}',request['pair_id']):
        raise ValueError('无效配对编号')
    sources = '(?:'+'|'.join(re.escape(ips['arm']) for ips in devices.LINK_IPS.values())+')'
    managed=re.compile(r'restrict,from="'+sources+'(?:,'+sources+r'){0,2}'+
        r'",command="/usr/bin/nc -4 -s [0-9.]+ -w 20 [0-9.]+ 22" '+PUBLIC.pattern+' '+re.escape(label))
    lines=[line for line in lines if not managed.fullmatch(line)]
    if any(pub.split()[1] in row.split() for row in lines if not row.lstrip().startswith('#')):
        raise RuntimeError('跳板公钥已有其他授权，请先核对，未作更改')
    command=f"/usr/bin/nc -4 -s {cfg['cat_ip']} -w 20 {cfg['ipc_host']} 22"
    allowed=','.join(devices.LINK_IPS[n]['arm'] for n in names)
    lines.append(f'restrict,from="{allowed}",command="{command}" {pub} {label}')
    journal.write(auth,'\n'.join(lines)+'\n',0o600,owner)


def configure_base(current, plan):
    result=dict(current,enabled=bool(plan['base']))
    if plan['base']:
        result['require_for_record']=True
        if plan.get('pair_joystick'):
            config=str(Path(plan['arm_home'])/MANAGED/'ssh_config')
            result.update(source_command=['/usr/bin/ssh','-F',config,'-T','x1w-ipc-feed'],
                          source={},expected_hz=50,heartbeat_s=2.0)
            result.pop('_链路',None)
    return result


def probe_local_ring(timeout=70., duration=1.):
    """Check an already provisioned Cat reader without starting a second IPC feed."""
    import sys
    sys.path.insert(0, str(Path.home()/layout.NODE))
    try:
        from base_local import Reader
    finally:
        sys.path.pop(0)
    reader = Reader()
    try:
        first = None
        until = time.monotonic()+timeout
        while time.monotonic() < until:
            data = reader.status()
            now = time.monotonic()
            if not data['fresh'] or not 40 <= data['hz'] <= 60:
                first = None
            elif first is None:
                first = (now, data)
            elif now-first[0] >= duration:
                previous = first[1]
                if (data['lines'] - previous['lines'] >= max(3, 30*duration)
                        and data['restarts'] == previous['restarts']
                        and data['rejected'] == previous['rejected']
                        and data['latency_max_ms'] <= 300):
                    return dict(hz=data['hz'], lines=data['lines'])
                first = None
            time.sleep(.1)
        raise RuntimeError('RK3588 未收到稳定的本地手柄数据，请检查工控机和直连网线')
    finally:
        reader.close()


def probe(home, timeout=24, *, duration=1., board=None):
    """Exercise the same SSH, IPC parser and clock mapping as production, in private memory."""
    script=home/layout.DOOR/'base_feed.py'
    cfg=layout.json_at(script.with_name('base_velocity.json'))
    if not cfg.get('enabled'):
        raise RuntimeError('底盘采集配置没有启用')
    if cfg.get('source_mode') == 'cat_local':
        if board is None:
            raise RuntimeError('直采模式需要连接 RK3588 才能检查手柄流')
        response = board.py('-c', 'import json; from deploy.joystick import probe_local_ring; '
                            'print(json.dumps(probe_local_ring()))', timeout=78)
        return json.loads(response)
    with tempfile.TemporaryDirectory(prefix='piper-feed-check-') as d:
        tmp=Path(d)
        status=tmp/'status.json'
        settings=tmp/'settings.json'
        cfg.update(status_path=str(status),shm_path=str(tmp/'test.shm'))
        settings.write_text(json.dumps(cfg))
        errors=tmp/'errors'
        with errors.open('wb') as stderr:
            child=subprocess.Popen(['/usr/bin/python3','-B',str(script),'--settings',str(settings),
                                    '--duration',str(timeout+2)],stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL,stderr=stderr,start_new_session=True)
        end=time.monotonic()+timeout
        first=None
        message='未收到工控机的有效手柄话题，请检查电源、网线和 ROS 环境'
        try:
            while time.monotonic()<end:
                if child.poll() is not None:
                    message=errors.read_text(errors='replace')[-320:] or message
                    break
                row=layout.json_at(status)
                if row.get('error'):
                    message=row['error']
                now=time.monotonic()
                if (row.get('state')=='live' and row.get('lines',0)>0 and
                        0 <= now-row.get('updated_monotonic',0) < .9):
                    if first is None:
                        first=row
                    elif row['updated_monotonic']-first['updated_monotonic'] >= duration:
                        if (row['lines']-first['lines']>=max(3,30*duration)
                                and 40<=row.get('hz',0)<=60
                                and row.get('latency_max_ms') is not None
                                and 0 <= row['latency_max_ms'] <= 1000*(cfg.get('max_age_s') or .3)
                                and row.get('rejected',0)==first.get('rejected',0)):
                            return dict(hz=row['hz'],lines=row['lines'])
                        message='手柄数据存在无效或过期样本，或速率偏离 50 Hz'
                        first=row
                else:
                    first=None
                time.sleep(.1)
        finally:
            if child.poll() is None:
                try:
                    os.killpg(child.pid,signal.SIGTERM)
                    child.wait(3)
                except ProcessLookupError:
                    pass
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid,signal.SIGKILL)
                    child.wait()
        raise RuntimeError('手柄流验证失败。'+message)
