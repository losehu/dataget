"""Boot check plus a runtime keeper for the paired LubanCat USB radio. No robot or USB hub actions."""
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
PING = '/bin/ping'
HOTSPOT = '192.168.57.1'
KEEP_PERIOD = 2.0
# The AIC driver can report "connected" while frames no longer flow. Act
# only after a sustained outage so a WiFi fade never triggers a reconnect.
DEAD_AFTER = 6
DOWN_AFTER = 8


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


def tune_queue(dev):
    """Only upgrade the default single FIFO. Preserve mq and custom policies."""
    tc = '/usr/sbin/tc'
    if not os.access(tc, os.X_OK):
        return
    try:
        result = subprocess.run([tc, 'qdisc', 'show', 'dev', dev],
                                capture_output=True, text=True, timeout=2, check=True)
        if result.stdout.startswith('qdisc pfifo_fast 0: root '):
            subprocess.run([tc, 'qdisc', 'replace', 'dev', dev, 'root', 'fq_codel'],
                           capture_output=True, timeout=2, check=True)
    except (OSError, subprocess.SubprocessError):
        pass


def keep_awake(port):
    """USB autosuspend can stall the radio for tens of ms at every resume."""
    control = port/'power'/'control'
    try:
        if read(control) not in ('', 'on'):
            control.write_text('on')
    except OSError:
        pass


def reachable():
    if not os.access(PING, os.X_OK):
        return True  # No probe available: never act on a guess.
    return subprocess.run([PING, '-n', '-q', '-c', '1', '-W', '1', HOTSPOT],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          timeout=4).returncode == 0


def keep(dev, mac, bssid, period=KEEP_PERIOD, rounds=None, sleep=time.sleep):
    """Runtime keeper: NM handles normal roaming, this handles a wedged radio."""
    uid = str(uuid.uuid5(uuid.NAMESPACE_URL, 'piper:wifi:cat:' + mac))
    tuned = False
    dead = down = 0
    while rounds is None or rounds > 0:
        rounds = None if rounds is None else rounds - 1
        sleep(period)
        try:
            ports = radios()
            if len(ports) != 1 or not (NET/dev).exists():
                dead = down = 0
                continue
            keep_awake(ports[0])
            if not paired(dev, mac, bssid, uid):
                continue
            status = nm('-g', 'GENERAL.STATE,GENERAL.CON-UUID', 'device', 'show', dev).splitlines()
            state = status[0].split()[0] if status and status[0].split() else ''
            active = status[1] if len(status) > 1 else ''
            if active not in ('', '--', uid):
                dead = down = 0
                continue  # The operator reused the radio for another network.
            if state == '100' and active == uid:
                if not tuned:
                    tune_queue(dev)
                    tuned = True
                down = 0
                dead = 0 if reachable() else dead + 1
                if dead >= DEAD_AFTER:
                    print('配对热点 %d 秒不可达，重新关联' % int(dead * period), flush=True)
                    nm('-w', '10', 'connection', 'up', 'uuid', uid, 'ifname', dev)
                    dead = 0
            elif state == '30' and active in ('', '--'):
                down += 1
                if down >= DOWN_AFTER:
                    print('配对热点已断开 %d 秒，重新连接' % int(down * period), flush=True)
                    nm('-w', '10', 'connection', 'up', 'uuid', uid, 'ifname', dev)
                    down = 0
            else:
                down = dead = 0  # NM is mid-handshake; never interrupt it.
        except (OSError, subprocess.SubprocessError):
            continue


if __name__ == '__main__':
    try:
        check(*sys.argv[1:])
    except RuntimeError as error:
        print(error, flush=True)
    keep(*sys.argv[1:])
