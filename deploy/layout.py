"""Build installation files from templates. Never use the old machine's hardware identities."""
import json
from pathlib import Path
import re

from . import devices
from .cameras import build_cameras

ROOT = Path(__file__).resolve().parents[1]
DOOR = 'piper_teleop_cat_door'
SHARED = 'piper_teleop_cat'
NODE = 'piper_wired_node'
DATA = 'Piper网线遥操数据'
APP = {'arm': DOOR, 'cat': NODE}
DIRS = {'arm': (DOOR, SHARED, 'piper_live_archive'), 'cat': (NODE, 'piper_archive')}
USER = re.compile('[a-z_][a-z0-9_-]{0,30}')
SERVICES = {
    'arm': ('piper-leader-can-up', 'piper-arm-rt', 'piper-cat-storage'),
    'cat': ('piper-cat-net-irq', 'piper-cat-camera-irq', 'piper-cat-rgb-uvc',
            'piper-cat-node', 'piper-cat-video')
}


def account(user, home):
    if not USER.fullmatch(user) or user == 'root' or home != '/home/' + user:
        raise ValueError('请使用具有 sudo 权限且家目录在 /home/用户名 的普通账户')


def render(text, plan):
    for role in ('arm', 'cat'):
        account(plan[role+'_user'], plan[role+'_home'])
    # Expand placeholders simultaneously, including when a login starts with arm or cat.
    text = re.sub(r'/home/(arm|cat)(?=/|\b)', lambda m: plan[m[1]+'_home'], text)
    return (text.replace('cat@', plan['cat_user']+'@')
            .replace('User=cat\n', 'User='+plan['cat_user']+'\n')
            .replace(' != arm ]', ' != '+plan['arm_user']+' ]')
            .replace('uid=1000,gid=1000,', 'uid=%d,gid=%d,' % (plan['arm_uid'], plan['arm_gid'])))


def json_at(path):
    return json.loads(path.read_bytes()) if path.exists() else {}


def uses_mjpeg(cameras):
    return bool(cameras) and all(c.get('identity_method') == 'uvc_port' and
                                 c.get('pixel_format') == 'MJPG' for c in cameras)


def configs(role, plan, existing):
    default = ROOT / role / APP[role]
    cfg = json_at(default/'config.json')
    # A full installation upgrades the old factory value on both endpoints.
    # Keep explicit tuning and do not change torque during a camera-only rebind.
    previous = existing.get('gripper_effort')
    if (not plan.get('rebind') and not plan.get('supplement')
            and type(previous) is int and previous == 500):
        existing = existing.copy()
        del existing['gripper_effort']
    cfg.update(existing)
    cfg['cameras'] = build_cameras(plan['cameras'], plan['assignments'])
    if role == 'arm' and not existing:
        cfg['leader_gripper_closed_raw'] = 0  # re-measured on manual follow startup
    mode = plan.get('mode', [1280, 720, 30])
    mjpeg = uses_mjpeg(cfg['cameras'])
    cfg['camera_backend'] = 'remote_v4l2_mjpeg_passthrough' if mjpeg else 'remote_v4l2_jpeg95_single_encode'
    allowed = ((1280, 720, 30), (1920, 1080, 30), (1920, 1200, 30)) if mjpeg else ((1280, 720, 30), (640, 480, 30))
    if tuple(mode) not in allowed:
        raise ValueError('不支持的相机分辨率')
    cfg.update(zip(('width','height','fps'), mode))
    cfg.pop('home_plan', None)
    cfg['remote_data_root'] = str(Path(plan['cat_home']) / DATA)
    cfg['data_root'] = '/mnt/piper_cat' if role == 'arm' else cfg['remote_data_root']
    network = json_at(ROOT / role / (SHARED if role == 'arm' else NODE) / 'network.json')
    return devices.build_configs(role, plan, cfg, network)


