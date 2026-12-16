"""Install three DCXIN cameras from an SSH terminal using the desktop transaction."""
import argparse
import getpass
import hmac
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import warnings

from . import cameras, layout, session, transport


def arguments(argv):
    p = argparse.ArgumentParser(prog='./install.sh --headless', allow_abbrev=False,
        description='普通账户使用 SSH -t 部署三台 DCXIN，初装默认 1280×720 30 fps。')
    net = p.add_mutually_exclusive_group()
    net.add_argument('--host', type=transport.host_ip, help='Cat 管理 IPv4，默认直连 USB RNDIS')
    net.add_argument('--direct', metavar='IFACE', help='通过指定的空闲网口临时连接 Cat')
    net.add_argument('--ethernet', metavar='IFACE', help='使用指定的千兆网口直连 Cat 进行部署和采集')
    p.add_argument('--prepare-only', action='store_true',
                   help='初装时先通过管理网线安装依赖、驱动和程序，不配对、不启动采集服务')
    p.add_argument('--offline-dir', type=Path, help='包含 arm/ 和 cat/ 的离线包目录')
    p.add_argument('--fingerprint', required=True, help='已核对的 Cat ED25519 SSH 指纹 SHA256:…')
    p.add_argument('--camera-ports', required=True, help='腕部、左上、右上的 USB 端口，例如 8-1.2,8-1.3,8-1.4')
    p.add_argument('--safe-to-install', action='store_true', required=True,
                   help='确认采集和归档已退出，现场无人操作，两臂断电或可靠支撑，允许重启服务。'
                        '夹爪默认指令从 0.5 N·m 提高到 5 N·m，请确认夹具适用')
    args = p.parse_args(argv)
    if args.prepare_only and not (args.direct or (args.host and args.host != session.USB)):
        p.error('预安装需要 --direct 或管理网线的 --host 地址')
    if not re.fullmatch(r'SHA256:[A-Za-z0-9+/]{43}', args.fingerprint):
        p.error('请输入完整的 OpenSSH SHA256 指纹')
    port = args.direct if args.direct is not None else args.ethernet
    if port is not None and not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}', port):
        p.error('直连网口名称无效')
    ports = [port.strip() for port in args.camera_ports.split(',')]
    if len(ports) != 3 or len(set(ports)) != 3 or not all(
            re.fullmatch(r'[0-9]+-[0-9]+(?:\.[0-9]+)*', port) for port in ports):
        p.error('请按腕部、左上、右上顺序指定三个不同的 DCXIN 物理端口')
    args.camera_ports = ports
    if args.offline_dir is not None:
        args.offline_dir = args.offline_dir.resolve()
        if not all((args.offline_dir / role / 'manifest.json').is_file() for role in ('arm','cat')):
            p.error('离线目录需要同时包含 arm/manifest.json 和 cat/manifest.json')
    return args


def bootstrap(args, password):
    # On a fresh host connect() needs these before prepare() can install packages.
    commands = ['ssh', 'ssh-keyscan', 'nmcli', 'ip', 'udevadm']
    if args.direct or args.ethernet:
        commands += ['/usr/sbin/dnsmasq', 'ethtool', 'ping']
    if all(shutil.which(cmd, path=os.defpath + ':/usr/sbin:/sbin') for cmd in commands):
        return
    cmd = ['sudo', '-k', '-S', '-p', '', '--', session.PY, '-B', '-m', 'deploy.deps',
           'bootstrap', '--role', 'arm', '--offline-dir',
           str(args.offline_dir or '/var/cache/piper-bootstrap')]
    if args.offline_dir:
        cmd.append('--offline')
    subprocess.run(cmd, input=(password + '\n').encode(), cwd=layout.ROOT, check=True)


def assignments(ports, previous):
    saved = previous.get('assignments', {})
    requested = {f'cam{i}': dict(factory_serial='dcxin-' + port,
                                rotation=cameras.ROLES[f'cam{i}'][3])
                 for i, port in enumerate(ports)}
    if saved:
        if ({k:v.get('factory_serial') for k,v in saved.items()} !=
                {k:v['factory_serial'] for k,v in requested.items()}):
            raise ValueError('端口顺序与已有视角不符，请用图形部署助手核对，未覆盖已有映射')
        return saved
    return requested


def check_board(job, mapping):
    # Only request the existing board's view identities, never its keys or logs.
    old = json.loads(job.board.py('-c', """import json,pathlib
p=pathlib.Path.home()/'piper_wired_node'/'config.json'
cfg=json.loads(p.read_bytes()) if p.exists() else {}
print(json.dumps({c['name']:[c.get('factory_serial'),c.get('preview_rotation_cw',0)]
                  for c in cfg.get('cameras',[])}))"""))
    if old and old != {k:[v['factory_serial'],v['rotation']] for k,v in mapping.items()}:
        raise ValueError('Cat 已有其他视角配置，请先用图形部署助手核对')


