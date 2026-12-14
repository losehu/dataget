"""Bind the three configured RGB interfaces to the PiPER UVC driver."""

import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import subprocess
import sys
import time

sys.path.insert(0, '/opt/piper-camera-monitor')
from full_chain import recording_fds

USB = Path('/sys/bus/usb/devices')
DRIVERS = Path('/sys/bus/usb/drivers')
CAN = Path('/sys/class/net/piper_can/statistics/tx_packets')
BOOT = Path('/proc/sys/kernel/random/boot_id')
STOCK = 'uvcvideo'
PATCHED = 'piper_uvc'
ROLES = {'cam0', 'cam1', 'cam2'}
KERNEL_NOTES = Path('/sys/kernel/notes')
PARAMETERS = ('clock', 'hwtimestamps', 'nodrop', 'quirks', 'timeout', 'trace')
LOCK = Path('/run/lock/piper-cat-rgb-uvc.lock')


def binding(interface):
    link = USB / interface / 'driver'
    return link.resolve().name if link.is_symlink() else None


def set_binding(driver, action, interface):
    (DRIVERS / driver / action).write_text(interface + '\n')


def read_state(path, *, across_boots=False):
    state = json.loads(path.read_text())
    if across_boots:
        notes = hashlib.sha256(KERNEL_NOTES.read_bytes()).hexdigest()
        if state['kernel_release'] != subprocess.check_output(['uname', '-r'], text=True).strip() or \
           state['kernel_notes_sha256'] != notes:
            raise RuntimeError('Installed PiPER UVC module is for another kernel build')
    elif state['boot_id'] != BOOT.read_text().strip():
        raise RuntimeError('Camera identity record belongs to another boot')
    validate_layout(state['cameras'])
    return sorted(state['cameras'], key=lambda row: int(row['minor']))


def validate_layout(cameras):
    if (len(cameras) != 3 or {r['role'] for r in cameras} != ROLES
            or any(len({r[key] for r in cameras}) != 3 for key in ('port', 'serial'))
            or any(not r['serial'] or not re.fullmatch(r'\d+-\d+(?:\.\d+)*', r['port']) for r in cameras)):
        raise ValueError('Expected three distinct registered D435i cameras and USB ports')


def register(config, path):
    """Record an explicitly assigned, verified layout without touching any driver."""
    require_no_camera_session()
    cfg = json.loads(config.read_text())
    cameras = [dict(role=row['name'], serial=row['serial'], factory_serial=row['factory_serial'],
                    port=row['usb_path']) for row in cfg['cameras']]
    validate_layout(cameras)
    if len({r['factory_serial'] for r in cameras if r['factory_serial']}) != 3:
        raise ValueError('Missing or duplicate factory serial')
    for row in cameras:
        control, stream = verify_camera(row)
        if binding(control) not in (STOCK, PATCHED) or binding(control) != binding(stream):
            raise RuntimeError('RGB driver not ready at ' + control)
        require_rgb_unused(control)
        nodes = [node for node in (USB/control/'video4linux').glob('video*')
                 if (node/'index').read_text().strip() == '0']
        if len(nodes) != 1:
            raise RuntimeError('Expected one RGB video capture node at ' + control)
        row['minor'] = int((nodes[0]/'dev').read_text().strip().split(':')[1])
    if len({r['minor'] for r in cameras}) != 3:
        raise ValueError('RGB video device numbers overlap')
    state = dict(cameras=cameras, boot_id=BOOT.read_text().strip(),
                 kernel_release=os.uname().release,
                 kernel_notes_sha256=hashlib.sha256(KERNEL_NOTES.read_bytes()).hexdigest())
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as output:
        temp = Path(output.name)
        try:
            json.dump(state, output, indent=2)
            output.flush()
            os.fsync(output.fileno())
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def verify_camera(record, *, require_usb3=True):
    dev = USB / record['port']
    values = [(dev / name).read_text().strip() for name in ('idVendor', 'idProduct', 'serial')]
    if values != ['8086', '0b3a', record['serial']]:
        raise RuntimeError(f"Identity or USB 3 link changed on {record['role']} at {dev.name}")
    if require_usb3:
        speed = float((dev / 'speed').read_text())
        if not math.isfinite(speed) or speed < 5000:
            raise RuntimeError(f"{record['role']} does not have its original USB 3 link")
    return dev.name + ':1.3', dev.name + ':1.4'


