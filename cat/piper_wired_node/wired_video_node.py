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
from camera_usb import usb_status
from camera_modes import verify_mode
from transport_profiles import endpoint_profiles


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
        matches=re.findall(r'/(\d+-[\d.]+):\d+\.\d+', port)
        if not matches or serial in identities:
            raise RuntimeError('无法唯一识别 RealSense 出厂序列号: '+serial)
        identities[serial]=matches[-1]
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


def camera_device(camera, identities=None):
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
    for path in sorted(glob.glob('/sys/class/video4linux/*')):
        props = subprocess.check_output(['udevadm', 'info', '-q', 'property', '-p', path], text=True)
        device_path = os.path.realpath(path+'/device')
        identity_matches = (device_path.endswith('/'+usb_path+':1.3') if usb_path else
                            'ID_SERIAL_SHORT='+serial in props.splitlines())
        if not identity_matches:
            continue
        # RealSense RGB is the UVC interface 1.3, not the IR/depth stream.
        if not os.path.realpath(path+'/device').endswith(':1.3'):
            continue
        expected_driver = os.environ.get('PIPER_RGB_DRIVER')
        if expected_driver and (Path(path) / 'device' / 'driver').resolve().name != expected_driver:
            continue
        device = '/dev/'+os.path.basename(path)
        result = subprocess.run([str(ROOT/'v4l2_capture'), '--probe', device],
                                capture_output=True, text=True, timeout=3)
        if result.returncode == 0:
            info = json.loads(result.stdout)
            if info['capture'] and 'YUYV' in info['formats']:
                return device
    raise RuntimeError('Cannot find RealSense RGB capture device: '+serial)


def main():
    from preview_service import run
    run()


if __name__ == '__main__':
    main()
