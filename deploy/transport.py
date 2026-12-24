"""One pinned, interactive OpenSSH session. Only the explicitly selected board is contacted."""
import base64
import contextlib
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import tarfile
import tempfile
import threading
import time

from .layout import ROOT, USER

REMOTE = '192.168.56.1'


def host_ip(value):
    addr = ipaddress.IPv4Address(value)
    if not addr.is_private or addr.is_multicast or addr.is_loopback or addr.is_unspecified:
        raise ValueError('请输入直连或本地管理网络中 Cat 的 IPv4 地址')
    return str(addr)


def invoke(cmd, *, stdin=None, timeout=30, env=None, cwd=None):
    result = subprocess.run(cmd, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=timeout,env=env,cwd=cwd)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors='replace').strip()[-800:] or
                           '执行失败 '+str(cmd[0]))
    return result.stdout.decode().strip()


def deploy_files(root=ROOT):
    # An archive made from a working installation must never contain its credentials.
    for folder in ('cat','arm','deploy'):
        for p in sorted((root/folder).rglob('*')):
            rel = p.relative_to(root)
            if not p.is_file() or p.is_symlink() or any(part in rel.parts for part in
                    ('logs','robot_model','.git','__pycache__','build','realsense_sdk','upstream','.venv-py310')):
                continue
            if p.name in ('cameras.json','link.key','home_planner.py','home_plan.json'):
                continue
            if p.name.startswith('test_') or 'tests' in rel.parts:
                continue
            if p.suffix in ('.py','.sh','.service','.rules','.conf','.nmconnection','.patch',
                            '.sha256','.desktop','.c','.h','.txt','.md','.onnx') or (
                    p.name in ('config.json','base_velocity.json','live_archive.json','network.json',
                               'mit_assist.json','mit_assist_filtered.json','realsense_sdk_wheel.json',
                               '.usb_config','Makefile','piper-arm-rt','piper-cat-storage-launch',
                               'piper-cat-storage-transport','piper-cat-camera-irq',
                               'piper-cat-net-irq','piper-cat-node-rt','open-lubancat-data')):
                yield rel
    for name in ('x1w_joystick_feed.sh','x1w_joystick_feed.py','README.txt'):
        source = Path('ipc/x1w_joystick_feed')/name
        if (root/source).is_file():
            yield source
    yield Path('install.sh')


@contextlib.contextmanager
def askpass(folder, password):
    """Feed one login prompt over a private Unix socket. No password file or environment value."""
    if not password:
        yield {}
        return
    helper = folder/'askpass'
    helper.write_text("""#!/usr/bin/python3
import os, socket, sys
sock = socket.socket(socket.AF_UNIX)
sock.connect(os.environ['PIPER_ASK_SOCKET'])
sys.stdout.buffer.write(sock.makefile('rb').read())
""")
    helper.chmod(0o700)
    endpoint = str(folder/'auth')
    Path(endpoint).unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(endpoint)
        listener.listen(1)
        listener.settimeout(.2)
        closed = threading.Event()

        def serve():
            while not closed.is_set():
                try:
                    conn, _ = listener.accept()
                except socket.timeout:
                    continue
                with conn:
                    conn.sendall(password.encode()+b'\n')
                break
        thread = threading.Thread(target=serve,daemon=True)
        thread.start()
        try:
            yield dict(SSH_ASKPASS=str(helper),SSH_ASKPASS_REQUIRE='force',
                       DISPLAY=os.getenv('DISPLAY') or ':0',PIPER_ASK_SOCKET=endpoint)
        finally:
            closed.set()
            thread.join(1)
            Path(endpoint).unlink(missing_ok=True)


def runner(cmd, req, log, *, stream=None, started=None):
    """Stream progress separately from machine-readable results, including JPEGs."""
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=ROOT, text=True, errors='replace',bufsize=1)
    errors = []
    def stderr():
        for line in proc.stderr:
            errors.append(line.strip())
            del errors[:-10]
            if line.strip():
                log(line.strip()[:440])
    thread = threading.Thread(target=stderr,daemon=True)
    thread.start()
    try:
        proc.stdin.write(json.dumps(req)+'\n')
        proc.stdin.close()
        if started:
            started(proc)
        if stream:
            for line in proc.stdout:
                stream(json.loads(line))
            body = '{}'
        else:
            body = proc.stdout.read()
        code = proc.wait()
        thread.join(2)
        if code:
            raise RuntimeError('\n'.join(errors[-4:]) or '部署步骤失败，请检查 sudo 权限和连接')
        return json.loads(body)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        thread.join(2)
        for pipe in (proc.stdin,proc.stdout,proc.stderr):
            pipe.close()


