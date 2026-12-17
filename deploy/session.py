"""ARM-side orchestration. The board never needs to contact the internet in relay mode."""
from datetime import datetime
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import threading
import time

from . import devices, direct, layout, transport, joystick, lan

PY = '/usr/bin/python3'
USB = transport.REMOTE


def select(rows, serial='', label='设备'):
    candidates = [r for r in rows if not serial or r.get('serial')==serial]
    if len(candidates)!=1:
        raise ValueError(label+' 未找到或有多个候选，请明确选择后重试')
    return candidates[0]


def dedicated_ap80(options):
    return options.get('wifi_mode') == 'ap' and options.get('wifi_ap80', True) is True


def retain_wifi(plan, paired):
    if all('wifi' in v for v in paired.values()):
        plan['retained_wifi'] = {role:v['wifi'] for role,v in paired.items()}
        plan['retained_wifi_ap80'] = all(paired[role].get('wifi_ap80') is True
                                         for role in ('arm', 'cat'))


def previous():
    home = Path.home()
    network = layout.json_at(home/layout.SHARED/'network.json')
    cfg = layout.json_at(home/layout.DOOR/'config.json')
    cameras = {c['name']:dict(factory_serial=c.get('factory_serial'), rotation=c.get('preview_rotation_cw',0))
               for c in cfg.get('cameras',[])}
    return dict(assignments=cameras,
                base=bool(layout.json_at(home/layout.DOOR/'base_velocity.json').get('enabled')),
                mode=[cfg.get('width',1280),cfg.get('height',720),cfg.get('fps',30)],
                arm_serial=cfg.get('adapter_serials',{}).get(cfg.get('leader','')),
                cat_serial=cfg.get('remote_adapter_serial'),
                connection_profile=(network.get('paired_profiles') or [network.get('connection_profile','usb_rndis')])[0],
                ethernet_interface=network.get('ethernet_interface',''),
                ethernet_mac=network.get('ethernet_mac',''),peer_ethernet_mac=network.get('peer_ethernet_mac',''),
                rndis_serial=network.get('rndis_serial'))


def rollback_pair(perform, roles, tag, log):
    failures = []
    for role in roles:
        try:
            perform(role,'precheck',tag=tag)
        except Exception as exc:
            failures.append(role+' '+str(exc))
    if not failures:
        for role in roles:
            try:
                perform(role,'rollback',tag=tag)
                perform(role,'finish',tag=tag)
                log(role+' 已恢复受管文件和服务')
            except Exception as exc:
                failures.append(role+' '+str(exc))
                # The Cat network is required to recover the IPC. Preserve the
                # other journals and relay if a dependent rollback failed.
                break
    if failures:
        raise RuntimeError(f'回退尚未完成，保留备份 {tag}\n'+'\n'.join(failures))


