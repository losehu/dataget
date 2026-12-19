"""Install USB mode recovery before the ARM dedicated-hotspot interface scan."""
from pathlib import Path
import time

from . import arm_radio, cat_wifi_boot, deps, wifi


SERVICE = 'piper-aic-radio.service'
UNIT = Path('/etc/systemd/system') / SERVICE
PROGRAM = Path('/usr/local/libexec/piper-aic-radio')
RULE = Path('/etc/udev/rules.d/80-ugreen-aic8800d80.rules')
STAMP = '# PiPER ARM AIC8800D80'
LEGACY = ('ACTION=="add", SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", '
          'ATTR{idVendor}=="a69c", ATTR{idProduct}=="5723", '
          'RUN+="/usr/sbin/usb_modeswitch -KQ -v 0xa69c -p 0x5723 -b $attr{busnum} -g $attr{devnum}"')

# Never wait for block devices inside a udev worker. The initial USB device
# disappears during a successful switch, so the service must outlive it.
RULE_TEXT = f"""{STAMP}
ACTION=="add", SUBSYSTEM=="block", ATTRS{{idVendor}}=="a69c", ATTRS{{idProduct}}=="5723", ENV{{UDISKS_IGNORE}}="1"
ACTION=="add", SUBSYSTEM=="usb", ENV{{DEVTYPE}}=="usb_device", ATTR{{idVendor}}=="a69c", ATTR{{idProduct}}=="5723", TAG+="systemd", ENV{{SYSTEMD_WANTS}}+="{SERVICE}"
"""
UNIT_TEXT = f"""{STAMP}
[Unit]
Description=Prepare PiPER USB WiFi adapter on boot and hotplug
After=systemd-udev-trigger.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I -B -u {PROGRAM}
TimeoutStartSec=120

[Install]
WantedBy=multi-user.target
"""


def target(selected):
    devices = arm_radio.candidates()
    if not devices:
        return None
    if selected and (arm_radio.NET/selected).exists():
        if not any(arm_radio.interface(p) == selected for p, _ in devices):
            return None  # The operator chose a different adapter.
    if len(devices) != 1:
        raise RuntimeError('请只连接一张需要配置的 AIC8800D80 无线网卡')
    return devices[0][0]


def install(journal, run, port):
    from . import node
    files = [(PROGRAM, STAMP + '\n' + Path(arm_radio.__file__).read_text(), 0o755),
             (UNIT, UNIT_TEXT, 0o644), (RULE, RULE_TEXT, 0o644)]
    for p, _, _ in files:
        if p.is_symlink() or (p.exists() and not p.is_file()):
            raise RuntimeError('无线初始化文件路径异常 ' + str(p))
        if p.exists() and not p.read_text().startswith(STAMP + '\n'):
            if p != RULE or p.read_text().strip() != LEGACY:
                raise RuntimeError('已有其他无线初始化配置，未覆盖 ' + str(p))
    for module in ('aic_load_fw', 'aic8800_fdrv'):
        if not run('modinfo', '-F', 'filename', module, check=False):
            raise RuntimeError('当前主机内核缺少 ' + module + '，请安装匹配并签名的网卡驱动')
    if not arm_radio.state(port):
        raise RuntimeError('初始化前无线网卡已移除')
    node.backup_units(journal, [SERVICE])
    for p, content, mode in files:
        journal.write(p, content, mode, (0, 0))
    run('systemctl', 'daemon-reload')
    run('udevadm', 'control', '--reload-rules')
    run('systemctl', 'enable', SERVICE)
    # Reloading udev alone does not replay an already connected adapter.
    try:
        run('systemctl', 'start', SERVICE, timeout=126)
    except RuntimeError as exc:
        raise RuntimeError('主机无线网卡初始化失败，请查看 journalctl -u ' + SERVICE) from exc
    for _ in range(24):
        if arm_radio.state(port) == arm_radio.RADIO:
            name = arm_radio.interface(port)
            if name and any(p['name'] == name and wifi.usable('arm', p, 'ap') for p in wifi.scan('arm')):
                return name
        time.sleep(.25)
    raise RuntimeError('已等待主机无线网卡，未找到可用于独立热点的接口，请核对网卡和网络占用')


def prepare(journal, run, offline_dir, selected=''):
    if selected and not wifi.NAME.fullmatch(selected):
        raise ValueError('无效的主机无线网卡名')
    port = target(selected)
    deps.ensure_ap80(offline_dir, aic=port is not None)
    if port is not None:
        return install(journal, run, port)


CAT_SERVICE = 'piper-cat-wifi-boot.service'
CAT_UNIT = Path('/etc/systemd/system') / CAT_SERVICE
CAT_PROGRAM = Path('/usr/local/libexec/piper-cat-wifi-boot')
CAT_STAMP = '# PiPER Cat paired USB WiFi boot check'


def cat_unit(dev, mac, bssid):
    if not wifi.NAME.fullmatch(dev) or not wifi._mac(mac) or not wifi._mac(bssid):
        raise ValueError('板端配对网卡或热点地址无效')
    # Let wired capture and the other boot services start independently.
    return f"""{CAT_STAMP}
[Unit]
Description=Check and keep the paired PiPER USB radio and hotspot on LubanCat
After=NetworkManager.service
Wants=NetworkManager.service
ConditionPathExists=/etc/NetworkManager/system-connections/piper-wifi-cat.nmconnection

[Service]
Type=exec
ExecStart=/usr/bin/python3 -I -B -u {CAT_PROGRAM} {dev} {mac} {bssid}
NoNewPrivileges=yes
TimeoutStopSec=8
# The keeper stays resident to recover a wedged radio after boot.
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def install_cat(journal, run, dev, mac, bssid):
    from . import node
    unit = cat_unit(dev, mac, bssid)
    ports = cat_wifi_boot.radios()
    net = cat_wifi_boot.NET/dev
    if len(ports) != 1 or not (net/'device').resolve().is_relative_to(ports[0].resolve()):
        return False
    if (net/'address').read_text().strip().lower() != mac:
        raise RuntimeError('板端网卡身份已变化')
    for path in (CAT_UNIT, CAT_PROGRAM):
        if path.is_symlink() or (path.exists() and (
                not path.is_file() or not path.read_text().startswith(CAT_STAMP + '\n'))):
            raise RuntimeError('已有其他无线启动文件，未覆盖 ' + str(path))
    node.backup_units(journal, [CAT_SERVICE])
    journal.write(CAT_PROGRAM, CAT_STAMP + '\n' + Path(cat_wifi_boot.__file__).read_text(), 0o755, (0,0))
    journal.write(CAT_UNIT, unit, 0o644, (0,0))
    run('systemctl', 'daemon-reload')
    run('systemctl', 'enable', CAT_SERVICE)
    return True
