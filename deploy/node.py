"""One local deployment operation, invoked identically over sudo and over SSH + sudo."""
import base64
import contextlib
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from . import devices, layout, joystick, preempt, timesync, lan
from .transaction import Journal, STATE, history, sha

PY = '/usr/bin/python3'
RGB = Path('/opt/piper-cat-rgb-uvc')
REMOTE = '192.168.56.1'
LOCAL = '192.168.56.100'


def run(*cmd, timeout=100, check=True, live=False, env=None):
    result = subprocess.run(list(map(str, cmd)), timeout=timeout, stdin=subprocess.DEVNULL,
                            stdout=sys.stderr if live else subprocess.PIPE,
                            stderr=sys.stderr if live else subprocess.PIPE, env=env,
                            text=True, errors='replace')
    if check and result.returncode:
        raise RuntimeError(' '.join(map(str,cmd[:2]))+f' 失败 ({result.returncode}) ' +
                           (result.stderr or result.stdout or '')[-550:])
    return (result.stdout or '').strip()


def active(unit):
    return run('systemctl', 'is-active', unit, check=False) in ('active', 'activating', 'reloading')


def idle(role, home):
    if role == 'arm':
        lock = home/layout.SHARED/'.app.lock'
        if lock.is_file():
            with lock.open('rb') as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as e:
                    raise RuntimeError('请退出采集窗口再部署') from e
        if run('pgrep', '-f', str(home/'piper_live_archive/live_archive.py'), check=False):
            raise RuntimeError('正在归档，等本批搬运完成后再部署')
        if Path('/mnt/piper_cat').is_mount():
            # A stale or foreign mount must never be detached by this installer.
            mounts = [line for line in Path('/proc/self/mountinfo').read_text().splitlines()
                      if line.split()[4] == '/mnt/piper_cat']
            if len(mounts) != 1 or ' - fuse.sshfs ' not in mounts[0] or not active('piper-cat-storage'):
                raise RuntimeError('发现叠挂或外部管理的数据盘，未执行安装')
    elif any((home/layout.DATA/'raw').glob('*.partial.hdf5')):
        raise RuntimeError('Cat 检测到尚未封口的录制，请停采并核对后再部署')


def owner_dir(path, owner, mode=0o700):
    if path.resolve() != path or path.is_symlink():
        raise ValueError('拒绝通过符号链接创建目录 ' + str(path))
    if not path.exists():
        if not path.parent.exists():
            owner_dir(path.parent, owner)
        path.mkdir(mode=mode)
        os.chown(path, *owner)
    if not path.is_dir() or path.stat().st_uid != owner[0]:
        raise ValueError('目录所有者不符 ' + str(path))


def backup_units(journal, units):
    for unit in units:
        saved = journal.meta['services']
        if unit not in saved:
            saved[unit] = dict(active=active(unit),
                               enabled=run('systemctl','is-enabled',unit,check=False)=='enabled')
            journal.save()


def stop(units):
    for unit in reversed(list(units)):
        if active(unit):
            run('systemctl', 'stop', unit)


def network(journal, role, request):
    name = devices.USB_NAME[role]
    address = devices.USB_IP[role]
    profile = 'piper-direct-rndis' if role == 'arm' else 'Piper ARM USB RNDIS'
    files = devices.arm_usb_files(request['rndis']) if role == 'arm' else devices.gadget_files()
    for path, (text, mode) in files.items():
        journal.write(path, text, mode)
    if role == 'arm':
        incoming = request['rndis']['name']
        if run('ip', 'route', 'show', 'default', 'dev', incoming):
            raise RuntimeError('所选 USB 口承担默认路由，未改动现有连接')
        journal.meta['network'].setdefault('old_name', incoming)
        journal.meta['network']['serial'] = request['rndis']['serial']
    else:
        backup_units(journal, ['usbdevice'])
        configure_gadget_service(journal)
    journal.meta['network']['role'] = role
    journal.save()
    run('nmcli','connection','reload')
    if role == 'arm':
        run('udevadm', 'control', '--reload-rules')
        devices.bind_rndis(request['rndis']['serial'])
    elif not Path('/sys/class/net/usb0').exists() or (
            request.get('management') and gadget_unbound()):
        if not request.get('management'):
            raise RuntimeError('必须先通过临时网线开启 Cat USB 功能')
        run('systemctl','enable','usbdevice')
        run('systemctl','restart','usbdevice')
        for _ in range(60):
            if Path('/sys/class/net/usb0').exists():
                break
            time.sleep(.25)
    if not Path('/sys/class/net', name).exists():
        raise RuntimeError('USB 网卡未出现，请核对 OTG 数据口与系统镜像')
    if role == 'cat' and request.get('management'):
        check_gadget_link()
    if address + '/24' not in run('ip','-4','-o','addr','show','dev',name):
        if role == 'cat' and not request.get('management'):
            raise RuntimeError('当前 USB 管理地址不匹配，请先连接临时管理网线')
        run('nmcli','-w','16','connection','up',profile,'ifname',name)
    if address + '/24' not in run('ip','-4','-o','addr','show','dev',name):
        raise RuntimeError('RNDIS 地址未生效')
    if role == 'arm':
        route = json.loads(run('ip','-j','route','get',REMOTE))[0]
        if route.get('dev') != name or route.get('prefsrc') != LOCAL or route.get('gateway'):
            raise RuntimeError('RNDIS 直连路由冲突')
    return {'address': address}


