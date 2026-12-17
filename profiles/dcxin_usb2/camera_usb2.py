#!/usr/bin/python3
"""Boot-time USB 2.0 selection for the three paired DCXIN camera connectors."""
import argparse
import ctypes
import fcntl
import os
from pathlib import Path
import stat
import struct
import sys
import time


USB = Path('/sys/bus/usb/devices')
VIDEO = Path('/sys/class/video4linux')
PROC = Path('/proc')
PAIRS = {'ghn': ('6-1', '1-1'), 'duyidong': ('8-1', '7-1')}
SS, HS = PAIRS['ghn']
PORTS = (2, 3, 4)  # Never address port 1.
CTRL = struct.Struct('@BBHHHIP')
USBDEVFS_CONTROL = 0xC0185500  # _IOWR('U', 0, struct usbdevfs_ctrltransfer), arm64


class Unsafe(RuntimeError):
    pass


def require(condition, error):
    if not condition:
        raise Unsafe(error)


def read(path):
    return path.read_text().strip()


def dev_number(path):
    major, minor = read(path / 'dev').split(':')
    return os.makedev(int(major), int(minor))


def hub(name):
    expected = {SS: ('0626', '5000'), HS: ('0610', '480')}[name]
    p = (USB / name).resolve(strict=True)
    require(p.name == name and p.parent.name == 'usb' + name[0],
            f'{name} 集线器路径变化')
    require(read(p/'idVendor') == '05e3' and read(p/'bcdDevice') == '0663'
            and (read(p/'idProduct'), read(p/'speed')) == expected
            and read(p/'bDeviceClass') == '09' and read(p/'maxchild') == '4',
            f'{name} 集线器身份或版本不匹配')
    bus, addr = int(read(p/'busnum')), int(read(p/'devnum'))
    require(bus == int(name[0]) and 2 <= addr <= 127, f'{name} 总线地址异常')
    dev = dev_number(p)
    require(dev == os.makedev(189, 128 * (bus-1) + addr-1), f'{name} 设备号不匹配')
    return p, addr, dev


def camera(name, port):
    require(port in PORTS, '禁止操作非相机端口')
    node = USB / f'{name}.{port}'
    if not os.path.lexists(node):
        return None
    p = node.resolve(strict=True)
    require(p.name == node.name and p.parent == (USB / name).resolve(strict=True),
            f'{node.name} 不是指定集线器的直接下游设备')
    require((read(p/'idVendor'), read(p/'idProduct')) == ('1bcf', '2d50')
            and read(p/'product').casefold() == 'dcxin camera'
            and read(p/'speed') == ('480' if name == HS else '5000'),
            f'{node.name} 相机型号、产品名称或速率不匹配')
    return p, dev_number(p)


def topology():
    hubs = (hub(SS), hub(HS))
    cameras = {}
    for port in PORTS:
        source, target = camera(SS, port), camera(HS, port)
        require(not (source and target), f'端口 {port} 的 USB 2.0 位置已占用')
        if not source and not target:
            raise FileNotFoundError(f'等待端口 {port} 相机枚举')
        cameras[port] = (SS, source) if source else (HS, target)
    return hubs, cameras


def nodes(cameras):
    devices = set()
    for _, (name, (path, _)) in cameras.items():
        if name != SS:
            continue
        found = False
        for v in VIDEO.glob('video[0-9]*'):
            if path in (v/'device').resolve(strict=True).parents:
                devices.add(dev_number(v))
                if read(v/'index') == '0':
                    found = True
        if not found:
            raise FileNotFoundError(f'等待 {path.name} 的视频节点')
    return devices


def idle(devices):
    # Match actual device numbers, including handles opened via /dev/v4l/by-*.
    for pid in PROC.iterdir():
        if not pid.name.isdecimal():
            continue
        try:
            for fd in (pid/'fd').iterdir():
                try:
                    st = fd.stat()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                if stat.S_ISCHR(st.st_mode) and st.st_rdev in devices:
                    raise Unsafe(f'进程 {pid.name} 正在使用相机，未切换')
        except (FileNotFoundError, ProcessLookupError):
            continue


def wait_ready(deadline, verify=False):
    while True:
        try:
            hubs, cameras = topology()
            if not verify:
                nodes(cameras)
            return hubs, cameras
        except FileNotFoundError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.2)


def disable_ss(fd, port):
    require(port in PORTS and CTRL.size == 24 and ctypes.sizeof(ctypes.c_void_p) == 8
            and sys.byteorder == 'little', '不支持此端口或 USB 控制结构')
    # Class, other recipient, SET_FEATURE(PORT_LINK_STATE, eSS.Disabled).
    # No PORT_POWER, no reset, no driver unbinding and no command to the HS hub.
    packet = bytearray(CTRL.pack(0x23, 3, 5, (4 << 8) | port, 0, 1000, 0))
    require(fcntl.ioctl(fd, USBDEVFS_CONTROL, packet, True) == 0,
            f'端口 {port} 的链路状态请求失败')


def run(check=False):
    deadline = time.monotonic() + 24
    hubs, expected = wait_ready(time.monotonic() + (0 if check else 12), check)
    pending = [n for n in PORTS if expected[n][0] == SS]
    if check or not pending:
        require(not pending, f'尚未切换至 USB 2.0 的相机端口 {pending}')
        print(f'三台 DCXIN 相机已在 {HS}.2/3/4 以 480M 连接，无需切换')
        return
    idle(nodes(expected))
    path, addr, dev = hubs[0]
    bus = int(read(path/'busnum'))
    fd = os.open(f'/dev/bus/usb/{bus:03d}/{addr:03d}',
                 os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        require(stat.S_ISCHR(st.st_mode) and st.st_rdev == dev, '集线器文件身份不匹配')
        for port in pending:
            idle(nodes(expected))
            require(topology() == (hubs, expected), '切换前 USB 拓扑已变化')
            require(time.monotonic() < deadline, '切换等待超时')
            disable_ss(fd, port)
            until = min(deadline, time.monotonic()+3.5)
            while time.monotonic() < until:
                time.sleep(.1)
                try:
                    require((hub(SS), hub(HS)) == hubs, '切换期间集线器已变化')
                    if camera(SS, port) is not None:
                        continue
                    target = camera(HS, port)
                except FileNotFoundError:
                    continue
                if target:
                    expected[port] = HS, target
                    print(f'{SS}.{port} → {HS}.{port} DCXIN 480M', flush=True)
                    break
            else:
                raise Unsafe(f'未确认 {HS}.{port} 相机以 480M 重连，停止后续操作')
        require(topology() == (hubs, expected), '最终相机拓扑不匹配')
    finally:
        os.close(fd)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='只读核验三台 USB 2.0 相机')
    parser.add_argument('--profile', required=True, choices=tuple(PAIRS))
    args = parser.parse_args()
    SS, HS = PAIRS[args.profile]
    try:
        run(args.check)
    except (Unsafe, OSError, ValueError) as exc:
        print(f'{args.profile} 相机 USB 2.0 检查失败，{exc}', file=sys.stderr)
        sys.exit(1)
