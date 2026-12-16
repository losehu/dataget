"""Unprivileged X1W joystick installer. One JSON request on stdin.

Run as the IPC account, never via sudo. Precheck, rollback and history
work even after the ROS installation or the staging tree has disappeared.
"""
import base64
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import signal
import stat
import subprocess
import sys
import tempfile


SOURCE = Path(__file__).resolve().parents[1] / 'ipc/x1w_joystick_feed'
PY = 'x1w_joystick_feed.py'
SH = 'x1w_joystick_feed.sh'
AUTH = '.ssh/authorized_keys'
FILES = (PY, SH, AUTH)
TAG = re.compile(r'[0-9]{8}-[0-9]{6}-[a-f0-9]{8}')
MARKER = 'piper-x1w-joystick'
STORE = '.piper-joystick-deploy'
HUMBLE = Path('/opt/ros/humble/setup.bash')
DRIVER_SETUP = 'jll_pro/code/nav/install/setup.bash'


def _atomic(path, content, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.x1w-', delete=False) as out:
        tmp = Path(out.name)
        try:
            os.fchmod(out.fileno(), mode)
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
            tmp.replace(path)
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)


def _directory(path, private=False):
    st = path.lstat()
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid()
            or st.st_mode & (0o077 if private else 0o022)):
        raise RuntimeError('目录所有者或权限异常，请核对 ' + str(path))


def _current(path):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None, None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1:
        raise RuntimeError('拒绝替换非当前账户所有的普通文件或链接 ' + str(path))
    return path.read_bytes(), stat.S_IMODE(st.st_mode)


def _digest(content):
    return hashlib.sha256(content).hexdigest() if content is not None else None


def _pubkey(text):
    # Only a bare OpenSSH Ed25519 key. Never copy a caller-supplied option or comment.
    parts = text.split()
    if (len(parts) < 2 or parts[0] != 'ssh-ed25519' or any(c in text for c in '\r\n\0')):
        raise ValueError('需要一行 ssh-ed25519 公钥')
    key = parts[1]
    blob = base64.b64decode(key, validate=True)
    if len(blob) != 51 or not blob.startswith(b'\0\0\0\x0bssh-ed25519\0\0\0\x20'):
        raise ValueError('无效的 Ed25519 公钥')
    return key


def authorized(existing, home, pub, cat_ip):
    """Preserve unrelated authorizations. Refuse a key also usable for a shell."""
    ip = ipaddress.IPv4Address(cat_ip)
    if not ip.is_private or ip.is_loopback or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        raise ValueError('请指定 Cat 连接工控机的局域网 IPv4 地址')
    key = _pubkey(pub)
    command = f'restrict,command="{home / SH}"'
    marker = f'{MARKER}-{ip}'
    line = f'from="{ip}",{command} ssh-ed25519 {key} {marker}\n'.encode()
    keep = []
    for raw in existing.splitlines(keepends=True):
        fields = raw.strip().split()
        if not fields or fields[0].startswith(b'#'):
            keep.append(raw)
            continue
        if len(fields) == 4 and fields[1] == b'ssh-ed25519':
            previous = re.fullmatch(rb'from="([0-9.]+)",' + re.escape(command.encode()), fields[0])
            if (previous and fields[3] == MARKER.encode()+b'-'+previous[1]
                    and (fields[3] == marker.encode() or fields[2] == key.encode())):
                continue  # Refresh a managed key or its Cat source IP, never another pair.
        if key.encode() in fields:
            if (len(fields) >= 3 and fields[0] == command.encode()
                    and fields[1:3] == [b'ssh-ed25519', key.encode()]):
                continue  # Migrate the original README's exact forced command.
            raise RuntimeError('手柄公钥已有其他授权，未改动。请使用独立的手柄密钥')
        keep.append(raw)
    prefix = b''.join(keep)
    if prefix and not prefix.endswith(b'\n'):
        prefix += b'\n'
    return prefix + line


def _wrapper(home, domain):
    """Pin the verified environment at install time. Never use the SSH client's arguments."""
    text = (SOURCE/SH).read_text().replace('/home/galileo', str(home))
    if domain == 0:
        # JLL Pro already publishes the joystick. No private SDK and no fallback.
        for old, new in (
            ('source "$HOME/galileo_nav_stack/setup.bash" >&2',
             f'source "{HUMBLE}" >&2\n    source "$HOME/{DRIVER_SETUP}" >&2'),
            ('export ROS_DOMAIN_ID=22', 'export ROS_DOMAIN_ID=0 RMW_IMPLEMENTATION=rmw_zenoh_cpp'),
            ('--hz 50 --domain 22', '--hz 50 --mode existing --domain 0'),
        ):
            if text.count(old) != 1:
                raise RuntimeError('手柄受限入口与安装器版本不匹配')
            text = text.replace(old, new)
    return text.encode()