def gadget_unbound():
    path = Path('/sys/kernel/config/usb_gadget/rockchip/UDC')
    return path.is_file() and not path.read_text().strip()


def check_gadget_link():
    """A registered usb0 can exist long before a USB host is attached."""
    controller = Path('/sys/kernel/config/usb_gadget/rockchip/UDC')
    if not controller.is_file():
        return
    udc = controller.read_text().strip()
    if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._-]*', udc):
        raise RuntimeError('Cat 未绑定 OTG 控制器，请检查 usbdevice 服务')
    base = Path('/sys/class/udc') / udc
    if not (base / 'state').is_file():
        return
    for _ in range(20):
        state = (base / 'state').read_text().strip()
        if state == 'configured':
            speed = (base / 'current_speed').read_text().strip()
            if speed in ('high-speed','full-speed','low-speed'):
                raise RuntimeError('Cat 仅协商到 USB 2.0 或更低速率，请换 USB 3 数据线或接口')
            if speed in ('super-speed','super-speed-plus'):
                return
        time.sleep(.25)
    if state == 'configured':
        raise RuntimeError('Cat 无法确认 USB 3 协商速率，请检查数据线后重试')
    # The speed attribute can retain the last negotiated speed after disconnect.
    # Debugfs is optional, including on boards with kernel lockdown.
    try:
        link = (Path('/sys/kernel/debug/usb') / udc / 'link_state').read_text().strip()
    except OSError:
        link = ''
    if link == 'Compliance':
        raise RuntimeError('Cat 的 USB 3 链路停在 Compliance，主机尚未识别 RNDIS。'
                           '请用已验证的 5 Gbps 数据线直连另一个 USB 3 口，保留管理网线。')
    raise RuntimeError('Cat 已开启 RNDIS，但 OTG 状态为 '+state+
                       '。请检查主机到 Cat 的 USB 3 数据线和 Type-C 插头方向，保留管理网线。')


def configure_gadget_service(journal):
    # The Bullseye vendor launcher forks no daemon in RNDIS-only mode.
    # Without RemainAfterExit systemd immediately invokes ExecStop.
    unit = Path('/lib/systemd/system/usbdevice.service')
    if (unit.is_file() and 'Type=forking' in unit.read_text().splitlines()
            and 'ExecStart=/usr/bin/usbdevice start' in unit.read_text().splitlines()
            and Path('/etc/debian_version').is_file()
            and Path('/etc/debian_version').read_text().strip().startswith('11.')):
        journal.write('/etc/systemd/system/usbdevice.service.d/90-piper-rndis.conf',
                      '[Service]\nType=oneshot\nRemainAfterExit=yes\n',0o644)
        run('systemctl','daemon-reload')


def check_new(role, home):
    if any((home / name / file).exists() for name in layout.DIRS[role]
           for file in ('config.json','link.key','network.json')):
        raise RuntimeError('发现已有配置，请用完整安装，禁止用预安装覆盖')
    if any(active(unit) for unit in layout.SERVICES[role]):
        raise RuntimeError('已有采集服务在运行，禁止用预安装覆盖')


