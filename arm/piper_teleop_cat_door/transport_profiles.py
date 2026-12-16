"""Explicit paired links. Stop and verify the selected interface before switching."""
import json
import math
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / 'piper_teleop_cat'  # door copy: share network.json/link.key with original
PROFILES = {
    'ethernet': {'label': '千兆网线',
                 'arm': dict(local_ip='192.168.1.1', peer_ip='192.168.1.3'),
                 'nvidia': dict(local_ip='192.168.1.3', peer_ip='192.168.1.1')},
    'usb_rndis': {'label': 'USB RNDIS',
                  'arm': dict(interface='piperusb0', local_ip='192.168.56.100', peer_ip='192.168.56.1'),
                  'nvidia': dict(interface='usb0', local_ip='192.168.56.1', peer_ip='192.168.56.100')},
    'wifi': {'label': 'WiFi',
             'arm': dict(local_ip='192.168.57.1', peer_ip='192.168.57.2'),
             'nvidia': dict(local_ip='192.168.57.2', peer_ip='192.168.57.1')},
}


def current_profile(cfg=None):
    if cfg is None:
        path = ROOT/'network.json'
        cfg = json.loads(path.read_text()) if path.exists() else {}
    name = cfg.get('connection_profile', 'ethernet')
    if name not in PROFILES:
        raise RuntimeError('未知连接方式：'+str(name))
    return name


def _endpoint(cfg, name, role):
    endpoint = PROFILES[name][role]
    paired = cfg.get('paired_profiles')
    if paired is not None and (not isinstance(paired, list) or name not in paired):
        raise RuntimeError(PROFILES[name]['label']+' 尚未配对，请用部署助手添加该连接')
    if name == 'wifi':
        interface = cfg.get('wifi_interface', '')
        mac = cfg.get('wifi_mac', '')
        if (not paired or not isinstance(interface, str)
                or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}', interface)
                or interface in ('lo', 'usb0', 'piperusb0', cfg.get('ethernet_interface'))
                or not isinstance(mac, str)
                or not re.fullmatch(r'(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}', mac)
                or int(mac[:2],16) & 1 or mac == '00:00:00:00:00:00'):
            raise RuntimeError('WiFi 网卡尚未配对，请通过部署助手配置 WiFi')
        return dict(endpoint, interface=interface)
    if name == 'usb_rndis':
        if 'peer_ethernet_mac' in cfg and not paired:
            raise RuntimeError('当前设备仅配对了千兆网线，请通过部署助手重新配对 USB RNDIS')
        if paired and not cfg.get('rndis_serial'):
            raise RuntimeError('未绑定 USB RNDIS 设备')
        return endpoint
    interface = cfg.get('ethernet_interface', '')
    mac = cfg.get('ethernet_mac', '')
    if (not isinstance(interface, str) or not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}', interface)
            or interface in ('lo', 'usb0', 'piperusb0')
            or not isinstance(mac, str) or not re.fullmatch(r'(?:[a-fA-F0-9]{2}:){5}[a-fA-F0-9]{2}', mac)
            or int(mac[:2], 16) & 1 or mac == '00:00:00:00:00:00'):
        raise RuntimeError('未绑定千兆直连网卡，请通过部署助手核对设备')
    return dict(endpoint, interface=interface)


def arm_network(base, name):
    if name not in PROFILES:
        raise ValueError('Unknown transport')
    result = dict(base, **_endpoint(base, name, 'arm'), connection_profile=name, transport_role='arm')
    result.pop('listen_profiles', None)
    for k in ('interface','local_ip','peer_ip'):
        result.pop('data_'+k,None)
    return result