class Session:
    ethernet_interface=''
    ethernet=None
    def __init__(self, options, log, confirm):
        self.options, self.log, self.confirm = options, log, confirm
        self.user = getpass.getuser()
        self.home = Path.home()
        layout.account(self.user,str(self.home))
        self.direct = options.get('direct','')
        if devices.profile(options)=='ethernet':
            self.ethernet_interface=options.get('ethernet_interface','')
            if not self.ethernet_interface or self.direct or options.get('host') or options.get('usb'):
                raise ValueError('千兆采集请单独选择直连 Cat 的物理网口')
            if not shutil.which('ip') or not lan.connected(self.ethernet_interface,direct._run):
                self.direct=self.ethernet_interface
        if self.direct and options.get('host'):
            raise ValueError('临时管理网口和已有 Cat 地址只能选一项')
        self.host = None if self.direct else transport.host_ip(options['host'] or
                    (devices.LAN_IP['cat'] if self.ethernet_interface else USB))
        self.direct_guard = None
        self.tag = datetime.now().strftime('%Y%m%d-%H%M%S-')+secrets.token_hex(4)
        self.board = self.ipc = self.preview_worker = None
        self.results = []
        self.roles = []
        self.pending = False
        self.rebind = options.get('rebind', False)
        self.previous = previous()
        self.desktop = self.home/'Desktop'
        if shutil.which('xdg-user-dir'):
            candidate = Path(transport.invoke(['xdg-user-dir','DESKTOP']))
            if candidate != self.home and candidate.is_relative_to(self.home):
                self.desktop = candidate

    def step(self, role, action, *, frames=None, **fields):
        if role=='ipc':
            return self.ipc_step(action,**fields)
        local = role=='arm'
        req = dict(role=role,action=action,tag=self.tag, reuse=self.rebind,
                   user=self.user if local else self.board.user,
                   password=self.options['arm_password'] if local else
                   (self.options.get('cat_sudo') or self.options['cat_password']))
        req.update(fields)
        cmd = [PY,'-B','-m','deploy.runner'] if local else self.board.runner()
        return transport.runner(cmd,req,self.log,stream=frames)

    def open(self):
        if self.direct and self.direct_guard is None:
            self.log('准备直连 Cat 的临时管理网口 '+self.direct)
            # The helper may have already applied its changes when its reply
            # is interrupted. Always request tag-scoped cleanup in close().
            self.direct_guard=direct.reserve(self.tag)
            endpoint=self.step('arm','direct-up',interface=self.direct)
            self.host=transport.host_ip(endpoint['host'])
            self.direct_mac=endpoint['mac']
            self.log('找到管理网线对端 '+endpoint['mac']+'，请核对 Cat 的 SSH 指纹')
        self.login_board()

    def login_board(self, expected=None):
        confirm=self.confirm if expected is None else lambda *_:True
        self.board = transport.Board(self.host,self.options['cat_user'],
                                     self.options['cat_password'],confirm,expected=expected)
        self.board.upload()
        identity = json.loads(self.board.py('-c',
            'import json,os,platform,pwd;print(json.dumps([pwd.getpwuid(os.getuid()).pw_dir,platform.machine()]))'))
        self.cat_home, arch = identity
        drift=round(time.time()-float(self.board.remote('date +%s')))
        if abs(drift)>60:
            self.log('两端系统时钟相差约 %d 分钟，部署后将按空闲状态检查授时。'%(abs(drift)//60))
        layout.account(self.board.user,self.cat_home)
        if arch not in ('aarch64','arm64'):
            raise RuntimeError('目标不是 ARM64 的 LubanCat，请核对管理地址')

    def ipc_step(self, action, **fields):
        if action=='finish':
            return {}
        request=dict(tag=self.tag,action=action)
        request.update(fields)
        # The IPC management connection is a temporary authenticated session.
        # Only the two forced commands remain once setup is complete.
        command='/usr/bin/python3 -I -B '+self.ipc.stage+'/deploy/joystick_ipc.py'
        return json.loads(self.ipc.remote(command,stdin=json.dumps(request).encode(),timeout=60))

    def open_ipc(self, connection):
        self.ipc=transport.Board(connection['ipc_host'],connection['ipc_user'],
            self.options.get('ipc_password',''),self.confirm,via=self.board,
            source_ip=connection['cat_ip'],expected=connection.get('ipc_key'))
        self.ipc.upload(ipc=True)

    def pair_feed(self, plan):
        self.log('检查 Cat 到工控机的专用有线网络')
        client=self.board.remote('printf "%s" "$SSH_CONNECTION"').split()
        if len(client)!=4:
            raise RuntimeError('无法确认管理连接，保持原网口不变')
        cfg=self.step('cat','joystick-network',connection=joystick.target(self.options),management=client[0])
        self.log('核对工控机 SSH 指纹与 Galileo 手柄话题环境')
        self.open_ipc(cfg)
        check=self.ipc_step('check')
        if not check.get('ready'):
            raise RuntimeError('工控机尚未就绪')
        routes=devices.enabled_links(plan)
        if plan.get('retained_joystick_usb') and routes[0]=='ethernet' and 'usb_rndis' not in routes:
            routes.insert(1,'usb_rndis')
        if len(routes)>1:
            cfg['relay_profiles']=routes
        cfg.update(cat_key=self.board.host_key,cat_user=self.board.user,ipc_key=self.ipc.host_key)
        pubs=self.step('arm','joystick-keys',connection=cfg)
        self.step('cat','joystick-relay',connection=dict(cfg,pair_id=plan['pair_id'],relay=pubs['relay']))
        self.log('安装仅能读取手柄数据的工控机入口')
        self.roles.insert(0,'ipc')
        self.ipc_step('install',pub=pubs['feed'],cat_ip=cfg['cat_ip'])

    def recover_ipc(self, tag, roles, *, required=False):
        # Both local journals can still be rolled back if setup failed before
        # the remote transaction was ever opened.
        if self.ipc is None:
            return
        history=self.ipc_step('history')
        state=dict(history).get(tag)
        if state is None and required:
            raise RuntimeError('工控机缺少该批次备份，拒绝回退其他节点')
        if state not in (None,'reverted') and any(k>tag and status!='reverted' for k,status in history):
            raise RuntimeError('工控机已有更新的手柄部署，拒绝覆盖')
        if state not in (None,'reverted'):
            if 'ipc' not in roles:
                roles.insert(0,'ipc')
        elif 'ipc' in roles:
            roles.remove('ipc')

    def start(self, role):
        if role not in self.roles:
            self.step(role,'begin')
            self.roles.append(role)
            self.pending=True

    def setup_usb(self):
        self.log('配置 ARM 专用 USB 网口，不改默认上网路由')
        deadline = time.monotonic()+16
        while True:
            rows = devices.scan()['rndis']
            if rows or time.monotonic()>deadline:
                break
            time.sleep(.5)
        self.rndis = select(rows,self.options.get('usb',''),'LubanCat USB 3 RNDIS')
        self.start('arm')
        self.step('arm','network',rndis=self.rndis)
        self.rndis = select(devices.scan()['rndis'],self.rndis['serial'])

    def lan_ports(self, installed):
        cat=self.step('cat','lan-inspect',installed=installed)
        arm=self.step('arm','lan-inspect',installed=installed,interface=self.ethernet_interface,
                      peer_mac=cat['mac'])
        if not installed and cat['mac']!=self.direct_mac:
            raise RuntimeError('网线对端与 DHCP 租约不符')
        if self.rebind or self.options.get('supplement'):
            old=self.previous
            if (not installed or old.get('connection_profile')!='ethernet'
                    or old.get('ethernet_mac')!=arm['mac'] or old.get('peer_ethernet_mac')!=cat['mac']
                    or old.get('ethernet_interface')!=arm['name']):
                raise RuntimeError('千兆采集网卡与原配对不一致，请完整安装')
        return dict(arm=arm,cat=cat)

    def setup_lan(self):
        self.log('核对千兆网线两端的地址、网卡身份和路由')
        if not self.direct:
            self.ethernet=self.lan_ports(True)
            return
        ports=self.lan_ports(False)
        plan=dict(connection_profile='ethernet',ethernet=ports)
        for role in ('arm','cat'):
            self.step(role,'lan-prepare',plan=plan)
        self.log('已确认直连 '+ports['arm']['name']+' ↔ '+ports['cat']['name']+
                 '，切换到千兆采集地址，不更改默认网关')
        key=self.board.host_key
        self.handoff_key=key
        self.step('cat','lan-activate')
        self.board.close()
        self.board=None
        self.step('arm','lan-activate')
        self.step('arm','direct-down')
        self.direct_guard.close()
        self.direct_guard=None
        self.direct=''
        self.host=devices.LAN_IP['cat']
        for attempt in range(12):
            if lan.connected(self.ethernet_interface,direct._run):
                try:
                    current=transport.Board.read_key(self.host)
                except RuntimeError:
                    pass
                else:
                    if current!=key:
                        raise RuntimeError('千兆直连主机指纹发生变化，未发送凭据')
                    break
            time.sleep(.65)
        else:
            raise RuntimeError('千兆网线静态地址未生效，未启用采集服务')
        self.login_board(expected=key)
        self.handoff_key=None
        self.ethernet=self.lan_ports(True)
        if self.ethernet!=ports:
            raise RuntimeError('千兆采集网卡在安装时发生变化')

    def connect(self):
        if self.host==USB and not self.rebind:
            self.setup_usb()
        self.log('核对 LubanCat SSH 主机指纹')
        self.open()
        self.start('arm')
        self.start('cat')
        if self.ethernet_interface:
            self.setup_lan()
            return self.inventory()
        if self.rebind:
            self.rndis = select(devices.scan()['rndis'], self.options.get('usb',''), 'USB 直连')
            if self.board.host_key != transport.Board.read_key(USB):
                raise ValueError('当前管理主机与 USB 直连设备不一致')
            return self.inventory()
        self.log('启用 Cat USB 网络')
        self.step('cat','network',management=self.host!=USB)
        if self.host!=USB:
            self.setup_usb()
        for _ in range(4):
            try:
                key=transport.Board.read_key(USB)
                break
            except RuntimeError:
                time.sleep(.7)
        else:
            raise RuntimeError('USB 直连 SSH 未就绪，请检查数据线和 OTG 接口')
        if key!=self.board.host_key:
            raise RuntimeError('管理地址与 USB 地址的 Cat 主机指纹不一致，拒绝部署')
        return self.inventory()

    def inventory(self):
        arm = devices.scan()
        cat = json.loads(self.board.py('-m','deploy.devices','scan'))
        return dict(arm=arm['can'],cat=cat['can'],rndis=arm['rndis'])

    def cat_bundle(self, target):
        """Resolve target versions on Cat; fetch the exact signed apt index digests on ARM."""
        vendor = self.options.get('vendor')
        args=['-m','deploy.deps','plan','--role','cat','--output',self.board.stage+'/cat.json']
        if vendor:
            self.board.transfer(Path(vendor), [p.relative_to(vendor) for p in Path(vendor).glob('*.deb')],'vendor')
            args.extend(['--deb-dir',self.board.stage+'/vendor'])
        from .deps import relay_index
        args.extend(relay_index(self.board,self.log))
        self.board.py(*args,timeout=180)
        text=self.board.remote('cat '+self.board.stage+'/cat.json')
        from .deps import bundle
        spec=json.loads(text)
        if spec['target']['role']!='cat':
            raise RuntimeError('远端依赖清单与目标设备不符')
        bundle(spec,target,Path(vendor) if vendor else None)

    def bundle(self, target):
        """Build both dependency sets on the ARM using the paired board's apt inventory."""
        from .deps import plan,bundle,digest
        if any(target.iterdir()):
            raise ValueError('请为离线包选择空目录，避免和旧包混用')
        self.open()
        with tempfile.TemporaryDirectory(dir=target,prefix='.pack-') as work:
            temp=Path(work)
            self.log('读取 ARM 和 Cat 的软件包版本，准备 Cat 依赖')
            self.cat_bundle(temp)
            self.log('正在下载 ARM 系统依赖和 Python wheel')
            bundle(plan('arm', wifi_ap80=dedicated_ap80(self.options)),temp)
            for role in ('arm','cat'):
                (temp/role).rename(target/role)
        return '\n'.join(role+'  '+digest(target/role/'manifest.json') for role in ('arm','cat'))

    def prepare(self):
        if self.rebind:
            self.log('复用当前环境，仅更新相机配置')
            for role in ('arm','cat'):
                self.step(role, 'reuse')
        else:
            offline=self.options.get('offline_dir')
            with tempfile.TemporaryDirectory(prefix='piper-pack-') as tmp:
                folder=Path(offline or tmp)
                self.log('准备 ARM 运行库和 Python 3.10 环境')
                self.step('arm','prepare',offline=bool(offline),offline_dir=str(folder))
                if not offline:
                    self.log('读取 Cat 系统依赖清单，由 ARM 联网下载驱动和依赖')
                    self.cat_bundle(folder)
                packages=folder/'cat'
                if not (packages/'manifest.json').exists():
                    raise RuntimeError('缺少 Cat 离线安装包 cat/manifest.json')
                self.log('传输依赖包并在 Cat 构建对应相机的采集程序')
                self.board.transfer(packages,[p.relative_to(packages) for p in packages.rglob('*') if p.is_file()],
                                    'offline/cat')
                self.step('cat','prepare',offline=True,offline_dir=self.board.stage+'/offline')
        return self.scan()

    def scan(self):
        self.stop_preview()
        self.log('核对相机身份、图像格式及 USB 速度')
        self.cameras = self.step('cat','scan-cameras')
        return dict(self.inventory(),cameras=self.cameras)

    def preview(self, frames, failure):
        def watch():
            try:
                self.step('cat','preview',frames=frames)
            except Exception as exc:
                failure(str(exc))
        self.preview_worker=threading.Thread(target=watch,daemon=True)
        self.preview_worker.start()

    def stop_preview(self):
        if self.preview_worker:
            for _ in range(3):
                if not self.preview_worker.is_alive():
                    break
                self.step('cat','stop-preview')
                self.preview_worker.join(2)
            if self.preview_worker.is_alive():
                raise RuntimeError('预览进程没有退出，暂不变更驱动')
            self.preview_worker=None

    def common_plan(self, base):
        pairing=bool(base and self.options.get('pair_joystick'))
        if self.rebind:
            pairing=False
            base=self.previous['base']
        if pairing:
            joystick.target(self.options)
        elif base:
            current=layout.json_at(self.home/layout.DOOR/'base_velocity.json')
            if not (current.get('source_command') or (current.get('source') or {}).get('host')):
                raise ValueError('请在手柄设置中填写工控机连接信息')
        plan=dict(arm_user=self.user,arm_home=str(self.home),arm_uid=os.getuid(),arm_gid=os.getgid(),
                    cat_user=self.board.user,cat_home=self.cat_home,host_key=self.board.host_key,
                    pair_id=hashlib.sha256(self.board.host_key.encode()).hexdigest()[:16],
                    base=base,desktop=str(self.desktop),pair_joystick=pairing,rebind=self.rebind)
        if self.ethernet_interface:
            if not self.ethernet:
                raise ValueError('请先核对千兆网卡')
            plan.update(connection_profile='ethernet',ethernet=self.ethernet)
        return plan

    def supplement(self, base):
        self.open()
        if self.ethernet_interface:
            self.ethernet=self.lan_ports(not self.direct)
        elif self.board.host_key!=transport.Board.read_key(USB):
            raise RuntimeError('USB 目标与管理连接的主机指纹不一致')
        plan=self.common_plan(base)
        for role in ('arm','cat'):
            self.start(role)
        extra={'connection_profile':'ethernet'} if self.ethernet_interface else {}
        paired={role:self.step(role,'existing',**extra) for role in ('arm','cat')}
        identities=[v['key_digest'] for v in paired.values()]
        retain_wifi(plan, paired)
        serial=paired['arm'].get('paired_rndis')
        if serial and serial==paired['cat'].get('paired_rndis'):
            plan['retained_joystick_usb']=True
        if identities[0]!=identities[1]:
            raise RuntimeError('两端密钥不一致，请先进行完整安装')
        plan.update(supplement=True,key_digest=identities[0],rebind=False)
        return self.install(plan)

    def extend_links(self):
        """One-click upgrade over a verified cable. Do not reinstall drivers for CAN or cameras."""
        if not self.options.get('wifi_mode') and not self.options.get('add_usb'):
            raise ValueError('请在扩展链路设置中选择 WiFi 或 USB RNDIS')
        if self.direct:
            raise ValueError('扩展链路需要已配对的有线连接，请先完成安装')
        self.open()
        for role in ('arm','cat'):
            self.start(role)
        if self.ethernet_interface:
            self.ethernet = self.lan_ports(True)
        else:
            self.rndis = select(devices.scan()['rndis'], self.previous['rndis_serial'], 'USB RNDIS')
            if self.board.host_key != transport.Board.read_key(USB):
                raise ValueError('请通过当前配对的 USB RNDIS 连接')
        plan = self.common_plan(False)
        if not self.ethernet_interface:
            plan['rndis'] = self.rndis
        paired = {role:self.step(role,'existing',connection_profile=devices.profile(plan))
                  for role in ('arm','cat')}
        digests = [v['key_digest'] for v in paired.values()]
        if not self.options.get('wifi_mode'):
            retain_wifi(plan, paired)
        if digests[0] != digests[1]:
            raise RuntimeError('已有两端配对不一致，取消扩展')
        plan.update(extend_links=True, key_digest=digests[0])
        return self.install(plan)

    def make_plan(self, arm_serial, cat_serial, assignments, base):
        live=self.inventory()
        plan=self.common_plan(base)
        plan.update(arm_can=select(live['arm'],arm_serial,'主臂 CAN'),
                    cat_can=select(live['cat'],cat_serial,'从臂 CAN'),
                    assignments=assignments,cameras=self.cameras,mode=self.previous['mode'])
        if not self.ethernet_interface:
            plan['rndis']=select(live['rndis'],self.rndis['serial'],'USB 直连')
        if self.rebind:
            old=self.previous
            if (plan['arm_can']['id_serial']!=old['arm_serial'] or cat_serial!=old['cat_serial']
                    or old.get('connection_profile','usb_rndis')!=devices.profile(plan)
                    or (not self.ethernet_interface and old['rndis_serial'] and plan['rndis']['serial']!=old['rndis_serial'])):
                raise ValueError('已配对设备已变更，请用完整部署模式')
        for role in ('arm','cat'):
            layout.configs(role,plan,{})
        return plan

    def install(self, plan):
        self.stop_preview()
        supplement=bool(plan.get('supplement'))
        extend=bool(plan.get('extend_links'))
        if not self.rebind and not supplement:
            if self.options.get('wifi_mode') or self.options.get('add_usb'):
                from . import extra_links
                self.results=[]
                if dedicated_ap80(self.options):
                    self.log('检查 ARM 热点工具和 USB 无线网卡')
                    args = dict(offline_dir=self.options.get('offline_dir') or '')
                    if self.options.get('wifi_arm'):
                        args['wifi_arm'] = self.options['wifi_arm']
                    radios = self.step('arm', 'wifi-deps', **args)
                    if radios.get('aic_radio'):
                        self.log('已验证主机 AIC8800D80 网卡，开机和重新插入时会自动初始化')
                extra_links.configure(self,plan)
            self.log('配置配对密钥、数据挂载与归档权限')
            plan.update(self.step('arm','keys',plan=plan))
        if plan.get('pair_joystick'):
            self.pair_feed(plan)
        if not plan.get('wifi') and not plan.get('add_usb'):
            self.results=[]
        warnings=[]
        for role in ('cat','arm'):
            self.log(('增补已有系统 ' if supplement else '安装配置 ')+role)
            action = 'extend-links' if extend else ('supplement' if supplement else 'apply')
            result=self.step(role,action,plan=plan)
            warnings.extend(result['warnings'])
            if 'preempt' in result:
                state=result['preempt']
                self.log(state['message'])
                (self.results if state['active'] else warnings).append(state['message'])
        self.log('检查两端新增服务' if supplement else '检查直连路由、服务、CAN 身份、挂载和相机预览')
        for result in self.verify(supplement):
            if 'time_message' in result:
                self.log(result['time_message'])
                (self.results if result['time_ready'] else warnings).append(result['time_message'])
        if plan.get('base') and not self.rebind:
            self.log('按当前手柄采集来源检查数据流和 50 Hz 样本')
            try:
                report=joystick.probe(self.home, board=self.board)
                self.results.append('底盘手柄实测 %.1f Hz，收到 %d 条有效样本'%(report['hz'],report['lines']))
            except RuntimeError as exc:
                if plan.get('pair_joystick'):
                    raise
                warnings.append('沿用原手柄配置，未确认可用。'+str(exc))
        if 'ipc' in self.roles:
            self.ipc_step('commit')
        for role in ('cat','arm'):
            self.step(role,'commit')
        self.pending=False
        return warnings

    def verify(self,supplement=False):
        return [self.step(role,'check-features' if supplement else 'verify') for role in ('cat','arm')]

    def cancel(self):
        if self.pending:
            if getattr(self,'handoff_key',None) and self.board is None:
                self.resume_handoff()
            self.stop_preview()
            if 'ipc' in self.roles:
                self.recover_ipc(self.tag,self.roles)
            rollback_pair(self.step,self.roles,self.tag,self.log)
            self.pending=False
            self.restore_lan(self.roles,self.tag)

    def resume_handoff(self):
        # The installation lost its first SSH session while changing addresses.
        # Never send credentials through another route or to another device.
        for attempt in range(5):
            for dest,source in ((devices.LAN_IP['cat'],devices.LAN_IP['arm']),
                                (direct.HOST,direct.LOCAL)):
                r=lan.route(dest,direct._run)
                if (r.get('dev')!=self.ethernet_interface or r.get('prefsrc')!=source
                        or r.get('gateway')):
                    continue
                try:
                    if transport.Board.read_key(dest)!=self.handoff_key:
                        continue
                except RuntimeError:
                    continue
                self.host=dest
                self.login_board(expected=self.handoff_key)
                self.handoff_key=None
                return
            time.sleep(1)
        raise RuntimeError('原 Cat 尚未在指定网口恢复连接，保留两端备份。请恢复网线后用原批次回退')

    def restore_lan(self, roles, tag):
        if self.ethernet_interface:
            for role in ('cat','arm'):
                if role in roles:
                    if self.step(role,'lan-restore',tag=tag).get('scheduled'):
                        self.log(role+' 正在恢复安装前的网口设置')

    def rollback(self):
        self.open()
        local = self.step('arm','history')
        remote = self.step('cat','history')
        # Never skip a newer failure to reach an older pair.
        def latest(history):
            return next((tag for tag,status in history if status!='reverted'), None)
        rows={'arm':local,'cat':remote}
        tag=max((latest(h) or '' for h in rows.values()))
        if not tag:
            raise RuntimeError('暂无可恢复的安装备份')
        roles=[]
        for role,history in rows.items():
            if latest(history)==tag:
                roles.append(role)
            elif dict(history).get(tag)=='reverted':
                continue  # the other end previously lost connectivity during rollback
            else:
                raise RuntimeError('两端最新备份批次不同，未替换文件')
        if not self.confirm('撤销该批部署，并恢复两端旧文件和服务',tag):
            raise RuntimeError('已取消回退')
        info=self.step('arm','ipc-info',tag=tag) if 'arm' in roles else None
        if info:
            self.log('正在核对工控机上同批次的手柄备份')
            self.open_ipc(info)
            self.recover_ipc(tag,roles,required=dict(local).get(tag)=='installed')
        rollback_pair(self.step,roles,tag,self.log)
        self.restore_lan(roles,tag)
        return tag

    def close(self):
        try:
            if self.ipc:
                self.ipc.close()
                self.ipc=None
            if self.board:
                self.board.close()
                self.board=None
        finally:
            try:
                if getattr(self, 'direct_guard', None) is not None:
                    try:
                        self.step('arm','direct-down')
                    finally:
                        self.direct_guard.close()
                        self.direct_guard=None
            finally:
                for key in ('arm_password','cat_password','cat_sudo','ipc_password'):
                    self.options.pop(key,None)