def preinstall(journal, role, plan, stage, home, owner):
    """Deploy a fresh, inactive runtime. Never invent a peer, USB speed or keys."""
    check_new(role,home)
    if role=='cat':
        backup_units(journal,['usbdevice'])
        for path,(value,mode) in devices.gadget_files().items():
            journal.write(path,value,mode)
        configure_gadget_service(journal)
        run('nmcli','connection','reload')
        if not Path('/sys/class/net/usb0').exists() or gadget_unbound():
            run('systemctl','enable','usbdevice')
            run('systemctl','restart','usbdevice')
    for name in layout.DIRS[role]:
        folder=stage/name
        for p in sorted(folder.rglob('*')):
            rel=p.relative_to(folder)
            if (p.is_symlink() or not p.is_file() or not layout.runtime_source(rel)
                    or p.suffix in ('.desktop','.json')):
                continue
            payload=p
            if p.suffix in ('.sh','.py'):
                payload=layout.render(p.read_text(),plan)
                if p.suffix=='.py':
                    compile(payload,str(p),'exec')
            mode=0o755 if p.suffix=='.sh' or p.name in ('v4l2_capture','live_archive.py','archive_serve.py') else 0o644
            journal.write(home/name/rel,payload,mode,owner)
    if role=='arm':
        for path,value,mode in layout.assistant(home,plan):
            journal.write(path,value,mode,owner)
    return {}


def keys(journal, plan, home, owner):
    """Only public SSH halves and the per-pair 32-byte HMAC travel to Cat."""
    etc = Path('/etc/piper-cat')
    archive = home/'.config/piper-live-archive'
    owner_dir(etc, (0,0))
    owner_dir(archive, owner)
    host = plan['host_key']
    ethernet = devices.profile(plan)=='ethernet'
    remotes = [devices.LINK_IPS[n]['cat'] for n in devices.enabled_links(plan)]
    if not re.fullmatch(r'ssh-ed25519 [A-Za-z0-9+/]{65,100}={0,2}', host):
        raise ValueError('主机公钥格式不正确')
    result = {}
    for key_path, known, name, uid in (
            (etc/'storage_key', etc/'storage_known_hosts', 'storage', (0,0)),
            (archive/'id_ed25519', archive/'known_hosts', 'archive', owner)):
        if not key_path.exists():
            with tempfile.TemporaryDirectory(dir=journal.folder) as folder:
                key = Path(folder)/'id'
                run('ssh-keygen','-q','-t','ed25519','-f',key,'-N','')
                journal.write(key_path, key, 0o600, uid)
        if (key_path.is_symlink() or key_path.stat().st_uid != uid[0] or key_path.stat().st_mode & 0o077):
            raise RuntimeError('密钥权限或所有者异常 ' + str(key_path))
        result[name+'_pub'] = ' '.join(run('ssh-keygen','-y','-P','','-f',key_path).split()[:2])
        previous = known.read_text().splitlines() if known.exists() else []
        lines = [l for l in previous if not any(l.startswith(ip+' ') for ip in remotes)]
        journal.write(known, '\n'.join(lines+[ip+' '+host for ip in remotes])+'\n',0o600,uid)
    pair = home/layout.SHARED/'link.key'
    old = layout.json_at(home/layout.SHARED/'network.json')
    reuse = (plan.get('extend_links') or
             (not ethernet and pair.exists() and old.get('rndis_serial') == plan['rndis']['serial']))
    key = pair.read_bytes() if reuse else secrets.token_bytes(32)
    if len(key) != 32:
        raise RuntimeError('已有链路密钥长度异常')
    if plan.get('extend_links'):
        if sha(key) != plan['key_digest']:
            raise RuntimeError('已配对密钥发生变化')
        return result
    result['link'] = base64.b64encode(key).decode()
    return result


