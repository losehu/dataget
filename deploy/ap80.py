"""Deployment of the dedicated 5 GHz radio. Never touch the host's other links."""
from pathlib import Path
import re

from . import devices, host_ap80

SERVICE = 'piper-host-ap.service'
UNIT = Path('/etc/systemd/system') / SERVICE
PROGRAM = Path('/usr/local/libexec/piper-ap80')
NM_CONF = Path('/etc/NetworkManager/conf.d/90-piper-host-ap.conf')
# An early installation used an NM activation unit with a hostapd override.
OVERRIDE = UNIT.parent / (SERVICE + '.d') / '80mhz.conf'
STAMP = '# PiPER dedicated 80 MHz AP'
OLD = 'Description=Activate paired PiPER WiFi access point when its adapter is connected'
WIDTH = re.compile(r'^\s*channel (?:149 \(5745|157 \(5785)(?:\.0+)? MHz\), width: 80 MHz, center1: 5775(?:\.0+)? MHz\b', re.M)


def enabled(options):
    return options.get('mode') == 'ap' and options.get('ap80') is True


def _device(name):
    # systemd path escaping for the interface component of the .device unit.
    return 'sys-subsystem-net-devices-' + name.replace('-', r'\x2d') + '.device'


def unit(name, mac, uid):
    from . import wifi
    if not wifi.NAME.fullmatch(name) or not wifi._mac(mac) or uid != wifi._uid('arm', mac):
        raise ValueError('独立热点网卡身份无效')
    device = _device(name)
    return f"""{STAMP}
[Unit]
Description=PiPER dedicated 5 GHz access point on {name}
After=NetworkManager.service {device}
Wants=NetworkManager.service
BindsTo={device}
ConditionPathExists={wifi._path('arm')}
# A flaky USB radio must never exhaust the restart budget and leave the
# collection link down for good. Retry forever, with a short back-off.
StartLimitIntervalSec=0

[Service]
Type=simple
Environment=LC_ALL=C
RuntimeDirectory=piper-host-ap
RuntimeDirectoryMode=0700
UMask=0077
Restart=always
RestartSec=3
TimeoutStartSec=45
ExecStartPre={PROGRAM} prepare {name} {mac} {uid}
ExecStart=/usr/sbin/hostapd /run/piper-host-ap/hostapd.conf
ExecStartPost={PROGRAM} verify {name} {mac} {uid}

[Install]
WantedBy={device}
"""


def _legacy_unit(name, mac, uid):
    """The previous release capped restarts; it is ours and may be upgraded."""
    return unit(name, mac, uid).replace(
        "# A flaky USB radio must never exhaust the restart budget and leave the\n"
        "# collection link down for good. Retry forever, with a short back-off.\n"
        "StartLimitIntervalSec=0\n",
        "StartLimitIntervalSec=180\nStartLimitBurst=4\n").replace(
        "Restart=always\nRestartSec=3", "Restart=on-failure\nRestartSec=4")


def owned(name, mac, uid):
    """The normal NM scan reports a running hostapd radio as unmanaged."""
    if not UNIT.is_file() or UNIT.is_symlink():
        return False
    text = UNIT.read_text()
    if text in (unit(name, mac, uid), _legacy_unit(name, mac, uid)):
        return True
    return (OLD in text.splitlines() and 'uuid=' + uid + ' ' in text
            and 'BindsTo=' + _device(name) in text and OVERRIDE.is_file()
            and not OVERRIDE.is_symlink()
            and 'ExecStart=/usr/sbin/hostapd /run/piper-host-ap/hostapd.conf' in OVERRIDE.read_text().splitlines())


def preflight(port, uid, run):
    name, mac = port['name'], port['mac']
    for path in (UNIT, OVERRIDE, PROGRAM, NM_CONF):
        if path.is_symlink() or (path.exists() and not owned(name, mac, uid)):
            raise RuntimeError('已有其他热点配置，未覆盖 ' + str(path))
    if NM_CONF.exists() and not NM_CONF.read_text().startswith(STAMP + '\n'):
        raise RuntimeError('已有其他 NetworkManager 规则，未覆盖')
    if OVERRIDE.exists() and OLD not in UNIT.read_text().splitlines() and OVERRIDE.read_text() != STAMP + '\n':
        raise RuntimeError('独立热点服务有额外配置，未覆盖')
    info = run('iw','phy',(devices.NET/name/'phy80211').resolve().name,'info')
    for ch in (149, 153, 157, 161):
        match = re.search(r'^\s*\*\s*\d+(?:\.0+)? MHz \[' + str(ch) + r'\]([^\n]*)', info, re.M)
        if not match or re.search('disabled|radar|no IR|passive|dfs|no 80MHz',match[1],re.I):
            raise RuntimeError('网卡或当前区域不允许 149 信道的 80 MHz 热点，可选 2.4 GHz 兼容模式')
    if 'VHT Capabilities' not in info or not re.search(r'^\s*\* AP\s*$',info,re.M):
        raise RuntimeError('无线网卡未声明 5 GHz VHT 热点能力，可选 2.4 GHz 兼容模式')


def files(port, uid):
    name, mac = port['name'], port['mac']
    # Pin only the dedicated physical radio. On boot NM must not race hostapd
    # to use the same card for a saved internet connection.
    conf = f'{STAMP}\n[device-piper-host-ap]\nmatch-device=mac:{mac}\nmanaged=0\n'
    yield NM_CONF, conf, 0o644
    yield PROGRAM, Path(host_ap80.__file__).read_text(), 0o755
    yield UNIT, unit(name,mac,uid), 0o644
    if OVERRIDE.exists():
        yield OVERRIDE, STAMP + '\n', 0o644


def activate(run):
    run('systemctl','daemon-reload')
    run('systemctl','enable',SERVICE)
    run('systemctl','restart',SERVICE,timeout=55)


def verify(role, port, run):
    dev=port['name']
    if role=='arm' and run('systemctl','is-active',SERVICE,check=False)!='active':
        raise RuntimeError('独立热点服务没有运行')
    try:
        info = run('iw','dev',dev,'info',timeout=6)
    except (FileNotFoundError, RuntimeError):
        if role=='cat':
            return False
        raise
    kind = 'AP' if role=='arm' else 'managed'
    if not re.search(r'^\s*type '+kind+r'\s*$', info, re.M) or not WIDTH.search(info):
        if role=='cat':
            return False
        # A deliberate 165/20 site override is usable but never counts
        # as a newly verified 80 MHz pairing.
        if (re.search(r'^\s*type AP\s*$', info, re.M) and
                re.search(r'^\s*channel 165 \(5825(?:\.0+)? MHz\), width: 20 MHz, center1: 5825(?:\.0+)? MHz\b', info, re.M)):
            return False
        raise RuntimeError('未确认 5 GHz 热点信道或带宽，已中止配对')
    return True


def release(state, run):
    """The service is stopped by node.undo. Don't detach a different radio."""
    dev = state['name']
    if devices._read(devices.NET/dev/'address').lower() != state['mac']:
        return
    if not state['present']:
        run('ip','-4','addr','del','192.168.57.1/24','dev',dev,check=False)
    if not state.get('previous_ap80'):
        run('nmcli','device','set',dev,'managed','yes',check=False)
