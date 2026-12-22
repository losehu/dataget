"""Request authenticated board clock alignment before opening camera preview."""
import fcntl
import os
from pathlib import Path
import subprocess
import time


def run(*args, timeout=5, check=True):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=timeout, check=check)


def before_preview(network):
    if run('systemctl', 'show', 'piper-time-reference.service',
           '-p', 'LoadState', '--value').stdout.strip() != 'loaded':
        return
    home = Path.home()
    key = home / '.config/piper-live-archive'
    launcher = home / 'piper_teleop_cat/.app.lock'
    try:
        owns_launcher = os.path.samestat(os.fstat(9), launcher.stat())
    except OSError:
        owns_launcher = False
    if not owns_launcher:
        return  # This hook belongs to the normal desktop launcher.
    archive = f'piper-cat-archive@{home.name}.service'
    cmd = ['ssh', '-T', '-i', str(key/'id_ed25519'), '-o', 'IdentitiesOnly=yes',
           '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
           '-o', 'UserKnownHostsFile='+str(key/'known_hosts'), '-o', 'ConnectTimeout=3',
           '-o', 'BindAddress='+network['local_ip'], 'cat@'+network['peer_ip'], 'piper-time-sync']
    archive_active = run('systemctl', 'is-active', '--quiet', archive, check=False).returncode == 0
    try:
        if archive_active:
            run('sudo', '-n', '/usr/bin/systemctl', 'stop', archive, timeout=45)
        # Downgrade to a shared lock. The time reference can acquire its shared
        # lock, while other collector entry points still cannot open.
        fcntl.flock(9, fcntl.LOCK_SH)
        deadline = time.monotonic() + 13
        while True:
            result = run(*cmd, timeout=12, check=False)
            status = result.stdout.strip()
            if not result.returncode and status in ('0', '10'):
                print('采集前对时已确认', flush=True)
                return
            if status not in ('11', '12', '15', '16') or time.monotonic() >= deadline:
                raise RuntimeError('LubanCat 校时未确认：' + (status or result.stderr.strip())[:150])
            time.sleep(1)
    finally:
        try:
            fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            time.sleep(.2)  # Allow the authenticated reference to release its lease.
            fcntl.flock(9, fcntl.LOCK_EX)
        finally:
            if archive_active:
                run('sudo', '-n', '/usr/bin/systemctl', 'start', archive, timeout=15)