def runtime_source(rel):
    """Whitelist only shipped source. No logs, recordings, robot model, caches or credentials."""
    if rel.match('leader_mount*.json'):
        return False
    if any(part.startswith('.') or part in ('__pycache__', 'cat_side', 'logs', 'robot_model')
           for part in rel.parts):
        return False
    if rel.name.startswith(('test_', 'patch_', 'fix_', 'repair_')) or rel.name in ('home_planner.py', 'network.arm.json'):
        return False
    return rel.suffix in ('.py', '.sh', '.json', '.desktop', '.c', '.onnx') or rel.name == 'v4l2_capture'


def stage_sources(role, destination):
    import shutil
    for name in DIRS[role]:
        base = ROOT / role / name
        for p in base.rglob('*'):
            rel = p.relative_to(base)
            if p.is_symlink() or not p.is_file() or not runtime_source(rel):
                continue
            if len(rel.parts) > 1 and rel.parts[0] != 'tools':
                continue
            target = destination/name/rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, target)


def application(role, plan, home, stage):
    """Yield files owned by the local operator, retaining local tuning and task settings."""
    cfg, network = configs(role, plan, json_at(home/APP[role]/'config.json'))
    for folder in DIRS[role]:
        base = stage / folder
        for p in sorted(base.rglob('*')):
            if not p.is_file() or p.is_symlink() or '__pycache__' in p.parts:
                continue
            rel = p.relative_to(base)
            if any(s.startswith('.') for s in rel.parts):
                continue
            target = home / folder / rel
            if rel.name in ('link.key', 'config.json', 'network.json') or rel.match('leader_mount*.json'):
                continue
            if rel.name == 'home_plan.json':
                continue
            if rel.name == 'base_velocity.json':
                if plan.get('rebind'):
                    continue
                base_cfg = json_at(target) or json.loads(render(p.read_text(), plan))
                from .joystick import configure_base
                yield target, configure_base(base_cfg,plan), 0o600
                continue
            if rel.suffix == '.json' and target.exists():
                continue
            if rel.suffix in ('.py', '.sh', '.desktop', '.json'):
                value = render(p.read_text(), plan)
                if rel.suffix == '.py':
                    compile(value, str(p), 'exec')
                if rel.suffix == '.desktop' and role == 'arm':
                    yield home/'.local/share/applications'/p.name, value, 0o755
                    yield desktop(home, plan)/p.name, value, 0o755
            else:
                value = p
            mode = 0o755 if rel.suffix in ('.sh', '.desktop') or p.name in (
                'live_archive.py', 'archive_serve.py', 'v4l2_capture') else 0o644
            yield target, value, mode
    if role == 'arm':
        yield home/DOOR/'home_plan.json', {'enabled': False}, 0o600
    if plan.get('rebind'):
        old = json_at(home/APP[role]/'config.json')
        if not old:
            raise ValueError('请先完成双端安装')
        if uses_mjpeg(old.get('cameras')) != uses_mjpeg(cfg['cameras']):
            raise ValueError('更换相机型号请先使用完整安装')
        cfg = dict(old, **{k: cfg[k] for k in ('cameras','width','height','fps','camera_backend')})
    yield home/APP[role]/'config.json', cfg, 0o600
    yield home/(SHARED if role == 'arm' else NODE)/'network.json', network, 0o600


def desktop(home, plan):
    directory = Path(plan.get('desktop', home/'Desktop'))
    if not directory.is_relative_to(home) or directory == home or '..' in directory.parts:
        raise ValueError('桌面目录不在用户主目录内')
    return directory


