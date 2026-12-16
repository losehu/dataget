"""Discover and preview D435i and DCXIN cameras on Cat before starting acquisition.

Only D435i discovery requires the RealSense SDK. Both models use v4l2_capture.
build_cameras() can also run on the ARM using only the standard library.
"""
import argparse
import base64
import copy
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import time


ROLES = {'cam0': ('wrist', '腕部相机', 1, 0),
         'cam1': ('top_left', 'top left', 0, 0),
         'cam2': ('top_right', 'top right', 2, 90)}
MODES = {'640x480_30': (640, 480, 30), '1280x720_30': (1280, 720, 30)}
DCXIN_MODES = ((1280, 720, 30), (1920, 1080, 30), (1920, 1200, 30))
DCXIN = dict(identity_method='uvc_port', usb_vid='1bcf', usb_pid='2d50', pixel_format='MJPG')
USB_ROOT = Path('/sys/bus/usb/devices')
NODE = Path(os.environ.get('PIPER_CAT_NODE', '/home/cat/piper_wired_node'))


def _validate_profiles(profiles):
    if not isinstance(profiles, dict):
        raise ValueError('缺少 RGB 内参')
    for key, (width, height, fps) in MODES.items():
        p = profiles.get(key, {})
        if not isinstance(p, dict) or (p.get('width'), p.get('height'), p.get('fps'), p.get('format')) != (
                width, height, fps, 'format.yuyv'):
            raise ValueError('缺少 D435i RGB YUYV 模式 ' + key)
        values = [p.get(k) for k in ('fx', 'fy', 'ppx', 'ppy')]
        fov, coeffs = p.get('fov', []), p.get('coeffs', [])
        if (not p.get('model') or not isinstance(fov, list) or not isinstance(coeffs, list)
                or len(fov) != 2 or len(coeffs) != 5
                or not all(type(x) in (int, float) and math.isfinite(x) for x in [*values, *fov, *coeffs])
                or min(values[:2]) <= 0 or not all(0 < x < 180 for x in fov)):
            raise ValueError('无效的 RGB 内参 ' + key)


def build_cameras(devices, assignments):
    """Create one shared, deterministic ARM/Cat cameras list from explicit views."""
    port_bound = any(d.get('identity_method') == 'uvc_port' for d in devices)
    if port_bound and not all(d.get('identity_method') == 'uvc_port' for d in devices):
        raise ValueError('请单独连接 DCXIN 或 D435i 相机，不支持混合采集')
    if (not isinstance(assignments, dict) or not set(assignments) <= set(ROLES)
            or not all(isinstance(v, dict) for v in assignments.values())):
        raise ValueError('视角配置无效')
    if port_bound:
        if len(devices) not in (2, 3) or len(assignments) != len(devices):
            raise ValueError('请连接两台或三台 DCXIN 并为每台指定不同视角')
    elif len(assignments) != len(ROLES):
        raise ValueError('必须为腕部、左上、右上各选一台相机')
    by_id = {}
    for d in devices:
        serial = d.get('factory_serial')
        if not isinstance(serial, str) or not serial or serial in by_id:
            raise ValueError('相机标识缺失或重复，请重新扫描')
        by_id[serial] = d
    result = []
    for name, (role, label, order, default_rotation) in ROLES.items():
        if name not in assignments:
            continue
        selection = assignments[name]
        factory = selection.get('factory_serial')
        if factory not in by_id:
            raise ValueError(name + ' 未选择已连接的相机，请重新扫描')
        d = by_id[factory]
        rotation = selection.get('rotation', default_rotation)
        if type(rotation) is not int or rotation not in (0, 90, 180, 270):
            raise ValueError('预览旋转只能是 0、90、180、270 度')
        speed = d.get('usb_speed_mbps')
        if type(speed) not in (int, float) or not math.isfinite(speed) or speed < 5000:
            raise ValueError(name + ' 必须连接 USB 3（至少 5000 Mbps）')
        if d.get('error'):
            raise ValueError(name + '：' + d['error'])
        if (not isinstance(d.get('serial'), str) or not d['serial'] or not isinstance(d.get('usb_path'), str)
                or not re.fullmatch(r'\d+-\d+(?:\.\d+)*', d['usb_path'])):
            raise ValueError(name + ' 缺少 USB 序列号或物理端口')
        if any(d[k] == old[k] for old in result for k in ('serial', 'factory_serial', 'usb_path')):
            raise ValueError('每个视角必须绑定不同的相机，不能重复')
        row = dict(name=name, role=role, label=label, display_order=order,
                   preview_rotation_cw=rotation, stored_rotation_cw=0,
                   factory_serial=factory, serial=d['serial'], usb_path=d['usb_path'])
        if port_bound:
            if (any(d.get(k) != v for k, v in DCXIN.items()) or
                    factory != 'dcxin-' + d['usb_path'] or d['serial'] != factory):
                raise ValueError('DCXIN USB 端口或 MJPG 设备身份不匹配，请重新扫描')
            row.update(DCXIN)
        else:
            _validate_profiles(d.get('rgb_profiles', {}))
            row.update(identity_method='realsense_factory_serial',
                       rgb_profiles=copy.deepcopy(d['rgb_profiles']))
        result.append(row)
    return result


