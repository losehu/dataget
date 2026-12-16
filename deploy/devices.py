"""Discover Linux interfaces and render per-machine files. No CAN socket or robot commands."""
import argparse
import copy
import json
import math
from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parent.parent
NET = Path('/sys/class/net')
NM = '/etc/NetworkManager/system-connections/'
RULES = '/etc/udev/rules.d/'
CAN_HELPER = '/usr/local/sbin/piper-wired-can-up.py'
USB_IP = {'arm': '192.168.56.100', 'cat': '192.168.56.1'}
USB_NAME = {'arm': 'piperusb0', 'cat': 'usb0'}
LAN_IP = {'arm': '192.168.1.1', 'cat': '192.168.1.3'}
WIFI_IP = {'arm': '192.168.57.1', 'cat': '192.168.57.2'}
LINK_IPS = {'ethernet': LAN_IP, 'usb_rndis': USB_IP, 'wifi': WIFI_IP}


def _read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ''  # Hot unplug or an inactive link with no negotiated speed.


def _speed(path):
    try:
        return max(0, int(float(_read(path / 'speed'))))
    except (ValueError, OverflowError):
        return 0


def _properties(path):
    result = subprocess.run(['udevadm', 'info', '-q', 'property', '-p', str(path)],
                            text=True, capture_output=True, timeout=3)
    if result.returncode:
        return {}
    return dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)


def scan(*, include_can=True):
    """Single read-only pass. Never infer adapter identity from a CAN index or a MAC."""
    output = dict(can=[], rndis=[], ethernet=[])
    for net in sorted(NET.iterdir()):
        kind = _read(net / 'type')
        if kind == '280' and not include_can:
            continue
        if kind not in ('280', '1') or not (net / 'device').exists():
            continue
        device = (net / 'device').resolve()
        driver = (device / 'driver').resolve().name
        usb = next((p for p in (device, *device.parents) if (p / 'idVendor').exists()), None)
        serial = _read(usb / 'serial') if usb else ''
        if kind == '280':  # ARPHRD_CAN. Ignore onboard CAN and software interfaces.
            if not serial:
                continue
            props = _properties(net)
            if props.get('ID_SERIAL_SHORT') != serial or not props.get('ID_SERIAL'):
                continue
            flags = _read(net / 'flags')
            output['can'].append(dict(name=net.name, serial=serial, id_serial=props['ID_SERIAL'],
                                      up=bool(int(flags or '0', 0) & 1)))
        elif driver == 'rndis_host':
            if (serial and _read(usb / 'idVendor') == '2207' and _read(usb / 'idProduct') == '0019'):
                output['rndis'].append(dict(name=net.name, serial=serial, speed_mbps=_speed(usb)))
        elif (net.name not in USB_NAME.values() and not (net / 'wireless').exists()
              and not (net / 'phy80211').exists()):
            output['ethernet'].append(dict(name=net.name, mac=_read(net / 'address'),
                                           speed_mbps=_speed(net), carrier=_read(net / 'carrier') == '1'))
    return output


def _serial(device):
    serial = device.get('serial') if isinstance(device, dict) else None
    # This is also a literal udev ATTRS match. No wildcard, escape or quoting syntax.
    if not isinstance(serial, str) or not re.fullmatch(r'[a-zA-Z0-9._-]{1,126}', serial):
        raise ValueError('设备序列号缺失或包含无效字符')
    return serial


def _rndis_serial(device):
    serial = _serial(device)
    speed = device.get('speed_mbps')
    if type(speed) not in (int, float) or not math.isfinite(speed) or speed < 5000:
        raise ValueError('USB RNDIS 未达到 5000 Mbps，请检查 USB 3 数据线与接口')
    return serial


def profile(plan):
    name = plan.get('connection_profile', 'usb_rndis')
    if name not in ('usb_rndis', 'ethernet'):
        raise ValueError('未知采集链路')
    return name


def wireless_binding(plan, role):
    """A previously paired radio needs no passphrase when adding a USB cable."""
    from . import wifi
    if plan.get('wifi'):
        return wifi.binding(plan, role)
    port = plan['retained_wifi'][role]
    if not (plan.get('extend_links') or plan.get('supplement')) or not (
            isinstance(port.get('name'),str) and wifi.NAME.fullmatch(port['name'])
            and port['name'] not in ('lo','usb0','piperusb0') and wifi._mac(port.get('mac'))):
        raise ValueError('原无线配对身份无效')
    return port