def check(home):
    setup = home / 'galileo_nav_stack/setup.bash'
    domain, args = 22, []
    if not setup.is_file():
        if not (home/DRIVER_SETUP).is_file() or not HUMBLE.is_file():
            raise RuntimeError(f'未找到 {setup}，也未找到完整的 JLL Pro 环境 '
                               f'({HUMBLE}、{home/DRIVER_SETUP})，请核对工控机账户和导航环境')
        setup, domain, args = home/DRIVER_SETUP, 0, ['--mode', 'existing', '--domain', '0']
    if not (SOURCE/PY).is_file() or not (SOURCE/SH).is_file():
        raise RuntimeError('部署包缺少 ipc/x1w_joystick_feed 下的两个手柄脚本，请使用完整仓库')
    # Use the same environment as the forced command. No ROS init, launch,
    # publication or subscription takes place while checking dependencies.
    account = pwd.getpwuid(os.geteuid()).pw_name
    result = subprocess.run(['/bin/bash', '--noprofile', '--norc', '-ec',
                             'set +u; if [[ "$3" == 0 ]]; then source "$4" >&2; fi; '
                             'source "$1" >&2; cd /; export ROS_DOMAIN_ID="$3"; '
                             'if [[ "$3" == 0 ]]; then export RMW_IMPLEMENTATION=rmw_zenoh_cpp; fi; '
                             'exec /usr/bin/python3 -B -s "$2" --check "${@:5}"',
                             'x1w-check', str(setup), str(SOURCE/PY), str(domain), str(HUMBLE), *args],
                            cwd='/', env={'HOME': str(home), 'PATH': '/usr/bin:/bin',
                                         'LANG': 'C.UTF-8', 'PYTHONNOUSERSITE': '1',
                                         'USER': account, 'LOGNAME': account},
                            stdin=subprocess.DEVNULL, capture_output=True, text=True,
                            errors='replace', timeout=25)
    if result.returncode or result.stdout.strip() != "x1w-joystick-env-ok":
        why = result.stderr.strip().splitlines()[-1:] or ['环境入口未能加载']
        packages = 'galileo_robot_driver' if domain == 0 else 'rmw_fastrtps_cpp、PyYAML 和 galileo_robot_sdk'
        raise RuntimeError('工控机 ROS 环境检查失败，' + why[0][:320] +
                           '。请核对 ROS 2 Humble、rclpy、geometry_msgs、rmw_zenoh_cpp、' +
                           packages + ' 的安装及配置。原服务未改动')
    return dict(ready=True, home=str(home), domain=domain, topic='/galileo/joystick_data', hz=50)


def _snapshot(old, mode, new, new_mode):
    return dict(old=base64.b64encode(old).decode() if old is not None else None,
                before=_digest(old), mode=mode, after=_digest(new), new_mode=new_mode)


def _save(path, state, status):
    state['status'] = status
    _atomic(path, json.dumps(state).encode(), 0o600)


def _precheck(home, state, targets=FILES):
    if set(state['files']) != set(FILES):
        raise RuntimeError('手柄源备份文件列表不完整')
    if (home/'.ssh').exists() or (home/'.ssh').is_symlink():
        _directory(home/'.ssh')
    for name in targets:
        meta = state['files'][name]
        original = base64.b64decode(meta['old'], validate=True) if meta['old'] is not None else None
        if _digest(original) != meta['before']:
            raise RuntimeError('备份校验失败 ' + name)
        current, mode = _current(home/name)
        if (_digest(current), mode) not in ((meta['before'], meta['mode']),
                                            (meta['after'], meta['new_mode'])):
            raise RuntimeError('工控机文件已被外部修改，拒绝覆盖 ' + name)


def _rollback(home, path, state, targets=FILES):
    if state['status'] != 'reverted':
        _precheck(home, state, targets)
        # Remove the new authorization before restoring either executable.
        for name in reversed(targets):
            meta = state['files'][name]
            target = home/name
            current, mode = _current(target)
            if (_digest(current), mode) == (meta['before'], meta['mode']):
                continue
            if meta['old'] is None:
                target.unlink()
            else:
                _atomic(target, base64.b64decode(meta['old']), meta['mode'])
        if state['created_ssh']:
            try:
                (home/'.ssh').rmdir()  # Only if still empty.
            except OSError:
                pass
        _save(path, state, 'reverted')
    return dict(reverted=True)