class Board:
    def __init__(self, host, user, password, confirm, *, via=None, source_ip=None, expected=None):
        self.host = host_ip(host)
        if not USER.fullmatch(user) or user=='root':
            raise ValueError('请提供 Cat 普通账户')
        self.user = user
        self.dest = user+'@'+self.host
        self.stage = None
        self.master = False
        self.host_key = self.read_key(self.host,via=via)
        if expected and self.host_key!=expected:
            raise RuntimeError('工控机主机指纹与部署时不同，拒绝更改该主机')
        digest = hashlib.sha256(base64.b64decode(self.host_key.split()[1])).digest()
        fingerprint = 'SHA256:'+base64.b64encode(digest).decode().rstrip('=')
        if not confirm(self.dest,fingerprint):
            raise RuntimeError('已取消连接，未发送登录凭据')
        self.tmp = tempfile.TemporaryDirectory(prefix='piper-ssh-')
        self.folder = Path(self.tmp.name)
        self.socket = str(self.folder/'master')
        try:
            self._login(password,via,source_ip)
        except BaseException:
            self.close()
            raise

    def _login(self,password,via,source_ip):
        pinned = self.folder/'known_hosts'
        pinned.write_text(self.host+' '+self.host_key+'\n')
        self.ssh = ['ssh','-F','/dev/null','-T','-S',self.socket,
                    '-o','UserKnownHostsFile='+str(pinned),'-o','GlobalKnownHostsFile=/dev/null',
                    '-o','StrictHostKeyChecking=yes','-o','HostKeyAlgorithms=ssh-ed25519',
                    '-o','ConnectTimeout=8','-o','ServerAliveInterval=5','-o','ServerAliveCountMax=4']
        if via is not None:
            # The admin relay terminates at exactly this private address. The IPC
            # password, user key and session remain end-to-end between ARM and IPC.
            source = host_ip(source_ip)
            bridge = via.command('exec /usr/bin/nc -4 -s '+source+' -w 60 '+self.host+' 22')
            self.ssh.extend(['-o','ProxyCommand='+shlex.join(bridge).replace('%','%%')])
        with askpass(self.folder,password) as extra, tempfile.TemporaryFile() as err:
            login = subprocess.run(self.ssh+['-fMN','-o','ControlPersist=45m','-o','NumberOfPasswordPrompts=1',
                                  '-o','BatchMode='+('no' if password else 'yes'),self.dest],
                                  stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=err,
                                  env=dict(os.environ,**extra),timeout=35)
            if login.returncode:
                err.seek(0)
                raise RuntimeError('SSH 登录失败 '+err.read(640).decode(errors='replace'))
        self.master=True
        invoke(self.ssh+['-O','check',self.dest],timeout=8)

    @staticmethod
    def read_key(host, *, via=None):
        args=['ssh-keyscan','-4','-T','5','-t','ed25519',host_ip(host)]
        # NetworkManager may be reapplying the direct link immediately after
        # interface setup. Retry a failed scan only, never a mismatched key.
        for attempt in range(3):
            try:
                values=invoke(args,timeout=9) if via is None else via.remote(shlex.join(args),timeout=12)
                break
            except RuntimeError:
                if host != REMOTE or via is not None or attempt == 2:
                    raise
                time.sleep(.6 * (attempt + 1))
        keys = {' '.join(row.split()[1:3]) for row in values.splitlines()
                if len(row.split())==3 and row.split()[1]=='ssh-ed25519'}
        if len(keys)!=1:
            raise RuntimeError('无法唯一确认目标 SSH 主机密钥')
        return keys.pop()

    def command(self, script):
        return self.ssh+['-o','BatchMode=yes',self.dest,script]

    def remote(self, script, **kwargs):
        return invoke(self.command(script), **kwargs)

    def upload(self, *, ipc=False):
        path = self.remote('umask 077; mktemp -d /var/tmp/piper-install.XXXXXXXXXX')
        if not re.fullmatch(r'/var/tmp/piper-install\.[a-zA-Z0-9]{10}',path):
            raise RuntimeError('未取得有效的暂存目录')
        self.stage = path
        if ipc:
            paths=[Path('deploy/joystick_ipc.py'),Path('ipc/x1w_joystick_feed/x1w_joystick_feed.py'),
                   Path('ipc/x1w_joystick_feed/x1w_joystick_feed.sh')]
        else:
            paths=[p for p in deploy_files() if p.parts[0] in ('cat','deploy')]
        self.transfer(ROOT,paths)

    def transfer(self, root, paths, subdir=''):
        assert self.stage and subdir in ('','offline/cat','vendor')
        dest = shlex.quote(self.stage+'/'+subdir)
        with tempfile.TemporaryFile() as tmp:
            with tarfile.open(fileobj=tmp, mode='w',dereference=True) as t:
                for rel in paths:
                    if rel.is_absolute() or '..' in rel.parts or (root/rel).is_symlink():
                        raise RuntimeError('部署包中存在无效路径')
                    t.add(root/rel, arcname=str(rel),recursive=False)
            tmp.seek(0)
            subprocess.run(self.command('umask 077; mkdir -p '+dest+' && tar -xmf - -C '+dest+
                                        ' --no-same-owner'),stdin=tmp,check=True,timeout=1500)

    def py(self, *argv, **kwargs):
        return self.remote('cd '+self.stage+' && /usr/bin/python3 -B '+shlex.join(argv),**kwargs)

    def runner(self):
        return self.command('cd '+self.stage+' && /usr/bin/python3 -B -m deploy.runner')

    def close(self):
        if self.master:
            if self.stage:
                with contextlib.suppress(Exception):
                    self.remote('rm -rf -- '+self.stage,timeout=6)
            subprocess.run(self.ssh+['-O','exit',self.dest],capture_output=True,timeout=8)
            self.master=False
        self.tmp.cleanup()