def _profiles(rs, device):
    result = {}
    for sensor in device.query_sensors():
        for p in sensor.get_stream_profiles():
            if p.stream_type() != rs.stream.color or p.format() != rs.format.yuyv:
                continue
            video = p.as_video_stream_profile()
            key = '%dx%d_%d' % (video.width(), video.height(), p.fps())
            if key not in MODES:
                continue
            intr = video.get_intrinsics()
            result[key] = dict(width=intr.width, height=intr.height, fps=p.fps(),
                               format='format.yuyv', fx=intr.fx, fy=intr.fy, ppx=intr.ppx,
                               ppy=intr.ppy, fov=list(rs.rs2_fov(intr)), model=str(intr.model),
                               coeffs=list(intr.coeffs))
    return result


def _scan(rs, video, usb_root):
    devices = []
    context = rs.context()
    for device in context.query_devices():
        if device.get_info(rs.camera_info.product_id).lower() != '0b3a':
            continue
        factory = device.get_info(rs.camera_info.serial_number)
        port = video.physical_usb_port(device.get_info(rs.camera_info.physical_port))
        parent = usb_root / port
        row = dict(factory_serial=factory, usb_path=port,
                   serial=(parent/'serial').read_text().strip(),
                   usb_speed_mbps=float((parent/'speed').read_text()), rgb_profiles={})
        if any(row[k] == old[k] for old in devices for k in ('serial', 'factory_serial', 'usb_path')):
            raise RuntimeError('多个 RGB 设备身份重叠，请检查 USB 连接后重新扫描')
        try:
            # Registration starts before piper_uvc has claimed the devices.
            path = video.camera_device(row, {factory: port}, check_driver=False)
            usb = video.usb_status(path)
            if (usb['usb_path'] != port or usb['usb_serial'] != row['serial']
                    or usb['usb_speed_mbps'] != row['usb_speed_mbps']):
                raise RuntimeError('扫描期间相机连接发生变化，请重新扫描')
            row['video_device'] = path
            row['minor'] = os.minor(os.stat(path).st_rdev)
            profiles = _profiles(rs, device)
            _validate_profiles(profiles)
            row['rgb_profiles'] = profiles
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            row['error'] = str(exc) or type(exc).__name__
        devices.append(row)
    return sorted(devices, key=lambda d: d['factory_serial'])


def _usb_ports(root, vendor, product):
    ports = []
    for parent in root.glob('*-*'):
        if not re.fullmatch(r'\d+-\d+(?:\.\d+)*', parent.name):
            continue
        try:
            if ((parent / 'idVendor').read_text().strip().lower() == vendor and
                    (parent / 'idProduct').read_text().strip().lower() == product):
                ports.append(parent.name)
        except FileNotFoundError:
            continue  # interface directory or hot unplug
    return sorted(ports)


def dcxin_ports(usb_root=None):
    """DCXIN units share their USB serial. Only the physical port is unique."""
    return _usb_ports(USB_ROOT if usb_root is None else usb_root, DCXIN['usb_vid'], DCXIN['usb_pid'])


def _scan_dcxin(video, ports, usb_root):
    devices = []
    for port in ports:
        identity = 'dcxin-' + port
        row = dict(DCXIN, factory_serial=identity, serial=identity, usb_path=port, usb_speed_mbps=0)
        try:
            speed = float((usb_root / port / 'speed').read_text().strip())
            if not math.isfinite(speed) or speed < 5000:
                raise ValueError('请将 DCXIN 接入 USB 3 端口')
            # Use the same stock UVC and MJPG capability checks as the recorder.
            path = video.camera_device(row, identities={})
            usb = video.usb_status(path)
            if usb['usb_path'] != port or usb['usb_speed_mbps'] != speed:
                raise RuntimeError('扫描期间 DCXIN 端口发生变化，请重新扫描')
            row.update(usb_speed_mbps=speed, video_device=path, minor=os.minor(os.stat(path).st_rdev))
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            row['error'] = str(exc) or type(exc).__name__
        devices.append(row)
    return devices


def scan():
    if not os.access(NODE/'v4l2_capture', os.X_OK):
        raise RuntimeError('请先在 LubanCat 编译 v4l2_capture，目录 ' + str(NODE))
    sys.path[:0] = [str(NODE/'tools/realsense_sdk'), str(NODE)]
    import wired_video_node as video
    ports = dcxin_ports()
    if ports:
        if _usb_ports(USB_ROOT, '8086', '0b3a'):
            raise RuntimeError('请单独连接 DCXIN 或 D435i 相机，不支持混合采集')
        return _scan_dcxin(video, ports, USB_ROOT)
    try:
        import pyrealsense2 as rs
    except ImportError as exc:
        raise RuntimeError('请先在 LubanCat 部署匹配的 pyrealsense2 SDK：' + str(exc)) from exc
    devices = _scan(rs, video, USB_ROOT)
    if not devices:
        for path in USB_ROOT.glob('*/idProduct'):
            if (path.read_text().strip() == '0b3a'
                    and (path.parent / 'idVendor').read_text().strip() == '8086'):
                raise RuntimeError('USB 已识别 D435i，SDK 未找到相机，请检查 video 组和 USB 设备权限')
    return devices