def prepare(journal, role, req, stage, home, owner):
    folder = Path(req['offline_dir'])
    if not folder.is_absolute():
        raise ValueError('安装包路径必须是绝对路径')
    if stage.exists():
        if stage.is_symlink():
            raise ValueError('非法暂存目录')
        shutil.rmtree(stage)
    stage.mkdir(mode=0o700)
    layout.stage_sources(role, stage)
    if role == 'arm':
        owner_dir(home/layout.SHARED, owner)
    argv = [PY,'-m','deploy.deps','prepare','--role',role,'--destination',stage,
            '--offline-dir',folder,'--home',home,'--user',req['user']]
    if req.get('offline'):
        argv.append('--offline')
    if req.get('vendor'):
        argv.extend(['--deb-dir',req['vendor']])
    run(*argv, timeout=4800, live=True)
    if role == 'cat':
        from . import gsusb
        gsusb.install(journal, stage, run)
    run('modprobe','gs_usb',check=False)
    run('udevadm','settle','--timeout=8',check=False)
    return devices.scan()


def camera_env(stage):
    return dict(os.environ, PIPER_CAT_NODE=str(stage/layout.NODE), PYTHONDONTWRITEBYTECODE='1')


def camera_info(stage):
    return json.loads(run(PY, '-m', 'deploy.cameras', 'scan', env=camera_env(stage), timeout=60))


def pause_video(journal):
    backup_units(journal, ['piper-cat-video'])
    stop(['piper-cat-video'])


def preview(journal, stage):
    path = journal.folder/'preview.pid'
    path.write_text(str(os.getpid()))
    os.environ.update(camera_env(stage))
    os.execv(PY, [PY,'-m','deploy.cameras','preview'])


def end_preview(journal):
    path = journal.folder/'preview.pid'
    if path.exists():
        pid = int(path.read_text())
        proc = Path('/proc', str(pid))
        if (proc/'cmdline').exists() and b'deploy.cameras\x00preview' in (proc/'cmdline').read_bytes():
            os.kill(pid, signal.SIGTERM)
            for _ in range(60):
                if not proc.exists():
                    break
                time.sleep(.1)
            if proc.exists():
                raise RuntimeError('相机预览尚未释放，请稍后重试')
        path.unlink(missing_ok=True)


def check_plan(role, plan):
    inventory = devices.scan()
    adapter = plan[role+'_can']
    matches = [x for x in inventory['can'] if x['serial']==adapter['serial']]
    if len(matches)!=1 or matches[0]['id_serial'] != adapter['id_serial']:
        raise RuntimeError('USB-CAN 发生变化，请重新发现')
    if devices.profile(plan)=='ethernet':
        lan.verify(plan,role,run)
        return
    if role == 'arm' and not any(x['serial']==plan['rndis']['serial'] and x['name']=='piperusb0'
                                 for x in inventory['rndis']):
        raise RuntimeError('RNDIS 设备已更换，请重新发现')


def existing_link(role, home, profile='usb_rndis'):
    folder = home/(layout.SHARED if role=='arm' else layout.NODE)
    key = folder/'link.key'
    if key.is_symlink() or not key.is_file() or key.stat().st_size!=32:
        raise RuntimeError('找不到已配对的链路密钥，请选完整安装')
    if not (home/layout.APP[role]/'config.json').is_file():
        raise RuntimeError('缺少已有的采集程序，请选完整安装')
    if role=='arm' and layout.json_at(folder/'network.json').get('connection_profile')!=profile:
        expected='千兆网线' if profile=='ethernet' else 'USB RNDIS'
        raise RuntimeError('仅补齐模式需要与已有采集链路一致，当前选择 '+expected)
    return key.read_bytes()


def begin_features(journal,role,plan,files,*,link=None):
    # Stop the timer before an in-progress adjustment. Do not enable the oneshot.
    units=timesync.units(role)
    saved=([timesync.CLIENT_UNIT] if role=='cat' else [])+units
    backup_units(journal,saved)
    if role=='arm':
        backup_units(journal,[preempt.UNIT])
    stop(saved)
    if role=='cat' and devices.profile(plan)=='ethernet' and timesync.stock_offline_ntp(run):
        # An isolated stock Debian image has no route to the public pools.
        # Do not bypass the clock client's idle, authentication or NTP checks.
        backup_units(journal,['ntp.service'])
        run('systemctl','disable','--now','ntp.service')
        print('Cat 无公网路由，已备份并停用未同步的原装 Debian NTP，使用 ARM 直连授时。',
              file=sys.stderr,flush=True)
    files.extend(timesync.files(role,plan,link=link))
    return units


def feature_result(role):
    good, text = timesync.status(role,run)
    result = dict(time_ready=good, time_message=text)
    if role=='arm':
        result['preempt']=preempt.verify(path=Path)
    return result