def require_no_camera_session():
    connected = subprocess.check_output(
        ['ss', '-Htn', 'state', 'established', '( sport = :45441 )'], text=True).strip()
    if connected or recording_fds():
        raise RuntimeError('Camera swap requires standby, with preview disconnected and no recording')


def require_idle():
    if CAN.read_text().strip() != '0':
        raise RuntimeError('The initial camera driver installation requires CAN standby')
    require_no_camera_session()


def require_rgb_unused(control):
    devices = set()
    for node in (USB / control / 'video4linux').glob('video*'):
        major, minor = (node / 'dev').read_text().strip().split(':')
        devices.add((int(major), int(minor)))
    if not devices:
        return
    for task in Path('/proc').glob('[0-9]*/fd'):
        try:
            for fd in task.iterdir():
                try:
                    info = fd.stat()
                except FileNotFoundError:
                    continue
                if stat.S_ISCHR(info.st_mode) and (os.major(info.st_rdev), os.minor(info.st_rdev)) in devices:
                    raise RuntimeError(f'RGB video node is in use at {control}')
        except (FileNotFoundError, PermissionError):
            continue


def wait_for_rgb(cameras):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            pairs = [verify_camera(record) for record in cameras]
            live = [(binding(control), binding(stream)) for control, stream in pairs]
            if all(control == stream and control in (STOCK, PATCHED) for control, stream in live):
                return all(control == PATCHED for control, _ in live)
        except (FileNotFoundError, RuntimeError):
            pass
        time.sleep(.2)
    raise RuntimeError('The three configured USB 3 cameras did not enumerate together')


def switch(cameras, module):
    require_idle()
    pairs = [verify_camera(record) for record in cameras]
    if any(binding(interface) != STOCK for pair in pairs for interface in pair):
        raise RuntimeError('A camera was not on the original UVC driver before the trial')
    if (DRIVERS / PATCHED).exists():
        raise RuntimeError('A PiPER UVC driver is already registered')
    load_driver(module)
    for control, stream in pairs:
        require_idle()
        set_binding(STOCK, 'unbind', control)
        set_binding(PATCHED, 'bind', control)
        if binding(control) != PATCHED or binding(stream) != PATCHED:
            raise RuntimeError(f'PiPER UVC did not claim RGB interfaces at {control}')
    status(cameras)


def load_driver(module):
    params = Path('/sys/module') / STOCK / 'parameters'
    settings = [f'{name}={(params / name).read_text().strip()}' for name in PARAMETERS
                if (params / name).is_file()]
    subprocess.run(['insmod', str(module), *settings], check=True)


def rebind(cameras):
    if not (DRIVERS / PATCHED).is_dir():
        raise RuntimeError('The PiPER UVC driver is not registered')
    pairs = [verify_camera(record) for record in cameras]
    pending = []
    for control, stream in pairs:
        drivers = binding(control), binding(stream)
        if drivers == (STOCK, STOCK):
            pending.append((control, stream))
        elif drivers != (PATCHED, PATCHED):
            raise RuntimeError(f'Unexpected RGB bindings at {control}: {drivers}')
    changed = []
    try:
        for control, stream in pending:
            require_rgb_unused(control)
            set_binding(STOCK, 'unbind', control)
            changed.append((control, stream))
            set_binding(PATCHED, 'bind', control)
            if binding(control) != PATCHED or binding(stream) != PATCHED:
                raise RuntimeError(f'PiPER UVC did not claim RGB interfaces at {control}')
    except BaseException as error:
        failures = []
        for control, stream in reversed(changed):
            try:
                if binding(control) == PATCHED:
                    set_binding(PATCHED, 'unbind', control)
                if binding(control) is None:
                    set_binding(STOCK, 'bind', control)
                if binding(control) != STOCK or binding(stream) != STOCK:
                    raise RuntimeError(f'Could not restore original UVC at {control}')
            except (OSError, RuntimeError) as rollback_error:
                failures.append(str(rollback_error))
        if failures:
            raise RuntimeError('Camera binding rollback failed: ' + ', '.join(failures)) from error
        raise
    status(cameras)


