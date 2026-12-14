#!/usr/bin/env python3
"""Separate low-priority JPEG95 stream; the CAN watchdog never depends on it."""
import glob
import hmac
import json
import os
from pathlib import Path
import queue
import secrets
import socket
import struct
import subprocess
import threading
import time
import sys
import re

from wired_common import ROOT, assert_wired, config, key_bytes
from camera_usb import dcxin_port, usb_status
from camera_modes import verify_mode
from transport_profiles import endpoint_profiles


def physical_usb_port(path):
    matches = re.findall(r'/(\d+-[\d.]+):\d+\.\d+', path)
    if not matches:
        raise RuntimeError('无法识别 RealSense USB 端口：' + path)
    return matches[-1]


def factory_identities(required_rgb=0):
    driver = os.environ.get('PIPER_RGB_DRIVER')
    if driver and required_rgb:
        patches = Path('/sys/bus/usb/drivers') / driver
        deadline = time.monotonic() + 8
        while len(list(patches.glob('*:1.3'))) < required_rgb:
            if time.monotonic() >= deadline:
                raise RuntimeError('等待 LubanCat 相机绑定修复驱动超时，请检查 USB 3 连接。')
            time.sleep(.15)
    # SDK factory serials differ from the UVC USB-descriptor serials on D435i.
    # Resolve them afresh so a cable/port change never reassigns a camera role.
    sys.path.insert(0, str(ROOT/'tools'/'realsense_sdk'))
    import pyrealsense2 as rs
    identities={}
    for device in rs.context().query_devices():
        serial=device.get_info(rs.camera_info.serial_number)
        port=device.get_info(rs.camera_info.physical_port)
        if serial in identities:
            raise RuntimeError('无法唯一识别 RealSense 出厂序列号: '+serial)
        identities[serial]=physical_usb_port(port)
    return identities


def read_exact(stream, count):
    chunks = []
    remaining = count
    while remaining:
        data = stream.read(remaining)
        if not data:
            raise EOFError('Capture process exited')
        chunks.append(data)
        remaining -= len(data)
    return b''.join(chunks)


def _dcxin_device(camera, sys_root=Path('/sys')):
    """Use only MJPG capture nodes below the configured USB device, never its serial."""
    port = dcxin_port(camera)
    parent = (sys_root/'bus/usb/devices'/port).resolve(strict=True)
    if (parent.name != port or (parent/'idVendor').read_text().strip().lower() != '1bcf'
            or (parent/'idProduct').read_text().strip().lower() != '2d50'):
        raise RuntimeError('指定 USB 端口没有 DCXIN 相机 ' + port)
    matches = []
    for node in sorted((sys_root/'class/video4linux').glob('video[0-9]*')):
        interface = (node/'device').resolve()
        if interface.parent != parent or not interface.name.startswith(port + ':'):
            continue
        if (interface/'driver').resolve().name != 'uvcvideo':
            continue
        device = '/dev/' + node.name
        result = subprocess.run([str(ROOT/'v4l2_capture'), '--probe', device],
                                capture_output=True, text=True, timeout=3)
        if result.returncode:
            raise RuntimeError('无法查询 DCXIN 设备 ' + device + ' ' + result.stderr.strip()[:200])
        info = json.loads(result.stdout)
        if info['capture'] and 'MJPG' in info['formats']:
            matches.append(device)
    if len(matches) != 1:
        raise RuntimeError('DCXIN 端口 %s 应有一个 MJPG 采集节点，实际 %d 个' % (port, len(matches)))
    return matches[0]


def camera_device(camera, identities=None, *, check_driver=True):
    if camera.get('identity_method') == 'uvc_port':
        return _dcxin_device(camera)
    serial = camera['serial']
    usb_path = camera.get('usb_path')
    if camera.get('factory_serial'):
        identities=factory_identities() if identities is None else identities
        usb_path=identities.get(camera['factory_serial'])
        if not usb_path:
            raise RuntimeError('找不到指定出厂序列号的相机: '+camera['factory_serial'])
    if usb_path:
        parent = Path('/sys/bus/usb/devices')/usb_path
        if ((parent/'idVendor').read_text().strip(), (parent/'idProduct').read_text().strip()) != ('8086', '0b3a'):
            raise RuntimeError('USB camera path does not contain the configured RealSense: '+usb_path)
        if camera.get('usb_path') and camera.get('factory_serial') and (parent/'serial').read_text().strip() != serial:
            raise RuntimeError('出厂序列号与 USB 序列号不匹配，请重新登记相机：' + serial)
    failures = []
    for path in sorted(glob.glob('/sys/class/video4linux/*')):
        device_path = os.path.realpath(path+'/device')
        # Probe only the matching USB RGB interface. Other nodes can still
        # be settling after a reconnect and may not have a udev database row.
        if not device_path.endswith(':1.3'):
            continue
        if usb_path:
            if not device_path.endswith('/'+usb_path+':1.3'):
                continue
        else:
            props = subprocess.check_output(['udevadm', 'info', '-q', 'property', '-p', path],
                                            text=True, timeout=3)
            if 'ID_SERIAL_SHORT='+serial not in props.splitlines():
                continue
        expected_driver = os.environ.get('PIPER_RGB_DRIVER') if check_driver else None
        if expected_driver and (Path(path) / 'device' / 'driver').resolve().name != expected_driver:
            continue
        device = '/dev/'+os.path.basename(path)
        result = subprocess.run([str(ROOT/'v4l2_capture'), '--probe', device],
                                capture_output=True, text=True, timeout=3)
        if result.returncode == 0:
            info = json.loads(result.stdout)
            if info['capture'] and 'YUYV' in info['formats']:
                return device
        elif result.stderr:
            failures.append(device + ': ' + result.stderr.strip()[:200])
    detail = '；'.join(failures)
    raise RuntimeError('找不到可用的 RealSense RGB 设备 ' + serial + ('：' + detail if detail else ''))


def main():
    from preview_service import run
    run()


if __name__ == '__main__':
    main()