def endpoint_profiles(cfg):
    # Generate listeners from verified physical bindings, never accept arbitrary
    # addresses/ports from an interface override on a provisioned pair.
    if 'paired_profiles' in cfg:
        names = cfg['paired_profiles']
        if (not isinstance(names, list) or not names or not all(isinstance(n,str) and n in PROFILES for n in names)
                or len(names) != len(set(names)) or current_profile(cfg) not in names
                or 'listen_profiles' in cfg or cfg.get('transport_role') != 'nvidia'):
            raise RuntimeError('LubanCat 配对链路列表无效')
        entries = [dict(cfg, **_endpoint(cfg, n, 'nvidia'), connection_profile=n) for n in names]
        if len({e['interface'] for e in entries}) != len(entries):
            raise RuntimeError('多个链路不能共用一个网口')
        return entries
    if not cfg.get('listen_profiles'):
        return [cfg]  # Legacy and virtual-CAN configurations.
    if 'peer_ethernet_mac' in cfg or any(p.get('connection_profile') == 'wifi' for p in cfg['listen_profiles']):
        raise RuntimeError('已配对的千兆直连配置不能同时监听其他链路')
    return [dict(cfg, **p) for p in cfg['listen_profiles']]


def label(cfg=None):
    return PROFILES[current_profile(cfg)]['label']


def storage_source(name=None):
    name = name or current_profile()
    endpoint=PROFILES[name]['nvidia']
    return 'cat@%s:/home/cat/Piper网线遥操数据' % endpoint['local_ip']


def _rndis_serial(cfg):
    if 'rndis_serial' in cfg:
        return cfg['rndis_serial'] or None
    # Existing installations pin the serial in the system udev rule only.
    rule = Path('/etc/udev/rules.d/70-piper-cat-rndis.rules')
    try:
        lines = rule.read_text().splitlines()
    except OSError:
        return None
    serials = [match[1] for line in lines if not line.lstrip().startswith('#')
               and 'NAME="piperusb0"' in line
               for match in re.finditer(r'ATTRS\{serial\}=="([a-zA-Z0-9._-]+)"', line)]
    return serials[0] if len(serials) == 1 and serials[0] != '__RNDIS_SERIAL__' else None


def validate_arm_device(cfg):
    """Check the selected host interface and the Cat's paired Ethernet port."""
    role=cfg.get('transport_role')
    if role != 'arm':
        if role != 'nvidia' or cfg.get('connection_profile') not in ('ethernet', 'wifi'):
            return
        if cfg.get('listen_profiles') and 'ethernet_mac' not in cfg:
            return  # Legacy multi-listener configurations predate port binding.
    name = current_profile(cfg)
    expected = _endpoint(cfg, name, role)
    if any(cfg.get(k) != v for k, v in expected.items()):
        raise RuntimeError('连接方式与固定 IP / 网口不匹配')
    net = Path('/sys/class/net')/cfg['interface']
    if name == 'wifi':
        if (not (net/'phy80211').exists() and not (net/'wireless').exists()
                or (net/'address').read_text().strip().lower() != cfg['wifi_mac'].lower()):
            raise RuntimeError('无线网卡与部署时绑定的设备不符')
    elif name == 'ethernet':
        if (not (net/'device').exists() or (net/'phy80211').exists() or (net/'wireless').exists()
                or (net/'type').read_text().strip() != '1'
                or (net/'address').read_text().strip().lower() != cfg['ethernet_mac'].lower()):
            raise RuntimeError('千兆网卡身份不符')
        if (net/'speed').read_text().strip() != '1000':
            raise RuntimeError('网线尚未协商为 1000 Mbps')
    else:
        device = (net/'device').resolve()
        driver='rndis_host'
        if (device/'driver').resolve().name != driver:
            raise RuntimeError('所选 USB 网口类型不匹配：'+driver)
        parent = next((p for p in (device, *device.parents) if (p/'idVendor').exists()), None)
        if (parent is None or (parent/'idVendor').read_text().strip() != '2207'
                or (parent/'idProduct').read_text().strip() != '0019'
                or (parent/'serial').read_text().strip() != _rndis_serial(cfg)):
            raise RuntimeError('USB RNDIS 不是已核对的 LubanCat 设备')
        speed = float((parent/'speed').read_text())
        if not math.isfinite(speed) or speed < 5000:
            raise RuntimeError('USB RNDIS 未达到 USB 3 / 5000 Mbps，请检查数据线与接口')
