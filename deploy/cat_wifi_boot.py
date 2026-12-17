"""One bounded boot check for the paired LubanCat USB radio. No robot or USB hub actions."""
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid


USB = Path('/sys/bus/usb/devices')
NET = Path('/sys/class/net')
PROBE = Path('/sys/bus/usb/drivers_probe')
NM = '/usr/bin/nmcli'


def read(file):
    try:
        return file.read_text().strip()
    except FileNotFoundError:
        return ''


def radios():
    return [p for p in USB.glob('*') if re.fullmatch(r'\d+-\d+(?:\.\d+)*', p.name)
            and read(p/'idVendor') == '368b' and read(p/'idProduct') == '8d85']


def nm(*args):
    return subprocess.run([NM, '-e', 'no', *args], capture_output=True, text=True, check=True,
                          env=dict(os.environ, LC_ALL='C', LANGUAGE='C'), timeout=14).stdout.strip()


def paired(dev, mac, bssid, uid):
    data = nm('-g', 'connection.id,connection.interface-name,802-11-wireless.mac-address,'
              '802-11-wireless.bssid,ipv4.addresses,ipv4.never-default',
              'connection', 'show', 'uuid', uid).lower().splitlines()
    return data == ['piper-wifi-cat', dev.lower(), mac, bssid, '192.168.57.2/24', 'yes']


def probe(port):
    """Reprobe an unbound vendor interface only. Never detach a working driver."""
    iface = port/(port.name + ':1.0')
    if (radios() != [port] or read(port/'bNumInterfaces') != '1'
            or read(port/'authorized') != '1' or read(iface/'bInterfaceClass') != 'ff'
            or (iface/'driver').is_symlink() or (port/'net').exists() or (iface/'net').exists()):
        return
    print('网卡驱动尚未绑定，重新检测 USB 接口', iface.name, flush=True)
    PROBE.write_text(iface.name)


def check(dev, mac, bssid):
    uid = str(uuid.uuid5(uuid.NAMESPACE_URL, 'piper:wifi:cat:' + mac))
    net = NET/dev
    # NetworkManager owns association and keeps retrying after this check exits.
    # A boot with firmware already loaded can leave just a USB device and no netdev.
    for attempt in range(18):
        if attempt:
            time.sleep(4)
        try:
            if not paired(dev, mac, bssid, uid):
                raise RuntimeError('无线配对已变更，未切换网络')
            ports = radios()
            if len(ports) > 1:
                raise RuntimeError('发现多个同型号无线网卡，跳过自动探测')
            if not ports:
                continue
            port = ports[0]
            if not net.exists():
                if attempt in (4, 10):
                    probe(port)
                continue
            if (not (net/'phy80211').exists()
                    or not (net/'device').resolve().is_relative_to(port.resolve())):
                raise RuntimeError('网口不属于配对的 USB 无线网卡')
            status = nm('-g', 'GENERAL.STATE,GENERAL.CON-UUID', 'device', 'show', dev).splitlines()
            if not status or not status[0].split():
                continue
            state, active = status[0].split()[0], status[1] if len(status) > 1 else ''
            if active not in ('', '--', uid):
                raise RuntimeError('网卡已用于其他网络，保持原连接')
            if state == '100' and active == uid and read(net/'address').lower() == mac:
                print('已自动连接配对热点', dev, bssid)
                return
            # Do not interrupt a handshake, a different network or an active session.
            if (attempt in (2, 7, 13) and state == '30' and active in ('', '--')
                    and read(net/'address').lower() == mac):
                nm('-w', '10', 'connection', 'up', 'uuid', uid, 'ifname', dev)
        except (OSError, subprocess.SubprocessError):
            continue
    raise RuntimeError('未能确认板端无线连接，请检查网卡供电和配对热点。系统将继续自动连接')


if __name__ == '__main__':
    check(*sys.argv[1:])