def _require_idle():
    # On a new machine systemd can report code 4 for an absent unit. A
    # missing system bus or unknown state must not be treated as standby.
    status = subprocess.run(['systemctl', 'show', 'piper-cat-video.service',
                             '-p', 'LoadState', '-p', 'ActiveState'],
                            capture_output=True, text=True, timeout=5)
    state = dict(line.split('=', 1) for line in status.stdout.splitlines() if '=' in line)
    missing = state.get('LoadState') == 'not-found' and status.returncode in (0, 4)
    if ((status.returncode and not missing)
            or state.get('ActiveState') not in ('inactive', 'failed')):
        raise RuntimeError('采集服务正在运行或无法确认状态，请先结束采集再预览')


def _require_unused(devices):
    # Catch other viewers, including an earlier copy of the wizard. The
    # kernel also refuses a second streaming owner when opening V4L2 buffers.
    targets = {d['video_device'] for d in devices if d.get('video_device')}
    for owner in Path('/proc').glob('[0-9]*/fd'):
        if owner.parent.name == str(os.getpid()):
            continue
        try:
            for fd in owner.iterdir():
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                if target in targets:
                    raise RuntimeError('相机已被其他程序占用：' + target)
        except (PermissionError, FileNotFoundError):
            continue


def _jpeg_frames(buffer, max_size=640 * 480 * 4):
    """Parse the existing v4l2_capture header and binary JPEG across pipe reads."""
    while buffer:
        end = buffer.find(b'\n')
        if end < 0 and len(buffer) <= 128:
            return
        if not 0 < end <= 128:
            raise ValueError('无效的预览帧头')
        size, stamp, number, flags = buffer[:end].split()
        size = int(size)
        if not 4 <= size <= max_size:
            raise ValueError('无效的预览帧长度')
        stop = end + 1 + size
        if len(buffer) < stop:
            return
        frame = bytes(buffer[end+1:stop])
        del buffer[:stop]
        if not (frame.startswith(b'\xff\xd8') and frame.endswith(b'\xff\xd9')):
            # Frame boundaries are known. Do not stop the other camera workers
            # or refresh this camera's five-second timeout with a broken frame.
            continue
        yield frame


def preview(devices, emit):
    if not devices:
        raise RuntimeError('没有可用于预览的 D435i 或 DCXIN 相机，请检查 USB 3 连接')
    children = []
    try:
        with selectors.DefaultSelector() as selector:
            last_frame, last_sent = {}, {}
            for d in devices:
                if d.get('error'):
                    raise RuntimeError(d['factory_serial'] + '：' + d['error'])
                serial = d['factory_serial']
                dcxin = d.get('identity_method') == 'uvc_port'
                width, height, fmt = (1280, 720, '--mjpeg') if dcxin else (640, 480, '--jpeg')
                child = subprocess.Popen([str(NODE/'v4l2_capture'), d['video_device'],
                                          str(width), str(height), '30', fmt],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, bufsize=0)
                children.append(child)
                selector.register(child.stdout, selectors.EVENT_READ, (serial, bytearray(), width * height * 4))
                last_frame[serial] = time.monotonic()
            while True:
                for key, _ in selector.select(.25):
                    serial, buffer, limit = key.data
                    data = os.read(key.fd, 65536)
                    if not data:
                        raise RuntimeError(serial + ' 预览中断，请检查相机是否被占用或已断开')
                    buffer.extend(data)
                    for jpeg in _jpeg_frames(buffer, limit):
                        now = last_frame[serial] = time.monotonic()
                        if now - last_sent.get(serial, -1) >= .2:
                            emit(dict(factory_serial=serial, jpeg=base64.b64encode(jpeg).decode('ascii')))
                            last_sent[serial] = now
                for serial, stamp in last_frame.items():
                    if time.monotonic() - stamp > 5:
                        raise RuntimeError(serial + ' 预览超时')
    finally:
        # Only reap the preview workers we started. Never stop another session.
        for child in children:
            child.stdout.close()
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def _interrupt(*unused):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('scan', 'preview'))
    args = parser.parse_args()
    def emit(obj):
        print(json.dumps(obj, ensure_ascii=False, allow_nan=False), flush=True)
    try:
        if args.action == 'scan':
            emit(scan())
        else:
            signal.signal(signal.SIGTERM, _interrupt)
            signal.signal(signal.SIGHUP, _interrupt)
            _require_idle()
            devices = scan()
            _require_idle()
            available = [d for d in devices if not d.get('error') and d['usb_speed_mbps'] >= 5000]
            _require_unused(available)
            preview(available, emit)
    except (KeyboardInterrupt, BrokenPipeError):
        return 0
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