def enabled_links(plan):
    """Wired bootstrap stays the primary link, additional routes require pairing."""
    names = [profile(plan)]
    if plan.get('add_usb') and names[0] == 'ethernet':
        _rndis_serial(plan['rndis'])
        names.append('usb_rndis')
    if plan.get('wifi') or plan.get('retained_wifi'):
        if wireless_binding(plan, 'arm')['mac'] == wireless_binding(plan, 'cat')['mac']:
            raise ValueError('两端无线网卡 MAC 地址重复')
        names.append('wifi')
    return names


def paired_network(role, plan, base):
    """Include only the chosen physical bindings, never the wireless PSK or SSID."""
    names = enabled_links(plan)
    net = dict(base)
    net.pop('wifi_ap80', None)
    if len(names) == 1:
        return net
    if net.get('connection_profile') != names[0] or 'listen_profiles' in net:
        raise ValueError('请先核对两端已配对的有线连接')
    net['paired_profiles'] = names
    if 'wifi' in names:
        port = wireless_binding(plan, role)
        if plan.get('retained_wifi') and (net.get('wifi_interface'),net.get('wifi_mac')) != (port['name'],port['mac']):
            raise RuntimeError('原 WiFi 网卡身份发生变化')
        net.update(wifi_interface=port['name'], wifi_mac=port['mac'])
        opts = plan.get('wifi') or {}
        if ((opts.get('mode') == 'ap' and opts.get('ap80') is True
             and opts.get('verified_ap80') is True)
                or (not opts and plan.get('retained_wifi') and plan.get('retained_wifi_ap80') is True)):
            net['wifi_ap80'] = True
    if 'usb_rndis' in names:
        net['rndis_serial'] = _rndis_serial(plan['rndis'])
    return net


def lan_binding(plan, role):
    """Validate the hardware identity and negotiated link before rendering any files."""
    ports = plan.get('ethernet')
    if role not in LAN_IP or not isinstance(ports, dict) or not isinstance(ports.get(role), dict):
        raise ValueError('缺少千兆直连网卡信息')
    port = ports[role]
    name, mac = port.get('name'), port.get('mac')
    if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}', name)
            or name in ('lo', 'usb0', 'piperusb0')):
        raise ValueError('直连网口名称无效')
    if (not isinstance(mac, str) or not re.fullmatch(r'(?:[A-Fa-f0-9]{2}:){5}[A-Fa-f0-9]{2}', mac)
            or int(mac[:2], 16) & 1 or mac == '00:00:00:00:00:00'):
        raise ValueError('直连网卡 MAC 地址无效')
    if port.get('carrier') is not True or port.get('speed_mbps') != 1000:
        raise ValueError('直连网卡未协商为 1000 Mbps，请检查网口和网线')
    return dict(port, mac=mac.lower())


def _binding(role, plan):
    if role not in USB_IP:
        raise ValueError('未知设备角色')
    device = plan[role + '_can']
    serial = _serial(device)
    name = device.get('name')
    if not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}', name):
        raise ValueError('无效 CAN 接口名')
    identity = device.get('id_serial')
    if not isinstance(identity, str) or not identity.strip():
        raise ValueError('USB-CAN 缺少 udev ID_SERIAL')
    # Do not interrupt a working leader. On machines with an unrelated can0,
    # give the selected idle adapter a stable, non-kernel-assigned name.
    target = 'piper_can'
    if role == 'arm':
        target = name if name == 'can0' or device.get('up') else 'piper_leader'
        if target == 'netcan0':
            raise ValueError('主臂接口名与从臂虚拟通道冲突')
    return dict(role=role, serial=serial, id_serial=identity, channel=target)


