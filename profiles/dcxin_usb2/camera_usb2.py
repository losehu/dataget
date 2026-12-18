#!/usr/bin/python3
"""Keep the DCXIN cameras listed in this board's config.json on USB 2.0.

Works on every paired board without a per-machine profile. The camera ports come
from the local config ("camera_usb_mbps": 480 and each camera's "usb_path", e.g.
7-1.2). The matching USB 3 hub is found through the kernel's port "peer" link or,
when the USB 2 hub sits on another controller and has no peer link, as the only
GL3523 USB 3 hub on the board. Only listed camera ports are switched. Any other
device on the hub (e.g. the USB-CAN adapter) is never addressed and must stay the
same before and after each switch.
"""
import argparse
import ctypes
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import struct
import sys
import time


USB = Path('/sys/bus/usb/devices')
VIDEO = Path('/sys/class/video4linux')
PROC = Path('/proc')
CONFIG = Path('/home/cat/piper_wired_node/config.json')
LOCK = Path(__file__)
SS_ID, HS_ID = ('05e3', '0626', '5000'), ('05e3', '0610', '480')
CAMERA_ID = ('1bcf', '2d50')
PATH = re.compile(r'([1-9][0-9]*-[1-4](?:\.[1-4])*)\.([1-4])')
SS = HS = None
PORTS = ()
CTRL = struct.Struct('@BBHHHIP')
USBDEVFS_CONTROL = 0xC0185500  # _IOWR('U', 0, struct usbdevfs_ctrltransfer), arm64


class Unsafe(RuntimeError):
    pass


class Skip(Exception):
    pass


def require(condition, error):
    if not condition:
        raise Unsafe(error)


def read(path):
    return path.read_text().strip()


def dev_number(path):
    major, minor = read(path / 'dev').split(':')
    return os.makedev(int(major), int(minor))


def layout(config):
    """USB 2 hub and camera ports from the board's own capture config."""
    cfg = json.loads(config.read_text())
    if cfg.get('camera_usb_mbps') != 480:
        raise Skip('本机配置未选择 USB 2.0（camera_usb_mbps 不是 480），不切换')
    hubs, ports = set(), []
    for c in cfg.get('cameras') or []:
        match = PATH.fullmatch(str(c.get('usb_path', '')))
        require(match, f'相机 usb_path 格式异常：{c.get("usb_path")}')
        require((c.get('usb_vid', '1bcf'), c.get('usb_pid', '2d50')) == CAMERA_ID,
                f'{c.get("usb_path")} 不是 DCXIN 1bcf:2d50 相机')
        hubs.add(match[1])
        ports.append(int(match[2]))
    require(len(hubs) == 1 and len(ports) == len(set(ports)) >= 1,
            '配置中的相机须位于同一 USB 2.0 集线器的不同端口')
    return hubs.pop(), tuple(sorted(ports))


def hub(name, expected):
    p = (USB / name).resolve(strict=True)
    bus = int(name.split('-')[0])
    parent = f'usb{bus}' if '.' not in name else name.rsplit('.', 1)[0]
    require(p.name == name and p.parent.name == parent, f'{name} 集线器路径变化')
    require((read(p/'idVendor'), read(p/'idProduct'), read(p/'speed')) == expected
            and read(p/'bDeviceClass') == '09' and read(p/'maxchild') == '4',
            f'{name} 集线器型号或速率不匹配')
    addr = int(read(p/'devnum'))
    require(int(read(p/'busnum')) == bus and 2 <= addr <= 127, f'{name} 总线地址异常')
    dev = dev_number(p)
    require(dev == os.makedev(189, 128 * (bus-1) + addr-1), f'{name} 设备号不匹配')
    return p, addr, dev, read(p/'bcdDevice')


def companion(hs):
    """Name of the USB 3 half of the same physical hub."""
    hs_path, _, _, firmware = hub(hs, HS_ID)
    peers = set()
    for port in range(1, 5):
        link = hs_path / f'{hs}:1.0' / f'{hs}-port{port}' / 'peer'
        if os.path.lexists(link):
            target = link.resolve(strict=True)
            require(target.name.rsplit('-port', 1)[1] == str(port), f'{hs} 端口 {port} 对应关系异常')
            peers.add(target.parent.parent.name)
    if peers:
        require(len(peers) == 1, f'{hs} 对应多个 USB 3 集线器')
        ss = peers.pop()
    else:
        found = []
        for p in USB.iterdir():
            if ':' in p.name or p.name.startswith('usb'):
                continue
            try:
                if (read(p/'idVendor'), read(p/'idProduct'), read(p/'speed')) == SS_ID:
                    found.append(p.name)
            except FileNotFoundError:
                continue
        require(len(found) == 1, f'无法唯一确定 {hs} 对应的 USB 3 集线器：{sorted(found)}')
        ss = found[0]
    require(hub(ss, SS_ID)[3] == firmware, f'{ss} 与 {hs} 集线器固件版本不一致')
    return ss