def supplement(journal,role,plan,home,owner):
    """An existing USB pair can add these features without reinstalling the capture stack."""
    link=existing_link(role,home,devices.profile(plan))
    if devices.profile(plan)=='ethernet':
        lan.verify(plan,role,run)
    if sha(link)!=plan['key_digest']:
        raise RuntimeError('已有链路密钥已变化，取消补齐')
    files=[]
    units=begin_features(journal,role,plan,files,link=link)
    if role=='arm':
        unit='/etc/systemd/system/piper-arm-preempt.service'
        files.append((unit,layout.ROOT/'arm/system-config'/unit[1:],0o644))
        base=home/layout.DOOR/'base_velocity.json'
        cfg=layout.json_at(base) or json.loads(layout.render((layout.ROOT/'arm'/layout.DOOR/base.name).read_text(),plan))
        if plan['base'] and not (home/layout.DOOR/'base_feed.py').is_file():
            raise RuntimeError('采集程序缺少手柄读取器，请用完整安装升级')
        journal.write(base,joystick.configure_base(cfg,plan),0o600,owner)
    for path,value,mode in files:
        journal.write(path,value,mode,(0,0))
    run('systemctl','daemon-reload')
    for unit in units:
        run('systemctl','enable',unit)
        run('systemctl','restart',unit)
    result={'warnings':[]}
    if role=='arm':
        result['preempt']=preempt.apply(journal,run,path=Path)
    journal.finish('applied')
    return result


def write_install(journal, role, plan, stage, home, owner):
    from .deps import system_files
    check_plan(role, plan)
    if role == 'cat':
        end_preview(journal)
        actual = layout.build_cameras(camera_info(home if plan.get('rebind') else stage),plan['assignments'])
        if actual != layout.build_cameras(plan['cameras'],plan['assignments']):
            raise RuntimeError('相机身份、端口或标定已变更，请重新预览')
    mjpeg = layout.uses_mjpeg(plan['cameras'])
    units = list(layout.SERVICES[role])
    files = [*layout.system(role, plan)]
    if not plan.get('rebind'):
        units += begin_features(journal,role,plan,files)
        files += [(path, src, mode) for path, (src, mode) in system_files(role, stage).items()]
    if plan.get('rebind'):
        # Only change camera identities on a bound pair.
        files = []
        units = ['piper-cat-rgb-uvc','piper-cat-video'] if role == 'cat' else []
    if role == 'cat' and mjpeg:
        # A previous RealSense install may have enabled this watcher on video.service.
        # Leave the old module on disk, and never bind it to a standard USB camera.
        watcher = 'piper-cat-rgb-uvc'
        units.remove(watcher)
        if not plan.get('rebind'):
            if not (stage/'.piper-build/standard-uvc').is_file():
                raise RuntimeError('相机型号在依赖编译后发生变化，请重新安装')
            if Path('/etc/systemd/system/piper-cat-rgb-uvc.service').exists():
                backup_units(journal,[watcher])
                stop([watcher])
                run('systemctl','disable',watcher)
    if role=='cat' and not plan.get('rebind'):
        from . import camera_memory
        if mjpeg and camera_memory.supported():
            files.extend(camera_memory.files(plan['cat_user']))
            units.insert(units.index('piper-cat-video'),camera_memory.SOCKET)
        irq='dwc3'
        if devices.profile(plan)=='ethernet':
            irq=devices.lan_binding(plan,'cat')['name']
        files.append(('/etc/systemd/system/piper-cat-net-irq.service.d/90-interface.conf',
                      '[Service]\nEnvironment=PIPER_NET_IRQ='+irq+'\n',0o644))
    backup_units(journal, units)
    stop(units)
    for path, value, mode in files:
        journal.write(path, value, mode, (0,0))
    for path, value, mode in layout.application(role, plan, home, stage):
        if plan.get('rebind') and path.name != 'config.json':
            continue
        journal.write(path, value, mode, owner)
    if not plan.get('rebind'):
        secret = base64.b64decode(plan['link'], validate=True)
        if len(secret) != 32:
            raise ValueError('链路密钥无效')
        journal.write(home/(layout.SHARED if role=='arm' else layout.NODE)/'link.key', secret, 0o600, owner)
        if role == 'cat':
            owner_dir(home/'.ssh', owner)
            auth = home/'.ssh/authorized_keys'
            text = auth.read_text() if auth.exists() else ''
            journal.write(auth, layout.authorized(text,plan), 0o600, owner)
            for folder in ('','raw','discarded','diagnostics'):
                owner_dir(home/layout.DATA/folder, owner)
            # Allow the unprivileged service to resolve SDK serials and read video nodes.
            vid,pid = ('1bcf','2d50') if mjpeg else ('8086','0b3a')
            rule = (f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="{vid}", ATTR{{idProduct}}=="{pid}", '
                    'GROUP="video", MODE="0660"\n')
            journal.write('/etc/udev/rules.d/72-piper-rgb.rules', rule)
            unit = '/etc/systemd/system/piper-cat-video.service.d/92-video-access.conf'
            journal.write(unit, '[Service]\nSupplementaryGroups=video\n')
        else:
            run('visudo','-cf','/etc/sudoers.d/piper-storage')
            owner_dir(home/'piper_calibration', owner)
            if plan.get('desktop'):
                for path, value, mode in layout.assistant(home, plan):
                    journal.write(path, value, mode, owner)
            Path('/mnt/piper_cat').mkdir(mode=0o755, exist_ok=True)
            if any(Path('/mnt/piper_cat').iterdir()):
                raise RuntimeError('挂载点有本地文件，未覆盖')
        run('udevadm','control','--reload-rules')
        if role == 'cat':
            run('udevadm','trigger','--action=change','--subsystem-match=usb',
                f'--attr-match=idVendor={vid}',f'--attr-match=idProduct={pid}')
            run('udevadm','settle','--timeout=10')
            run('sysctl', '-p', '/etc/sysctl.d/90-piper-capture.conf')
    if role == 'cat' and not mjpeg:
        state = RGB/'cameras.json'
        journal.record(state)['generated'] = True
        journal.save()
        run(PY, RGB/'camera_bindings.py', 'register', state,
            '--config', home/layout.NODE/'config.json', live=True)
    run('systemctl', 'daemon-reload')
    for unit in units:
        run('systemctl','enable',unit)
        run('systemctl','restart',unit,timeout=115)
    result={'warnings':[]}
    if role=='arm' and not plan.get('rebind'):
        result['preempt']=preempt.apply(journal,run,path=Path)
    journal.finish('applied')
    return result


