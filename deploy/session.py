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

from . import devices, direct, layout, transport, joystick

PY = '/usr/bin/python3'
USB = transport.REMOTE


def select(rows, serial='', label='设备'):
    candidates = [r for r in rows if not serial or r.get('serial')==serial]
    if len(candidates)!=1:
        raise ValueError(label+' 未找到或有多个候选，请明确选择后重试')
    return candidates[0]


def previous():
    home = Path.home()
    cfg = layout.json_at(home/layout.DOOR/'config.json')
    cameras = {c['name']:dict(factory_serial=c.get('factory_serial'), rotation=c.get('preview_rotation_cw',0))
               for c in cfg.get('cameras',[])}
    return dict(assignments=cameras,
                base=bool(layout.json_at(home/layout.DOOR/'base_velocity.json').get('enabled')),
                mode=[cfg.get('width',1280),cfg.get('height',720),cfg.get('fps',30)],
                arm_serial=cfg.get('adapter_serials',{}).get(cfg.get('leader','')),
                cat_serial=cfg.get('remote_adapter_serial'),
                rndis_serial=layout.json_at(home/layout.SHARED/'network.json').get('rndis_serial'))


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
    def __init__(self, options, log, confirm):
        self.options, self.log, self.confirm = options, log, confirm
        self.user = getpass.getuser()
        self.home = Path.home()
        layout.account(self.user,str(self.home))
        self.direct = options.get('direct','')
        if self.direct and options.get('host'):
            raise ValueError('临时管理网口和已有 Cat 地址只能选一项')
        self.host = None if self.direct else transport.host_ip(options['host'] or USB)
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
            self.log('找到管理网线对端 '+endpoint['mac']+'，请核对 Cat 的 SSH 指纹')
        self.board = transport.Board(self.host,self.options['cat_user'],
                                     self.options['cat_password'],self.confirm)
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

    def connect(self):
        if self.host==USB and not self.rebind:
            self.setup_usb()
        self.log('核对 LubanCat SSH 主机指纹')
        self.open()
        self.start('arm')
        self.start('cat')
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
            bundle(plan('arm'),temp)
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
        return dict(arm_user=self.user,arm_home=str(self.home),arm_uid=os.getuid(),arm_gid=os.getgid(),
                    cat_user=self.board.user,cat_home=self.cat_home,host_key=self.board.host_key,
                    pair_id=hashlib.sha256(self.board.host_key.encode()).hexdigest()[:16],
                    base=base,desktop=str(self.desktop),pair_joystick=pairing,rebind=self.rebind)

    def supplement(self, base):
        self.open()
        if self.board.host_key!=transport.Board.read_key(USB):
            raise RuntimeError('USB 目标与管理连接的主机指纹不一致')
        plan=self.common_plan(base)
        for role in ('arm','cat'):
            self.start(role)
        identities=[self.step(role,'existing')['key_digest'] for role in ('arm','cat')]
        if identities[0]!=identities[1]:
            raise RuntimeError('两端密钥不一致，请先进行完整安装')
        plan.update(supplement=True,key_digest=identities[0],rebind=False)
        return self.install(plan)

    def make_plan(self, arm_serial, cat_serial, assignments, base):
        live=self.inventory()
        plan=self.common_plan(base)
        plan.update(arm_can=select(live['arm'],arm_serial,'主臂 CAN'),
                    cat_can=select(live['cat'],cat_serial,'从臂 CAN'),
                    rndis=select(live['rndis'],self.rndis['serial'],'USB 直连'),
                    assignments=assignments,cameras=self.cameras,mode=self.previous['mode'])
        if self.rebind:
            old=self.previous
            if (plan['arm_can']['id_serial']!=old['arm_serial'] or cat_serial!=old['cat_serial']
                    or (old['rndis_serial'] and plan['rndis']['serial']!=old['rndis_serial'])):
                raise ValueError('已配对设备已变更，请用完整部署模式')
        for role in ('arm','cat'):
            layout.configs(role,plan,{})
        return plan

    def install(self, plan):
        self.stop_preview()
        supplement=bool(plan.get('supplement'))
        if not self.rebind and not supplement:
            self.log('生成配对密钥，独立配置数据挂载与归档权限')
            plan.update(self.step('arm','keys',plan=plan))
        if plan.get('pair_joystick'):
            self.pair_feed(plan)
        self.results=[]
        warnings=[]
        for role in ('cat','arm'):
            self.log(('增补已有系统 ' if supplement else '安装配置 ')+role)
            result=self.step(role,'supplement' if supplement else 'apply',plan=plan)
            warnings.extend(result['warnings'])
            if 'preempt' in result:
                state=result['preempt']
                self.log(state['message'])
                (self.results if state['active'] else warnings).append(state['message'])
        self.log('检查两端新增服务' if supplement else '检查 USB 路由、服务、CAN 身份、挂载和相机预览')
        for result in self.verify(supplement):
            if 'time_message' in result:
                self.log(result['time_message'])
                (self.results if result['time_ready'] else warnings).append(result['time_message'])
        if plan.get('base') and not self.rebind:
            self.log('通过隔离的 ARM 读取器检查手柄流和 50 Hz 样本')
            try:
                report=joystick.probe(self.home)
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
            self.stop_preview()
            if 'ipc' in self.roles:
                self.recover_ipc(self.tag,self.roles)
            rollback_pair(self.step,self.roles,self.tag,self.log)
            self.pending=False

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
