"""Two explicit, directly attached transports; never an automatic failover."""
import json
from pathlib import Path

ROOT = Path('/home/arm/piper_teleop_cat')  # door copy: share network.json/link.key with original
PROFILES = {
    'ethernet': {'label': '千兆网线',
                 'arm': dict(interface='enp128s31f6', local_ip='192.168.1.1', peer_ip='192.168.1.3'),
                 'nvidia': dict(interface='eth1', local_ip='192.168.1.3', peer_ip='192.168.1.1')},
    'usb_rndis': {'label': 'USB RNDIS',
                  'arm': dict(interface='piperusb0', local_ip='192.168.56.100', peer_ip='192.168.56.1'),
                  'nvidia': dict(interface='usb0', local_ip='192.168.56.1', peer_ip='192.168.56.100')},
}


def current_profile(cfg=None):
    if cfg is None:
        path = ROOT/'network.json'
        cfg = json.loads(path.read_text()) if path.exists() else {}
    name = cfg.get('connection_profile', 'ethernet')
    if name not in PROFILES:
        raise RuntimeError('未知连接方式：'+str(name))
    return name


def arm_network(base, name):
    if name not in PROFILES:
        raise ValueError('Unknown transport')
    result = dict(base, **PROFILES[name]['arm'], connection_profile=name, transport_role='arm')
    result.pop('listen_profiles', None)
    for k in ('interface','local_ip','peer_ip'):
        result.pop('data_'+k,None)
    return result


def endpoint_profiles(cfg):
    if not cfg.get('listen_profiles'):
        return [cfg]  # Legacy and virtual-CAN configurations.
    return [dict(cfg, **p) for p in cfg['listen_profiles']]


def label(cfg=None):
    return PROFILES[current_profile(cfg)]['label']


def storage_source(name=None):
    name = name or current_profile()
    endpoint=PROFILES[name]['nvidia']
    return 'cat@%s:/home/cat/Piper网线遥操数据' % endpoint['local_ip']


def validate_arm_device(cfg):
    """Bind USB to the verified LubanCat RNDIS function, and require link speed."""
    role=cfg.get('transport_role')
    if role != 'arm':
        return
    name = current_profile(cfg)
    expected = PROFILES[name]['arm']
    if any(cfg.get(k) != v for k, v in expected.items()):
        raise RuntimeError('连接方式与固定 IP / 网口不匹配')
    net = Path('/sys/class/net')/cfg['interface']
    if name == 'ethernet':
        if (net/'address').read_text().strip() != 'f4:f1:9e:55:60:b9':
            raise RuntimeError('千兆网卡身份不符')
        if int((net/'speed').read_text()) != 1000:
            raise RuntimeError('网线尚未协商为 1000 Mbps')
    else:
        device = (net/'device').resolve()
        driver='rndis_host'
        if (device/'driver').resolve().name != driver:
            raise RuntimeError('所选 USB 网口类型不匹配：'+driver)
        parent = next((p for p in (device, *device.parents) if (p/'idVendor').exists()), None)
        if (parent is None or (parent/'idVendor').read_text().strip() != '2207'
                or (parent/'idProduct').read_text().strip() != '0019'
                or (parent/'serial').read_text().strip() != 'fb9ecc9d8a464705'):
            raise RuntimeError('USB RNDIS 不是已核对的 LubanCat 设备')
        if float((parent/'speed').read_text()) < 5000:
            raise RuntimeError('USB RNDIS 未达到 USB 3 / 5000 Mbps，请检查数据线与接口')
