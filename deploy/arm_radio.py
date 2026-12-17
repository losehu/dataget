"""Standalone ARM boot/hotplug helper. Only the AIC8800D80 USB device is handled."""
from pathlib import Path
import re
import subprocess
import sys
import time


USB = Path('/sys/bus/usb/devices')
NET = Path('/sys/class/net')
BLOCK = Path('/sys/class/block')
MOUNTS = Path('/proc/self/mountinfo')
BIND = Path('/sys/bus/usb/drivers/usb-storage/bind')
SWITCH = '/usr/sbin/usb_modeswitch'
CD, LOADER, RADIO = 'a69c:5723', 'a69c:8d80', '368b:8d85'


def read(path):
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ''


def candidates():
    found = []
    for p in USB.glob('*'):
        if re.fullmatch(r'\d+-\d+(?:\.\d+)*', p.name):
            kind = (read(p/'idVendor') + ':' + read(p/'idProduct')).lower()
            if kind in (CD, LOADER, RADIO):
                found.append((p, kind))
    return found


def interface(port):
    # Some drivers attach the netdev to the USB device itself, others
    # to its interface (e.g. 1-4:1.0).
    device = port.resolve()
    for net in NET.iterdir():
        if (net/'phy80211').exists() and (net/'device').resolve().is_relative_to(device):
            return net.name
    return None


def state(port):
    found = candidates()
    if not found:
        return None  # Expected briefly when changing USB personalities.
    if len(found) != 1 or found[0][0] != port:
        raise RuntimeError('检测到多个同型号设备或 USB 端口改变，已停止初始化')
    return found[0][1]


def identity(port):
    interface = port/(port.name + ':1.0')
    if (state(port) != CD or read(port/'product') != 'Aic MSC'
            or read(interface/'bInterfaceClass') != '08'):
        raise RuntimeError('无线网卡安装盘身份已变化')
    numbers = read(port/'busnum'), read(port/'devnum')
    if not all(re.fullmatch('[0-9]{1,3}', n) and int(n) > 0 for n in numbers):
        raise RuntimeError('异常的 USB 总线或设备编号')
    return numbers


def disk_ready(port):
    blocks = [b for b in BLOCK.iterdir() if port.resolve() in b.resolve().parents]
    mounted = {line.split()[2] for line in MOUNTS.read_text().splitlines()}
    if any(read(b/'dev') in mounted or any((b/'holders').iterdir()) for b in blocks):
        raise RuntimeError('网卡安装盘已挂载或正在使用，未执行弹出')
    disks = [b for b in blocks if not (b/'partition').exists()]
    if len(disks) > 1:
        raise RuntimeError('网卡端口下有多个磁盘，未执行弹出')
    return bool(disks and read(disks[0]/'ro') == '1' and int(read(disks[0]/'size') or 0) > 0)


def command(*args):
    # usb_modeswitch can exit successfully after a USB timeout. Always verify sysfs.
    try:
        subprocess.run(args, check=True, timeout=14)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        print(error, file=sys.stderr, flush=True)


def switch(port):
    iface = port/(port.name + ':1.0')
    for _ in range(12):
        if (iface/'bInterfaceClass').exists():
            break
        time.sleep(.25)
    numbers = identity(port)
    for tick in range(32):
        if identity(port) != numbers:
            raise RuntimeError('无线网卡设备编号改变，取消弹出')
        if disk_ready(port):
            if identity(port) != numbers:
                raise RuntimeError('无线网卡在弹出前发生变化')
            command(SWITCH, '-K', '-v', '0xa69c', '-p', '0x5723',
                    '-b', numbers[0], '-g', numbers[1])
            return
        # A failed early eject can leave the storage interface unbound.
        # Restore only this one interface, never reset a shared USB hub.
        if tick == 7 and not (iface/'driver').exists():
            if not BIND.exists():
                command('/usr/sbin/modprobe', 'usb_storage')
            if not (iface/'driver').exists() and identity(port) == numbers:
                BIND.write_text(iface.name)
        time.sleep(.25)
    print('等待只读安装盘就绪超时，未执行弹出', file=sys.stderr, flush=True)


def initialize():
    found = candidates()
    if not found:
        return
    port = found[0][0]
    for attempt in range(1, 4):
        kind = state(port)
        print(f'USB {port.name} {kind} 第 {attempt} 次检查', flush=True)
        if kind == CD:
            switch(port)
        # Let the kernel bind both driver stages. Never send storage commands
        # in firmware or radio mode, even if the network device takes time.
        for tick in range(40):
            kind = state(port)
            if kind == RADIO:
                name = interface(port)
                if name:
                    print(f'USB {port.name} 无线网卡已就绪 {name}', flush=True)
                    return
            if kind == CD and tick >= 12:
                break
            if kind in (LOADER, RADIO) and tick == 12:
                command('/usr/sbin/modprobe', 'aic_load_fw' if kind == LOADER else 'aic8800_fdrv')
            time.sleep(.25)
    raise RuntimeError('未能在原 USB 端口建立无线网口，请检查网卡和驱动签名')


if __name__ == '__main__':
    initialize()
