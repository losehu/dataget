"""Pre-launch channel configuration for the paired PiPER hostapd radio."""
import os
import re
import subprocess
import tempfile
from pathlib import Path

PAIRS = ((36,40),(44,48),(149,153),(157,161))
CHANNELS = sum(PAIRS, ())
PENDING = Path('/run/piper-ap-channel-pending')
IW = '/usr/sbin/iw'
NARROW_CHANNELS = ('149', '157', '165')


def allowed(info):
    ok = set()
    for ch, flags in re.findall(r'MHz \[(\d+)\]([^\n]*)', info):
        if not re.search(r'disabled|no ir|passive|radar|no ht40|no 40mhz', flags, re.I):
            ok.add(int(ch))
    return [pair for pair in PAIRS if set(pair) <= ok]


def occupancy(scan):
    scores = dict.fromkeys(CHANNELS, 0.)
    seen = 0
    for block in re.split(r'(?m)^BSS ', scan)[1:]:
        freq = re.search(r'(?m)^\s*freq:\s*(\d+)',block)
        signal = re.search(r'(?m)^\s*signal:\s*(-?\d+(?:\.\d+)?)\s*dBm',block)
        if not freq or not signal:
            continue
        ch = (int(freq[1])-5000)//5
        if ch not in scores:
            continue
        seen += 1
        used = {ch}
        if 'secondary channel offset: above' in block:
            used.add(ch+4)
        if 'secondary channel offset: below' in block:
            used.add(ch-4)
        if re.search(r'channel width:\s*[12]\s*\(|channel width:.*80 MHz',block):
            used.update(CHANNELS[:4] if ch < 100 else CHANNELS[4:])
        # Strong, wide nearby APs weigh more than several distant beacons.
        weight = 10 ** ((min(-20.,float(signal[1]))+80)/20)
        for c in used & scores.keys():
            scores[c] += weight
    return scores if seen else None


def choose(info, scans):
    pairs = allowed(info)
    values = [s for s in map(occupancy, scans) if s is not None]
    if not pairs or not values:
        return None
    scores = {c:max(v[c] for v in values) for c in CHANNELS}
    print('PiPER relative interference', {c:round(v,2) for c,v in scores.items()})
    return min(pairs,key=lambda p:(sum(scores[c] for c in p),scores[p[0]]))


def scan_radio(iface):
    def call(*args, timeout=2):
        return subprocess.run(args,check=True,capture_output=True,text=True,
                              errors='replace',timeout=timeout).stdout
    info = call(IW,'dev',iface,'info')
    phy = re.search(r'wiphy (\d+)', info)
    if phy and 'type AP' in info:
        # Only invoked after systemd stopped hostapd and brought the NIC down.
        call(IW,'dev',iface,'set','type','managed')
        info = call(IW,'dev',iface,'info')
    if not phy or not re.search(r'\btype managed\b',info):
        return None
    bands = call(IW,'phy','phy'+phy[1],'info')
    freqs = [str(5000+5*c) for p in allowed(bands) for c in p]
    if not freqs:
        return None
    ip = '/usr/sbin/ip'
    call(ip,'link','set',iface,'up')
    try:
        scans = [call(IW,'dev',iface,'scan','freq',*freqs,'passive',timeout=4) for _ in range(2)]
        return choose(bands, scans)
    finally:
        call(ip,'link','set',iface,'down')


def update_config(dest, replacements):
    config = dest.read_text()
    for key, value in replacements.items():
        config, count = re.subn(rf'(?m)^{key}=.*$', f'{key}={value}', config)
        if count != 1:
            raise ValueError('unexpected AP template field: ' + key)
    fd, tmp = tempfile.mkstemp(dir=dest.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(config)
        Path(tmp).replace(dest)
    finally:
        Path(tmp).unlink(missing_ok=True)


def configure_fixed(dest):
    width = os.environ.get('PIPER_AP_WIDTH')
    if width is None:
        return False
    channel = os.environ.get('PIPER_AP_CHANNEL', '149')
    if width != '20' or channel not in NARROW_CHANNELS:
        raise ValueError('invalid fixed WiFi channel or width')
    update_config(dest, {'channel': channel, 'ht_capab': '[SHORT-GI-20]',
                         'vht_oper_chwidth': 0, 'vht_oper_centr_freq_seg0_idx': channel})
    return True


def configure(dest, iface):
    # A failed hostapd start leaves this marker outside RuntimeDirectory.
    if PENDING.exists():
        print('PiPER previous AP start failed, retaining original 80 MHz profile')
        return
    try:
        pair = scan_radio(iface)
    except (OSError, subprocess.SubprocessError) as exc:
        print('PiPER scan failed:',type(exc).__name__)
        pair = None
    if not pair:
        print('PiPER scan unavailable or empty, retaining original 80 MHz profile')
        return
    channel = pair[0]
    update_config(dest, {'channel': channel, 'vht_oper_chwidth': 0,
                         'vht_oper_centr_freq_seg0_idx': channel + 2})
    PENDING.touch(mode=0o600)
    print('PiPER app selection',pair,'40 MHz')


def matches(config, info):
    primary = int(re.search(r'(?m)^channel=(\d+)$', config)[1])
    wide = 'vht_oper_chwidth=1\n' in config
    narrow = re.search(r'(?m)^ht_capab=\[SHORT-GI-20\]$', config)
    if narrow:
        if (wide or str(primary) not in NARROW_CHANNELS
                or not re.search(rf'(?m)^vht_oper_centr_freq_seg0_idx={primary}$', config)):
            return False
        channels, width, center = (primary,), 20, 5000 + 5 * primary
    else:
        if (primary, primary + 4) not in PAIRS or (wide and primary != 36):
            return False
        channels = (primary, primary + 4)
        width = 80 if wide else 40
        center = 5210 if wide else 5000 + 5 * (primary + 2)
    return 'type AP' in info and any(re.search(
        rf'(?m)^\s*channel {c} \({5000+5*c}(?:\.0+)? MHz\), width: {width} MHz, center1: {center}(?:\.0+)? MHz\b',info)
        for c in channels)
