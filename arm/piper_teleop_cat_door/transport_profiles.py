"""Explicit, directly attached transports; never an automatic failover."""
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
    # ARM 主机自建 2.4 GHz 热点（hostapd，piperap0），LubanCat 作为客户端直连，无网关。
    'wifi': {'label': 'WiFi 热点',
             'arm': dict(interface='piperap0', local_ip='192.168.57.1', peer_ip='192.168.57.2'),
             'nvidia': dict(interface='piperwifi0', local_ip='192.168.57.2', peer_ip='192.168.57.1')},
}
WIFI_ARM_MAC = None  # piperap0 MAC，部署时写入；None 表示仅校验为无线接口

# 跨网络的跟随链路时序。有线保持原值；WiFi 有空口重传/信道竞争，适当放宽。
# 只放宽"经过网络"的量：指令年龄、校时不确定度、租约、ACK 等待、经网络到达的反馈/状态新鲜度。
# LubanCat 本机的相机/从臂检查（相机间偏差、帧到达、从臂反馈年龄、CAN 错误、端点卡顿）不在此表，仍保持严格。
WIRED_TIMING = dict(
    clock_uncertainty=.0025,     # 允许的校时不确定度 (s)
    command_age=.025,            # 指令/心跳最大年龄 (s)
    peer_lease=.12,              # Cat 看门狗：链路心跳租约 (s)
    control_lease=.2,            # Cat 看门狗：ARM 控制循环租约 (s)
    ui_lease=.6,                 # Cat 看门狗：ARM 界面租约 (s)
    peer_timeout=.12,            # ARM：多久收不到 Cat 报文视为断开 (s)
    hello_after=.3,
    ack_wait=.04,                # 每条跟随指令等待 ACK (s)
    recovery_window=.070,        # 跟随中重新校时窗口 (s)
    recovery_min_window=.030,
    follower_feedback_stale=.15, # ARM 端看到的从臂反馈（经网络）最大年龄 (s)
    network_slack=0.0,           # 经网络到达的相机预览/采集状态额外容忍 (s)
    control_gap=.1,              # ARM 跟随循环两拍最大间隔 (s)
    control_interval_factor=1.8, # Cat 录制质检：控制间隔上限 = 因子/control_hz
    frames_interval=.002,        # Cat→ARM 从臂反馈 FRAMES 合包间隔 (s)
    miss_budget=0.0,             # 跟随指令迟到/未确认的容忍时长 (s)；0 = 任何一条迟到都停
    # ARM→Cat 的录制样本 TCP 通道是否关 Nagle、标 DSCP EF（wired_cameras.py）。
    # 有线往返不到 1 ms，这两件事看不见，保持原样不动。
    record_channel_priority=False,
    # 图像配不到新鲜控制样本时的硬上限 (s)。0 = 老行为：超过 50 ms 直接中止录制。
    control_sample_hard_age=0.0,
)
WIFI_TIMING = dict(WIRED_TIMING,
    clock_uncertainty=.008,
    command_age=.060,
    peer_lease=.30,
    control_lease=.35,
    ui_lease=.8,
    peer_timeout=.30,
    hello_after=.5,
    ack_wait=.075,               # 必须小于 control_gap，否则一次超时先触发循环延迟
    recovery_window=.200,
    recovery_min_window=.080,
    follower_feedback_stale=.30,
    network_slack=.15,
    control_gap=.15,
    control_interval_factor=6.0, # 120 Hz 下 50 ms
    frames_interval=.004,        # 合包减半空口报文数，最多多 2 ms
    # 空口偶发 60-190 ms 的尖峰（2026-12-11 实测一条 66 ms 就让跟随停了）。单条迟到的指令
    # Cat 直接丢弃（不执行、不锁停），ARM 不等它；距上一条被确认的指令超过这个时长才停。
    # 比 peer_lease 短，链路真断时仍由 Cat 看门狗兜底。
    miss_budget=.25,
    # 2026-12-11：开过一次又关掉了。标成 DSCP EF 会把样本流塞进和跟随指令同一个 WMM 语音
    # 队列，录制一开始，样本（以及它的重传）就直接和跟随指令抢空口：实测 ack_timeout 连着
    # 78/155/235 ms，手臂一卡一卡的。「和控制同级」等于「和控制抢」。
    # 要再标优先级的话，用 AF41(0x88, AC_VI) 这种比尽力而为高、又不碰语音队列的档位，
    # 并且先单独验证关 Nagle（TCP_NODELAY）本身够不够。
    record_channel_priority=False,
    # 超过 50 ms 不再中止录制，照常写帧并把样本年龄记进数据，事后筛选。
    # 0.3 s = 50 ms（录制要求）+ miss_budget 0.25 s（跟随指令的容忍时长）：到这个程度
    # 已经不是「空口丢了一两个包」，而是链路真断了，才真的中止。
    control_sample_hard_age=.3,
)


def timing(name=None):
    """Link timing for a profile name (None = the configured profile)."""
    if name is None:
        try:
            name = current_profile()
        except Exception:
            name = 'ethernet'
    return WIFI_TIMING if name == 'wifi' else WIRED_TIMING


def reduced_bandwidth(name):
    """Profiles whose preview stream must be downscaled and rate limited."""
    return name in ('usb_rndis', 'wifi')


def feedback_max_age(channel):
    """Freshness for CAN frames seen on the ARM. Only the remote follower crosses the link."""
    if channel != 'netcan0':
        return .15
    return timing()['follower_feedback_stale']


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
    if name == 'wifi':
        # sysfs only: this runs every 0.25 s beside the real-time loop, no subprocess.
        if not (net/'phy80211').exists() and not (net/'wireless').exists():
            raise RuntimeError('WiFi 连接要求无线网口：'+cfg['interface'])
        if (net/'operstate').read_text().strip() not in ('up', 'unknown'):
            raise RuntimeError('WiFi 热点网口未启动：'+cfg['interface'])
        if WIFI_ARM_MAC and (net/'address').read_text().strip() != WIFI_ARM_MAC:
            raise RuntimeError('WiFi 网卡身份不符')
        return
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
