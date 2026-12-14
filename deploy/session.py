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

from . import devices, layout, transport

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
    if failures:
        raise RuntimeError(f'回退尚未完成，保留备份 {tag}\n'+'\n'.join(failures))


class Session:
    def __init__(self, options, log, confirm):
        self.options, self.log, self.confirm = options, log, confirm
        self.user = getpass.getuser()
        self.home = Path.home()
        layout.account(self.user,str(self.home))
        self.host = transport.host_ip(options['host'] or USB)
        self.tag = datetime.now().strftime('%Y%m%d-%H%M%S-')+secrets.token_hex(4)
        self.board = self.preview_worker = None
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
        local = role=='arm'
        req = dict(role=role,action=action,tag=self.tag, reuse=self.rebind,
                   user=self.user if local else self.board.user,
                   password=self.options['arm_password'] if local else
                   (self.options.get('cat_sudo') or self.options['cat_password']))
        req.update(fields)
        cmd = [PY,'-B','-m','deploy.runner'] if local else self.board.runner()
        return transport.runner(cmd,req,self.log,stream=frames)

    def open(self):
        self.board = transport.Board(self.host,self.options['cat_user'],
                                     self.options['cat_password'],self.confirm)
        self.board.upload()
        identity = json.loads(self.board.py('-c',
            'import json,os,platform,pwd;print(json.dumps([pwd.getpwuid(os.getuid()).pw_dir,platform.machine()]))'))
        self.cat_home, arch = identity
        drift=round(time.time()-float(self.board.remote('date +%s')))
        if abs(drift)>60:
            self.log('两端系统时钟相差约 %d 分钟，请核对采集时间。未自动改动系统时钟。'%(abs(drift)//60))
        layout.account(self.board.user,self.cat_home)
        if arch not in ('aarch64','arm64'):
            raise RuntimeError('目标不是 ARM64 的 LubanCat，请核对管理地址')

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
            self.log('复用当前环境，仅更新相机与底盘采集选项')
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
                self.log('传输离线包并在 Cat 编译匹配当前内核的相机驱动')
                self.board.transfer(packages,[p.relative_to(packages) for p in packages.rglob('*') if p.is_file()],
                                    'offline/cat')
                self.step('cat','prepare',offline=True,offline_dir=self.board.stage+'/offline')
        return self.scan()

    def scan(self):
        self.stop_preview()
        self.log('检查 D435i 身份、两档内参及 USB 速度')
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

    def make_plan(self, arm_serial, cat_serial, assignments, base):
        live=self.inventory()
        plan=dict(arm_user=self.user,arm_home=str(self.home),arm_uid=os.getuid(),arm_gid=os.getgid(),
                  cat_user=self.board.user,cat_home=self.cat_home,host_key=self.board.host_key,
                  pair_id=hashlib.sha256(self.board.host_key.encode()).hexdigest()[:16],
                  arm_can=select(live['arm'], arm_serial, '主臂 CAN'),
                  cat_can=select(live['cat'], cat_serial, '从臂 CAN'),
                  rndis=select(live['rndis'],self.rndis['serial'],'USB 直连'),
                  assignments=assignments,cameras=self.cameras,mode=self.previous['mode'],
                  base=base, desktop=str(self.desktop),rebind=self.rebind)
        if base and not ((self.home/'.ssh/config-x1w-base').is_file() or self.previous['base']):
            raise ValueError('底盘数据需要工控机配对，请先配置 x1w-base，或取消勾选底盘采集')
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
        if not self.rebind:
            self.log('生成配对密钥，独立配置数据挂载与归档权限')
            plan.update(self.step('arm','keys',plan=plan))
        warnings=[]
        for role in ('cat','arm'):
            self.log('安装并启动 '+('LubanCat 服务' if role=='cat' else 'ARM 采集程序和挂载服务'))
            result=self.step(role,'apply',plan=plan)
            warnings.extend(result['warnings'])
        self.log('检查 USB 路由、服务、CAN 身份、挂载和三路预览')
        self.verify()
        for role in ('cat','arm'):
            self.step(role,'commit')
        self.pending=False
        return warnings

    def verify(self):
        return [self.step(role,'verify') for role in ('cat','arm')]

    def cancel(self):
        if self.pending:
            self.stop_preview()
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
        rollback_pair(self.step,roles,tag,self.log)
        return tag

    def close(self):
        if self.board:
            self.board.close()
            self.board=None
