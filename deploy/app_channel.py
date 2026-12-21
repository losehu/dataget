#!/usr/bin/python3 -I
"""Privileged, argument-free refresh of just the dedicated AP before PiPER starts."""
import os
from pathlib import Path
import subprocess
import sys
import time
import fcntl

SERVICE = 'piper-host-ap.service'
REQUEST = Path('/run/piper-app-scan')
IFACE = 'wlx6c1ff7f7ee0c'
SYSTEMCTL = '/usr/bin/systemctl'


def call(*args, timeout=5):
    result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            text=True,timeout=timeout,check=True)
    return result.stdout


def controller_running():
    for path in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            args = path.read_bytes().split(b'\0')
        except (FileNotFoundError,ProcessLookupError):
            continue
        if any(arg.rsplit(b'/',1)[-1] == b'teleop.py' for arg in args):
            return True
    return False


def restart():
    call(SYSTEMCTL,'restart',SERVICE,timeout=55)
    print(call('/usr/sbin/iw','dev',IFACE,'info').split('channel ')[-1].splitlines()[0],flush=True)


def connected():
    for _ in range(14):
        try:
            call('/usr/bin/ping','-n','-I',IFACE,'-c','1','-W','1','192.168.57.2',timeout=2)
            return True
        except (subprocess.CalledProcessError,subprocess.TimeoutExpired):
            time.sleep(.25)
    return False


def refresh():
    if controller_running():
        print('PiPER active, no AP change')
        return 2
    call(SYSTEMCTL,'is-active','--quiet',SERVICE)
    if 'type AP' not in call('/usr/sbin/iw','dev',IFACE,'info'):
        return 2
    REQUEST.touch(mode=0o600)
    try:
        restart()
    except subprocess.SubprocessError:
        print('WiFi scan start failed',flush=True)
    else:
        if connected():
            return 0
    finally:
        REQUEST.unlink(missing_ok=True)
    if controller_running():
        return 2
    print('Retrying original AP profile',flush=True)
    restart()
    return 0 if connected() else 1


if __name__ == '__main__':
    if len(sys.argv)!=1 or os.geteuid()!=0:
        sys.exit(2)
    os.environ.clear()
    os.environ.update(PATH='/usr/sbin:/usr/bin',LC_ALL='C')
    os.chdir('/')
    with open('/run/piper-app-channel.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        sys.exit(refresh())