def verify(role, home, *, features=False):
    required = [u for u in layout.SERVICES[role] if u != 'piper-leader-can-up']
    if role == 'cat' and layout.uses_mjpeg(layout.json_at(home/layout.NODE/'config.json').get('cameras')):
        required.remove('piper-cat-rgb-uvc')
    if role == 'arm' and run('systemctl','show','-p','Result','--value','piper-leader-can-up') != 'success':
        raise RuntimeError('主臂 CAN 接口初始化失败')
    for _ in range(24):
        missing = [unit for unit in required if run('systemctl','is-active',unit,check=False)!='active']
        if not missing:
            break
        time.sleep(.5)
    if missing:
        raise RuntimeError('服务未就绪 ' + ', '.join(missing))
    if role=='arm':
        exe = home/layout.SHARED/'.venv-py310/bin/python'
        directory = home/layout.DOOR
        # Check the authenticated link, mount and actual camera data; no arm buses are opened.
        script = """import json,sys,time
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from hardware import Cameras,check_interfaces
from storage import require_storage
from transport_switch import wait_cameras
cfg=json.loads((Path(sys.argv[1])/'config.json').read_text())
require_storage(cfg)
assert (Path(cfg['data_root'])/'raw').is_dir()
check_interfaces(cfg)
cam=Cameras(cfg)
try:
    wait_cameras(cam,lambda:False)
    print('Direct link + SSHFS + camera preview OK')
finally:
    cam.close()"""
        run('runuser','-u',home.name,'--',exe,'-B','-c',script,directory,timeout=32)
    return dict(services=list(required), verified=True, **(feature_result(role) if features else {}))