def system(role, plan):
    base = ROOT / role / 'system-config'
    generated = devices.system_files(role, plan)
    for p in base.rglob('*'):
        if not p.is_file() or p.is_symlink() or '__pycache__' in p.parts:
            continue
        path = '/' + str(p.relative_to(base))
        if (path in generated or path == '/etc/init.d/.usb_config'
                or path.startswith(('/etc/udev/', '/etc/NetworkManager/'))):
            continue
        if p.name in ('piper-follower-can-up', 'piper-follower-can-up.service',
                      'piper-calibration-can0-up.py'):
            continue
        if path.startswith('/opt/') and p.suffix != '.py':
            continue
        mode = 0o755 if path.startswith(('/usr/', '/opt/')) else 0o644
        value = render(p.read_text(), plan)
        if role == 'cat' and uses_mjpeg(plan.get('cameras')):
            if p.name == '80-require-patched-uvc.conf':
                value = '[Service]\nEnvironment=PIPER_RGB_DRIVER=uvcvideo\n'
            if p.name == 'piper-cat-video.service':
                value = value.replace('single-encode JPEG95', 'native USB MJPEG')
        yield path, value, mode
    for path, (text, mode) in generated.items():
        yield path, text, mode
    if role == 'arm':
        profile = devices.profile(plan)
        yield '/etc/piper-cat/storage_transport', profile + '\n', 0o600
        yield '/etc/sudoers.d/piper-storage', storage_sudo(plan), 0o440


def storage_sudo(plan):
    return ''.join(plan['arm_user'] + ' ALL=(root) NOPASSWD: /usr/local/sbin/piper-cat-storage-transport '
                   + name + '\n' for name in devices.enabled_links(plan))


def authorized(existing, plan):
    """Replace just the two keys managed for this pair; leave unrelated lines intact."""
    prefix = 'piper-install-' + plan['pair_id'] + '-'
    source = ','.join(devices.LINK_IPS[n]['arm'] for n in devices.enabled_links(plan))
    lines = existing.splitlines()
    for name, command in [('storage', 'internal-sftp'),
                          ('archive', '/usr/bin/python3 -I '+plan['cat_home']+'/piper_archive/archive_serve.py')]:
        pub = plan[name+'_pub']
        if not re.fullmatch(r'ssh-ed25519 [A-Za-z0-9+/]{65,100}={0,2}', pub):
            raise ValueError('SSH 公钥格式无效')
        # A transport change must retire the previous source for the same pair.
        # Keep unrelated keys and all hand-written restrictions intact.
        restriction = f'restrict,from="{source}",command="{command}" '
        allowed = '(?:' + '|'.join(re.escape(ips['arm']) for ips in devices.LINK_IPS.values()) + ')'
        sources = allowed + '(?:,' + allowed + '){0,2}'
        managed = re.compile(r'restrict,from="' + sources + r'",command="' + re.escape(command)
                             + r'" ssh-ed25519 [A-Za-z0-9+/]{65,100}={0,2} ' + re.escape(prefix + name))
        lines = [line for line in lines if not managed.fullmatch(line)]
        lines.append(restriction + pub + ' ' + prefix + name)
    return '\n'.join(lines) + '\n'


def assistant_sources():
    from .transport import deploy_files
    sources = list(deploy_files(ROOT))
    sources.extend(p.relative_to(ROOT) for p in (ROOT/'deploy/tests').glob('*.py')
                   if p.is_file() and not p.is_symlink())
    if (ROOT/'README.md').is_file() and not (ROOT/'README.md').is_symlink():
        sources.append(Path('README.md'))
    return sources


def snapshot_assistant(destination):
    """Rollbacks can remove the installed wizard while it still needs to run cleanup."""
    import shutil
    for rel in assistant_sources():
        target = destination / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, target)


def assistant(home, plan):
    """Keep a source copy for subsequent deployments without requiring the download drive."""
    root = home/'.local/share/piper-installer'
    for rel in assistant_sources():
        if (ROOT/rel).resolve() == root/rel:
            continue
        yield root/rel, ROOT/rel, 0o755 if rel.suffix=='.sh' else 0o644
    launcher = ('[Desktop Entry]\nType=Application\nName=PiPER 部署与相机配置\n'
                'Exec=/bin/bash '+str(root/'install.sh')+'\n'
                'Terminal=true\nIcon=preferences-system\nCategories=Settings;\n')
    for where in (desktop(home, plan),home/'.local/share/applications'):
        yield where/'PiPER-部署助手.desktop',launcher,0o755