def _install(home, req, journal, domain):
    if journal.exists():
        raise RuntimeError('工控机上已存在该安装批次，请勿重复提交')
    ssh = home/'.ssh'
    if ssh.exists() or ssh.is_symlink():
        _directory(ssh)
    before = {key: _current(home/key) for key in FILES}
    payload = {PY: (SOURCE/PY).read_bytes(),
               SH: _wrapper(home, domain),
               AUTH: authorized(before[AUTH][0] or b'', home, req['pub'], req['cat_ip'])}
    compile(payload[PY], PY, 'exec')
    subprocess.run(['/bin/bash', '--noprofile', '--norc', '-n'], input=payload[SH],
                   env={'PATH': '/usr/bin:/bin'}, check=True, timeout=5)
    snapshots = {key: _snapshot(*before[key], payload[key], 0o600 if key == AUTH else 0o755)
                 for key in FILES}
    state = dict(files=snapshots, created_ssh=not ssh.exists())
    _save(journal, state, 'preparing')
    attempted = []
    try:
        ssh.mkdir(exist_ok=True, mode=0o700)
        _directory(ssh)
        for key in FILES:
            target = home/key
            if _current(target) != before[key]:
                raise RuntimeError('安装期间文件已变化，停止写入 ' + key)
            attempted.append(key)
            _atomic(target, payload[key], snapshots[key]['new_mode'])
        _save(journal, state, 'applied')
    except BaseException as failure:
        try:
            _rollback(home, journal, state, attempted)
        except Exception as rollback_error:
            raise RuntimeError(f'工控机安装失败，回退未完成。保留备份 {journal}，'
                               f'请核对 {rollback_error}') from failure
        raise
    return dict(installed=True, tag=req['tag'], command=str(home/SH))


def execute(req, home):
    """The caller supplies the OS account's actual home, never one from stdin."""
    action = req['action']
    if not re.fullmatch(r'/[a-zA-Z0-9_./-]+', str(home)) or home.resolve() != home:
        raise RuntimeError('工控机账户家目录必须是实际路径，不能含空格或符号链接')
    _directory(home)
    if action in ('check', 'install'):
        ready = check(home)
        if action == 'check':
            return ready
    root = home/STORE
    if action == 'history' and not root.exists():
        return []
    if action == 'install':
        root.mkdir(mode=0o700, exist_ok=True)
    if not root.exists():
        raise RuntimeError('此工控机账户下没有部署备份')
    _directory(root, private=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if action == 'history':
            return [[p.stem, json.loads(_current(p)[0])['status']]
                    for p in sorted(root.glob('*.json'), reverse=True) if TAG.fullmatch(p.stem)]
        if not TAG.fullmatch(req['tag']):
            raise ValueError('无效的安装批次')
        path = root/(req['tag']+'.json')
        if action == 'install':
            return _install(home, req, path, ready.get('domain', 22))
        content, _ = _current(path)
        if content is None:
            raise RuntimeError('工控机上没有指定批次的手柄源备份')
        state = json.loads(content)
        if action == 'rollback':
            return _rollback(home, path, state)
        _precheck(home, state)
        if action == 'precheck':
            return dict(ready=True)
        if action == 'commit' and state['status'] in ('applied', 'installed'):
            for name, item in state['files'].items():
                current, mode = _current(home/name)
                if (_digest(current), mode) != (item['after'], item['new_mode']):
                    raise RuntimeError('手柄脚本或授权已变化，请先核对 ' + name)
            _save(path, state, 'installed')
            return dict(installed=True)
        raise ValueError('未知工控机操作或批次状态不符')
    finally:
        os.close(fd)


def _disconnect(*args):
    # Once interrupted, give rollback a chance to finish even if the SSH
    # session delivers TERM immediately after HUP.
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, signal.SIG_IGN)
    raise InterruptedError('工控机安装连接中断')


def main():
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, _disconnect)
    if os.geteuid() == 0:
        raise RuntimeError('请直接使用运行 Galileo 的工控机普通账户登录，无需 sudo')
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    result = execute(json.load(sys.stdin), home)
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('工控机手柄源：' + (str(error) or type(error).__name__), file=sys.stderr)
        raise SystemExit(1)