def undo(journal):
    from . import wifi
    journal.precheck()
    preempt.precheck(journal,path=Path)
    end_preview(journal)
    units = journal.meta['services']
    # Never stop the USB gadget that carries our management connection.
    affected = [u for u in units if u != 'usbdevice']
    stop(affected)
    for unit in affected:
        if not units[unit]['enabled']:
            run('systemctl','disable',unit,check=False)
    joystick.undo_network(journal,run)
    radio = journal.meta.get('wifi')
    if radio:
        from . import wifi_peer
        wifi_peer.remove(journal,run)
        wifi.deactivate(journal.meta['role'], {'wifi':radio}, run)
    # Removing an active NM file drops SSH immediately on Ubuntu. Both nodes
    # must finish undo over this link before releasing either port.
    journal.restore(defer=lan.deferred(journal) if journal.meta.get('lan') else ())
    if any(p.endswith(('/updates/piper/gs_usb.ko','/updates/piper/aic_load_fw.ko',
                       '/updates/piper/aic8800_fdrv.ko')) for p in journal.meta.get('files', {})):
        run('depmod','-a')
    # A boot menu failure must not suppress unrelated service recovery.
    boot_error = None
    try:
        preempt.after_restore(journal,run,path=Path)
    except Exception as exc:
        boot_error = exc
    run('systemctl','daemon-reload')
    run('udevadm','control','--reload-rules')
    run('nmcli','connection','reload',check=False)
    if radio:
        wifi.restore(journal.meta['role'], radio, run)
    joystick.undo_network(journal,run,restored=True)
    for unit in sorted(affected,key=lambda u: (u=='piper-cat-video', u=='piper-cat-node')):
        if units[unit]['enabled']:
            run('systemctl','enable',unit)
        if units[unit]['active']:
            run('systemctl','start',unit)
    if boot_error:
        raise RuntimeError('内核设置回退未完成，请勿重启，修复后重试。'+str(boot_error)) from boot_error
    journal.finish('reverted')
    return dict(reverted=True)