def others(name):
    """Identity of every non-camera device on the hub; must not change."""
    found = []
    for p in sorted((USB / name).resolve(strict=True).iterdir()):
        match = re.fullmatch(re.escape(name) + r'\.([1-4])', p.name)
        if match and int(match[1]) not in PORTS:
            found.append((p.name, read(p/'idVendor'), read(p/'idProduct'), dev_number(p)))
    return tuple(found)


def hardware():
    """Read-only check of both hubs and the devices on non-camera ports."""
    ss, hs = hub(SS, SS_ID), hub(HS, HS_ID)
    require(ss[3] == hs[3], f'{SS} 与 {HS} 集线器固件版本不一致')
    return ss, hs, others(SS), others(HS)


def camera(name, port):
    require(name in (SS, HS) and type(port) is int and port in PORTS, '禁止操作非相机端口')
    node = USB / f'{name}.{port}'
    if not os.path.lexists(node):
        return None
    p = node.resolve(strict=True)
    require(p.name == node.name and p.parent == (USB / name).resolve(strict=True),
            f'{node.name} 不是指定集线器的直接下游设备')
    require((read(p/'idVendor'), read(p/'idProduct')) == CAMERA_ID
            and read(p/'product').casefold() == 'dcxin camera'
            and read(p/'speed') == ('480' if name == HS else '5000'),
            f'{node.name} 相机型号、产品名称或速率不匹配')
    return p, dev_number(p)


def topology():
    hubs = hardware()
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
    require(type(port) is int and port in PORTS and 1 <= port <= 4
            and CTRL.size == 24 and ctypes.sizeof(ctypes.c_void_p) == 8
            and sys.byteorder == 'little', '不支持此端口或 USB 控制结构')
    # Class, other recipient, SET_FEATURE(PORT_LINK_STATE, eSS.Disabled).
    # No PORT_POWER, no reset, no driver unbinding and no command to the HS hub.
    packet = bytearray(CTRL.pack(0x23, 3, 5, (4 << 8) | port, 0, 1000, 0))
    require(fcntl.ioctl(fd, USBDEVFS_CONTROL, packet, True) == 0,
            f'端口 {port} 的链路状态请求失败')


def summary():
    return f'{len(PORTS)} 台 DCXIN 相机已在 {HS}.' + '/'.join(map(str, PORTS)) + ' 以 480M 连接'


def run(check=False):
    deadline = time.monotonic() + 24
    hubs, expected = wait_ready(time.monotonic() + (0 if check else 12), check)
    pending = [n for n in PORTS if expected[n][0] == SS]
    if check or not pending:
        require(not pending, f'尚未切换至 USB 2.0 的相机端口 {pending}')
        print(summary())
        return
    idle(nodes(expected))
    path, addr, dev, _ = hubs[0]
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
                    require(hardware() == hubs, '切换期间集线器或其他 USB 设备已变化')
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


def on_usb3():
    return any(os.path.lexists(USB / f'{SS}.{port}') for port in PORTS)


def recover():
    # Called on every camera hotplug. When nothing came back on USB 3 this must
    # not open or interrupt any camera. A hub reset brings the cameras back one by
    # one, so look again after each pass.
    for _ in range(3):
        if not on_usb3():
            return
        run()
    require(not on_usb3(), '多次切换后仍有相机在 USB 3 上')


def setup(config):
    global SS, HS, PORTS
    HS, PORTS = layout(config)
    SS = companion(HS)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='只读核验相机均以 USB 2.0 连接')
    parser.add_argument('--recover', action='store_true', help='仅当相机重新枚举到 USB 3 时切回 USB 2')
    parser.add_argument('--config', type=Path, default=CONFIG, help='板端 piper_wired_node 配置')
    parser.add_argument('--profile', help='已废弃，忽略；端口从配置读取')
    args = parser.parse_args(argv)
    lock = None
    try:
        if not args.check:
            # Boot and hotplug runs share the hub; run them one at a time.
            lock = os.open(LOCK, os.O_RDONLY | os.O_CLOEXEC)
            fcntl.flock(lock, fcntl.LOCK_EX)
        setup(args.config)
        if args.recover and not args.check:
            recover()
        else:
            run(args.check)
    except Skip as exc:
        print(exc)
    except (Unsafe, OSError, ValueError) as exc:
        print(f'相机 USB 2.0 检查失败，{exc}', file=sys.stderr)
        return 1
    finally:
        if lock is not None:
            os.close(lock)
    return 0


if __name__ == '__main__':
    sys.exit(main())