def build_configs(role, plan, cfg, network):
    """Keep caller-owned configuration untouched, including nested camera and tuning data."""
    if role not in USB_IP:
        raise ValueError('未知设备角色')
    leader, follower = (_binding(key, plan) for key in ('arm', 'cat'))
    if leader['serial'] == follower['serial']:
        raise ValueError('主从臂 USB-CAN 序列号重复')
    transport = profile(plan)
    peer = 'cat' if role == 'arm' else 'arm'
    cfg, network = copy.deepcopy(cfg), copy.deepcopy(network)
    cfg.update(leader=leader['channel'], follower='netcan0',
               adapter_serials={leader['channel']: leader['id_serial'], 'netcan0': follower['id_serial']},
               remote_adapter_serial=follower['serial'], connection_profile=transport,
               lock_root=str(Path(plan[role + '_home']) / 'piper_calibration'))
    network.setdefault('control_port', 45440)
    network.setdefault('video_port', 45441)
    network.update(key_file='link.key', can_serial=follower['serial'], can_channel=follower['channel'],
                   lock_file=str(Path(plan['cat_home']) / 'piper_wired_node' / '.can.lock'),
                   connection_profile=transport, transport_role='arm' if role == 'arm' else 'nvidia')
    for key in ('listen_profiles', 'data_interface', 'data_local_ip', 'data_peer_ip',
                'ethernet_interface', 'ethernet_mac', 'peer_ethernet_mac', 'rndis_serial',
                'paired_profiles', 'wifi_interface', 'wifi_mac'):
        network.pop(key, None)  # No implicit control path on the management network.
    if transport == 'ethernet':
        local, remote = lan_binding(plan, role), lan_binding(plan, peer)
        if local['mac'] == remote['mac']:
            raise ValueError('直连网卡 MAC 地址重复')
        network.update(interface=local['name'], ethernet_interface=local['name'],
                       ethernet_mac=local['mac'], peer_ethernet_mac=remote['mac'],
                       local_ip=LAN_IP[role], peer_ip=LAN_IP[peer])
    else:
        network.update(rndis_serial=_rndis_serial(plan['rndis']), interface=USB_NAME[role],
                       local_ip=USB_IP[role], peer_ip=USB_IP[peer])
    return cfg, paired_network(role, plan, network)


def _template(role, path):
    return (ROOT / role / 'system-config' / path.lstrip('/')).read_text()


def gadget_files():
    """Can be installed over the management link before there is a USB interface."""
    usb = '/etc/init.d/.usb_config'
    nm = NM + 'Piper ARM USB RNDIS.nmconnection'
    return {usb: (_template('cat', usb), 0o644), nm: (_template('cat', nm), 0o600)}


def arm_usb_files(rndis):
    rule = RULES + '70-piper-cat-rndis.rules'
    nm = NM + 'piper-direct-rndis.nmconnection'
    return {rule: (_template('arm', rule).replace('__RNDIS_SERIAL__', _rndis_serial(rndis)), 0o644),
            nm: (_template('arm', nm), 0o600)}


def system_files(role, plan):
    binding = _binding(role, plan)
    if profile(plan) == 'ethernet':
        lan_binding(plan, role)
        files = {}  # The network transaction owns the dedicated Ethernet profile.
    else:
        files = gadget_files() if role == 'cat' else arm_usb_files(plan['rndis'])
    files[CAN_HELPER] = (_template('cat', CAN_HELPER), 0o755)
    files['/etc/piper/can.json'] = (json.dumps(binding, sort_keys=True) + '\n', 0o600)
    if role == 'arm':
        rule = RULES + '91-piper-leader-can.rules'
        unit = '/etc/systemd/system/piper-leader-can-up.service'
        files[rule] = (_template('arm', rule).replace('__CAN_SERIAL__', binding['serial']), 0o644)
        # Retire only the old Piper-managed auto-start rule. A second local
        # adapter must not be taken over as a follower on its next hotplug.
        local = RULES + '90-piper-follower-can.rules'
        files[local] = (_template('arm', local), 0o644)
        files[unit] = (_template('arm', unit), 0o644)
    return files


def bind_rndis(serial):
    """Rename only the selected LubanCat USB host interface, never a management NIC."""
    matches = [dev for dev in scan()['rndis'] if dev['serial'] == serial]
    if len(matches) != 1:
        raise RuntimeError('未唯一找到指定 LubanCat RNDIS 设备')
    _rndis_serial(matches[0])
    name = matches[0]['name']
    target = USB_NAME['arm']
    if name == target:
        return
    if (NET / target).exists():
        raise RuntimeError('piperusb0 已被其他设备占用')
    was_up = bool(int(_read(NET / name / 'flags') or '0', 0) & 1)
    subprocess.run(['ip', 'link', 'set', 'dev', name, 'down'], check=True)
    try:
        subprocess.run(['ip', 'link', 'set', 'dev', name, 'name', target], check=True)
    except subprocess.CalledProcessError:
        if was_up and matches[0] in scan()['rndis']:
            subprocess.run(['ip', 'link', 'set', 'dev', name, 'up'], check=False)
        raise
    subprocess.run(['ip', 'link', 'set', 'dev', target, 'up'], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('scan')
    sub.add_parser('bind-rndis').add_argument('serial')
    args = parser.parse_args()
    if args.command == 'bind-rndis':
        bind_rndis(args.serial)
    else:
        print(json.dumps(scan(), ensure_ascii=False))


if __name__ == '__main__':
    main()
