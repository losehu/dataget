#!/usr/bin/python3
"""Configure only the serial-identified USB adapter; never touch onboard can0."""
import glob
import os
import subprocess
import time

SERIAL = '002E00474648570C20303731'
TARGET = 'piper_can'


def run(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True)


if not os.path.isdir('/sys/module/gs_usb'):
    run('/sbin/modprobe', 'gs_usb')
deadline = time.monotonic()+15
while True:
    found = None
    for path in glob.glob('/sys/class/net/*'):
        props = run('udevadm', 'info', '-q', 'property', '-p', path).stdout
        if 'ID_SERIAL_SHORT='+SERIAL in props.splitlines():
            found = os.path.basename(path)
            break
    if found:
        break
    if time.monotonic() >= deadline:
        raise RuntimeError('Configured follower USB-CAN adapter is not connected')
    time.sleep(.2)
if found != TARGET:
    if os.path.exists('/sys/class/net/'+TARGET):
        raise RuntimeError('The desired CAN name is already occupied')
    run('ip', 'link', 'set', found, 'down')
    run('ip', 'link', 'set', found, 'name', TARGET)
run('ip', 'link', 'set', TARGET, 'down')
run('ip', 'link', 'set', TARGET, 'type', 'can', 'bitrate', '1000000', 'restart-ms', '0')
run('ip', 'link', 'set', TARGET, 'txqueuelen', '20')
run('ip', 'link', 'set', TARGET, 'up')