def trust_desktop(desktop, log, *, prepare_only=False):
    env = os.environ.copy()
    runtime = Path('/run/user') / str(os.getuid())
    if (runtime/'bus').is_socket():
        env.update(XDG_RUNTIME_DIR=str(runtime), DBUS_SESSION_BUS_ADDRESS='unix:path='+str(runtime/'bus'))
    for name in ('PiPER-部署助手.desktop','Piper-LubanCat-开门版.desktop','MIT调参.desktop'):
        if prepare_only and name != 'PiPER-部署助手.desktop':
            continue
        try:
            subprocess.run(['gio','set',str(desktop/name),'metadata::trusted','true'],
                           env=env, check=True, timeout=4, capture_output=True)
        except (OSError, subprocess.SubprocessError):
            log('无法设置桌面启动权限，请登录桌面后右键选择「允许启动」 ' + name)


def deploy(args, arm_password, cat_password, log):
    def confirm(dest, fingerprint):
        if not hmac.compare_digest(args.fingerprint, fingerprint):
            raise RuntimeError(f'{dest} SSH 指纹不符，未发送登录凭据')
        return True

    options = dict(host=args.host or '', direct=args.direct or '', cat_user='cat',
                   arm_password=arm_password, cat_password=cat_password,
                   offline_dir=str(args.offline_dir or ''), pair_joystick=False)
    if args.ethernet:
        options.update(connection_profile='ethernet',ethernet_interface=args.ethernet)
    job = session.Session(options, log, confirm)
    stopping = False
    failure = None

    def interrupt(signum, frame):
        nonlocal stopping
        # SSH disconnects deliver SIGHUP, sometimes followed by SIGTERM.
        # Only the first signal should interrupt work, never the rollback.
        if not stopping:
            stopping = True
            raise KeyboardInterrupt('收到 ' + signal.Signals(signum).name)

    handlers = {s: signal.signal(s, interrupt)
                for s in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
    try:
        mapping = assignments(args.camera_ports, job.previous)
        base = job.previous['base']
        if base and not layout.json_at(job.home/layout.DOOR/'base_velocity.json').get('require_for_record'):
            raise ValueError('手柄配置有自定义录制策略，请用图形部署助手核对')
        bootstrap(args, arm_password)
        log('部署批次 ' + job.tag)
        if args.prepare_only:
            job.open()
            for role in ('arm','cat'):
                job.start(role)
                job.step(role,'check-new')
        else:
            job.connect()
        check_board(job, mapping)
        found = job.prepare()
        arm = session.select(found['arm'], label='主臂 USB-CAN')
        cat = session.select(found['cat'], label='从臂 USB-CAN')
        cameras.build_cameras(found['cameras'], mapping)
        if not job.previous['assignments']:
            job.previous['mode'] = [1280,720,30]
        if args.prepare_only:
            plan=job.common_plan(False)
            for role in ('cat','arm'):
                job.step(role,'preinstall',plan=plan)
            for role in ('cat','arm'):
                job.step(role,'commit')
            job.pending=False
        else:
            plan = job.make_plan(arm['serial'], cat['serial'], mapping, base)
            for warning in job.install(plan):
                log('提示 ' + warning)
    except BaseException as exc:
        stopping = True
        failure = exc
        try:
            job.cancel()
        except Exception as rollback:
            failure = RuntimeError(f'{exc}，回退未完成，保留批次 {job.tag}。{rollback}')
            raise failure from rollback
        raise
    finally:
        stopping = True
        try:
            job.close()
        except Exception as close_error:
            status = str(failure) if failure is not None else '安装已提交'
            raise RuntimeError(f'{status}，批次 {job.tag} 清理管理连接失败。{close_error}') from close_error
        finally:
            for sig, previous in handlers.items():
                signal.signal(sig, previous)
    if args.prepare_only:
        trust_desktop(job.desktop, log, prepare_only=True)
        log('预安装完成，尚未配对或启用控制服务。接通 USB 3 后请去掉 --prepare-only 完成安装。')
        return
    trust_desktop(job.desktop, log)
    log('双端安装与自检完成，备份批次 ' + job.tag)


def main(argv=None):
    args = arguments(argv)
    if platform.system() != 'Linux' or platform.machine() != 'x86_64' or os.geteuid() == 0:
        sys.exit('请在 Ubuntu x86_64 采集主机上以普通桌面账户运行，不要加 sudo')
    try:
        # Never let getpass fall back to echoing a password on an SSH pipe.
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            arm = getpass.getpass('ARM sudo password: ')
            cat = getpass.getpass('Cat SSH password: ')
    except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        sys.exit('未读取密码，请使用 ssh -t 分配终端')
    def clean(message):
        text = str(message)
        for password in (arm, cat):
            if password:
                text = text.replace(password, '***')
        return text
    def log(message):
        try:
            print(clean(message), flush=True)
        except OSError:
            # A lost SSH terminal must not break logging inside rollback_pair.
            pass
    try:
        deploy(args, arm, cat, log)
    except (Exception, KeyboardInterrupt) as exc:
        sys.exit(clean(exc) or type(exc).__name__)


if __name__ == '__main__':
    main()