def connected_cameras(cameras):
    by_serial = {record['serial']: record for record in cameras}
    found = {}
    for device in USB.glob('*-*'):
        if ':' in device.name:
            continue
        try:
            serial = (device / 'serial').read_text().strip()
        except FileNotFoundError:
            continue
        if serial in by_serial:
            found.setdefault(serial, []).append(device.name)
    return [dict(by_serial[serial], port=ports[0]) for serial, ports in found.items() if len(ports) == 1]


def watch(cameras, module):
    errors = {}
    with LOCK.open('a') as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                time.sleep(.5)
                continue
            try:
                if not (DRIVERS / PATCHED).exists():
                    load_driver(module)
                connected = connected_cameras(cameras)
                for port in errors.keys() - {record['port'] for record in connected}:
                    del errors[port]
                for record in connected:
                    port = record['port']
                    try:
                        control, stream = verify_camera(record)
                        if binding(control) == binding(stream) == STOCK:
                            rebind([record])
                        errors.pop(port, None)
                    except (OSError, RuntimeError) as error:
                        message = str(error)
                        if errors.get(port) != message:
                            print(f'{port}: {message}', file=sys.stderr, flush=True)
                            errors[port] = message
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
            time.sleep(.5)


def restore(cameras):
    errors = []
    for record in cameras:
        try:
            control, stream = verify_camera(record, require_usb3=False)
            current = binding(control)
            if current == PATCHED:
                set_binding(PATCHED, 'unbind', control)
                current = None
            if current is None:
                set_binding(STOCK, 'bind', control)
            if binding(control) != STOCK or binding(stream) != STOCK:
                raise RuntimeError(f'Could not restore original UVC at {control}')
        except (RuntimeError, OSError) as error:
            errors.append(str(error))
    if not errors and (DRIVERS / PATCHED).exists():
        subprocess.run(['rmmod', PATCHED], check=True)
    if errors:
        raise RuntimeError('; '.join(errors))
    status(cameras)


def status(cameras):
    result = {}
    for record in cameras:
        control, stream = verify_camera(record)
        result[record['role']] = {'control': binding(control), 'stream': binding(stream)}
        dev = USB / record['port']
        leaf = '-'.join(str(int((dev / field).read_text())) for field in ('busnum', 'devnum')) + '-4'
        driver = result[record['role']]['stream']
        stats = Path('/sys/kernel/debug/usb') / (driver or '') / leaf / 'stats'
        if stats.exists():
            result[record['role']]['stats'] = stats.read_text().strip()
    print(json.dumps({'mono': time.monotonic(), 'cameras': result}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('switch', 'restore', 'status', 'start', 'rebind', 'watch', 'register'))
    parser.add_argument('state', type=Path)
    parser.add_argument('--module', type=Path)
    parser.add_argument('--config', type=Path, default=Path('/home/cat/piper_wired_node/config.json'))
    parser.add_argument('--across-boots', action='store_true')
    args = parser.parse_args()
    if args.action == 'register':
        with LOCK.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            register(args.config, args.state)
        return
    cameras = read_state(args.state, across_boots=args.across_boots)
    if args.action in ('switch', 'start'):
        if args.module is None:
            parser.error('binding requires --module')
        if args.action == 'start' and wait_for_rgb(cameras):
            status(cameras)
        elif args.action == 'start' and (DRIVERS / PATCHED).is_dir():
            require_no_camera_session()
            rebind(cameras)
        else:
            try:
                switch(cameras, args.module)
            except BaseException:
                restore(cameras)
                raise
    elif args.action == 'restore':
        restore(cameras)
    elif args.action == 'rebind':
        require_no_camera_session()
        rebind(cameras)
    elif args.action == 'watch':
        if args.module is None:
            parser.error('watch requires --module')
        watch(cameras, args.module)
    else:
        status(cameras)


if __name__ == '__main__':
    main()