def execute(req):
    role, user = req['role'], req['user']
    if role not in layout.APP:
        raise ValueError('非法设备角色')
    who = pwd.getpwnam(user)
    layout.account(user, who.pw_dir)
    owner = (who.pw_uid, who.pw_gid)
    home = Path(who.pw_dir)
    action = req['action']
    if role=='arm' and action in ('direct-up','direct-down'):
        from . import direct
        if action == 'direct-down':
            return direct.down(req['tag'])
        idle(role,home)
        return direct.up(req['tag'],req['interface'])
    if action == 'history':
        return history()
    if action == 'verify':
        return verify(role,home,features=not req.get('reuse'))
    if action=='ipc-info' and role=='arm':
        return Journal(req['tag']).meta.get('ipc')
    if action=='lan-inspect':
        return lan.inspect(role,req['installed'],run,dev=req.get('interface',''),peer_mac=req.get('peer_mac',''))
    if action=='lan-restore':
        saved=Journal(req['tag'])
        if saved.meta['status']!='reverted':
            raise RuntimeError('当前批次尚未回退')
        return lan.restore(saved,run)
    if action=='check-features':
        idle(role,home)
        return feature_result(role)
    if action not in ('stop-preview','finish','precheck','commit'):
        idle(role,home)
    state = Journal(req['tag'], create=action in ('network','prepare','keys','reuse','begin'))
    stage = state.folder/'stage'
    plan = req.get('plan', {})
    if action == 'begin':
        # Ignore this same batch on reconnect, never layer a new install over an interrupted one.
        for tag, status in history():
            if tag != state.tag and status in ('preparing','applied'):
                state.finish('reverted')
                raise RuntimeError('有未完成的部署 '+tag+'，请先回退该批次')
        return dict(ready=True)
    if action == 'precheck':
        idle(role,home)
        state.precheck()
        preempt.precheck(state,path=Path)
        return {}
    if action == 'rollback':
        return undo(state)
    if action in ('finish','commit'):
        if action=='commit':
            state.finish('installed')
        if stage.is_dir():
            shutil.rmtree(stage)
        return {}
    if state.meta['status'] not in ('preparing','applied'):
        raise RuntimeError('此部署批次已结束')
    if action.startswith('wifi-') or action=='extend-links':
        from . import extra_links, wifi
        if action=='wifi-deps' and role=='arm':
            from . import radio_setup
            name = radio_setup.prepare(state, run, req.get('offline_dir') or '', req.get('wifi_arm', ''))
            return dict(ready=True, aic_radio=name)
        if action=='wifi-scan':
            return extra_links.radio_scan(role)
        if action=='wifi-driver' and role=='cat':
            from . import wifi_driver
            return dict(interface=wifi_driver.install(state,layout.ROOT/'wifi-driver.tar.gz',run))
        if action=='wifi-current' and role=='arm':
            return extra_links.current_network(req['arm'], req['cat'], run)
        if action=='wifi-up':
            state.meta['role']=role
            return extra_links.setup(state,role,plan,run,active=req.get('active',False))
        if action=='wifi-check':
            checked = wifi.verify(role,plan,run)
            return dict(ready=True, verified_ap80=checked.get('verified_ap80') is True)
        if action=='extend-links':
            return extra_links.update(state,role,plan,home,owner,run)
    if action=='lan-prepare':
        return lan.prepare(state,role,plan,run)
    if action=='lan-activate':
        return lan.activate(state,role,run)
    if action == 'check-new':
        check_new(role,home)
        return {}
    if action == 'preinstall':
        if plan[role+'_user']!=user or plan[role+'_home']!=str(home):
            raise ValueError('预安装账户不一致')
        return preinstall(state,role,plan,stage,home,owner)
    if action=='existing':
        result={'key_digest':sha(existing_link(role,home,devices.profile(req)))}
        net=layout.json_at(home/(layout.SHARED if role=='arm' else layout.NODE)/'network.json')
        if devices.profile(req)=='ethernet' and 'usb_rndis' in net.get('paired_profiles',[]):
            result['paired_rndis']=net.get('rndis_serial')
        if 'wifi' in net.get('paired_profiles',[]):
            result['wifi']=dict(name=net['wifi_interface'],mac=net['wifi_mac'])
            result['wifi_ap80']=net.get('wifi_ap80') is True
        return result
    if action=='joystick-network' and role=='cat':
        if not os.access('/usr/bin/nc',os.X_OK):
            raise RuntimeError('请先安装 Cat 的 netcat-openbsd，或使用完整安装')
        return joystick.configure_network(state,req['connection'],req.get('management'),run)
    if action=='joystick-keys' and role=='arm':
        joystick_keys=joystick.arm_install(state,home,owner,req['connection'],run,owner_dir)
        state.meta['ipc']=dict(joystick.target(req['connection']),ipc_key=req['connection']['ipc_key'])
        state.save()
        return joystick_keys
    if action=='joystick-relay' and role=='cat':
        joystick.relay_authorization(state,home,owner,req['connection'],owner_dir)
        return {}
    if action == 'network':
        for name in ('nmcli','ip','udevadm'):
            if not shutil.which(name):
                raise RuntimeError('缺少 '+name+'，请先准备含 NetworkManager 和 udev 的系统镜像')
        return network(state,role,req)
    if action == 'prepare':
        return prepare(state,role,req,stage,home,owner)
    if action == 'reuse':
        stage.mkdir(mode=0o700,exist_ok=True)
        layout.stage_sources(role,stage)
        return devices.scan()
    if action in ('keys','apply','supplement'):
        if (plan[role+'_user'] != user or plan[role+'_home'] != str(home)
                or not re.fullmatch('[a-f0-9]{16}',plan['pair_id'])):
            raise ValueError('安装账户或设备配对信息不符')
        if action=='supplement':
            return supplement(state,role,plan,home,owner)
        if action=='keys' and role=='arm':
            return keys(state,plan,home,owner)
        if action=='apply':
            return write_install(state,role,plan,stage,home,owner)
    if role=='cat':
        actual_stage = home if req.get('reuse') else stage
        if action=='scan-cameras':
            pause_video(state)
            return camera_info(actual_stage)
        if action=='preview':
            preview(state,actual_stage)
        if action=='stop-preview':
            end_preview(state)
            return {}
    raise ValueError('未知安装步骤 ' + action)


def main():
    if os.geteuid()!=0:
        raise RuntimeError('部署操作需要 sudo')
    req = json.loads(Path(sys.argv[1]).read_bytes())
    os.umask(0o022)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (STATE/'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_NB | fcntl.LOCK_EX)
        with contextlib.redirect_stdout(sys.stderr):
            result = execute(req)
    print(json.dumps(result,ensure_ascii=False),flush=True)


if __name__ == '__main__':
    main()
