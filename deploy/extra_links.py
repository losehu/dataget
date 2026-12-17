"""Opt-in additional links for an existing or newly installed wired pair."""
from pathlib import Path
import tempfile
import time

from . import devices, layout, transport, wifi


def _pick(ports, role, mode, selected):
    candidates = [p for p in ports if wifi.usable(role, p, mode) and (not selected or selected == p['name'])]
    if len(candidates) != 1:
        where = 'ARM' if role == 'arm' else 'Cat'
        if mode == 'ap' and role == 'arm' and not candidates:
            raise ValueError('主机热点需要一张空闲且支持 AP 的无线网卡，现有上网连接不变')
        raise ValueError(where + ' 无可用无线网卡或有多张候选，请在无线设置中指定网卡名')
    return candidates[0]


def _radios(session):
    info = session.step('cat', 'wifi-scan')
    if not info['ports'] and info['adapter']:
        from . import wifi_driver
        session.log('准备匹配的 AIC8800D80 无线驱动，首次编译需要几分钟')
        with tempfile.TemporaryDirectory(prefix='piper-radio-') as tmp:
            path = wifi_driver.prepare(Path(tmp))
            session.board.transfer(path.parent, [Path(path.name)])
        session.step('cat', 'wifi-driver')
        for _ in range(15):
            info = session.step('cat', 'wifi-scan')
            if info['ports']:
                break
            time.sleep(1)
    return info['ports']


def configure(session, plan):
    """Bring up and authenticate additional routes before touching control or data paths."""
    opts = session.options
    if session.rebind or plan.get('supplement'):
        return
    if opts.get('add_usb') and devices.profile(plan) == 'ethernet':
        session.log('核对 USB RNDIS 与千兆网线连接同一台 Cat')
        session.step('cat', 'network', management=True)
        session.setup_usb()
        if transport.Board.read_key(devices.USB_IP['cat']) != session.board.host_key:
            raise RuntimeError('USB RNDIS 与管理网线的 Cat 指纹不一致，取消配对')
        plan.update(add_usb=True, rndis=session.rndis)
        session.results.append('USB RNDIS 直连和主机指纹')
    mode = opts.get('wifi_mode')
    if not mode:
        return
    arm = _pick(wifi.scan('arm'), 'arm', mode, opts.get('wifi_arm'))
    cat = _pick(_radios(session), 'cat', mode, opts.get('wifi_cat'))
    session.log('配置 WiFi · ' + arm['name'] + ' ↔ ' + cat['name'] + '，保留现有有线连接')
    active = (mode == 'lan' and opts.get('wifi_reuse') and cat.get('connected')
              and cat.get('ssid') == arm['ssid'] and cat.get('uuid') == wifi._uid('cat',cat['mac'])
              and (not arm.get('bssid') or arm['bssid'] == cat.get('bssid')))
    if active:
        # Reapplying an identical verified pair needs no key lookup or radio reset.
        plan['wifi'] = dict(arm=arm,cat=cat,mode=mode,ssid=arm['ssid'],bssid=arm.get('bssid',''))
    elif mode == 'lan' and opts.get('wifi_reuse'):
        # Only an explicitly selected current network. Derive the WPA2 key on
        # the host. Secrets never enter process arguments, logs or network.json.
        plan['wifi'] = session.step('arm', 'wifi-current', arm=arm, cat=cat)
    else:
        plan['wifi'] = wifi.build(arm, cat, mode=mode, ssid=opts.get('wifi_ssid',''),
                                  psk=opts.get('wifi_password',''))
    if mode == 'ap' and opts.get('wifi_ap80', True) is True:
        plan['wifi']['ap80'] = True
        session.log('使用独立热点 '+plan['wifi']['ssid']+'，5 GHz 149 信道，80 MHz')
    for role in ('arm', 'cat'):
        session.step(role, 'wifi-up', plan={'wifi':plan['wifi']}, active=bool(active))
    # Both system keyfiles have been written. Do not forward the PSK to any
    # later stages (for example to the optional IPC).
    plan['wifi'].pop('psk', None)
    checks = [session.step(role, 'wifi-check', plan={'wifi':plan['wifi']}) for role in ('arm','cat')]
    if transport.Board.read_key(wifi.IP['cat']) != session.board.host_key:
        raise RuntimeError('无线侧不是已配对的 Cat，已取消安装')
    if plan['wifi'].get('ap80'):
        if all(result.get('verified_ap80') is True for result in checks):
            plan['wifi']['verified_ap80'] = True
            session.results.append('两端确认 80 MHz，非录制时归档最高 5 MB/s')
        else:
            session.results.append('主机已开 80 MHz 热点，Cat 未确认 80 MHz，保留 3 MB/s 上限')
    session.results.append('WiFi 直连路由及 Cat 主机指纹')


def radio_scan(role):
    adapter = False
    for path in Path('/sys/bus/usb/devices').glob('*/idVendor'):
        if (devices._read(path).lower() == 'a69c' and
                devices._read(path.parent/'idProduct').lower() in ('5723','8d80')):
            adapter = True
    return dict(ports=wifi.scan(role), adapter=adapter)


def current_network(arm, cat, run):
    # Explicit local administrator action. Restrict to the one active
    # Wi-Fi profile and verify its identity again immediately before use.
    import os
    import subprocess
    live = _pick(wifi.scan('arm'), 'arm', 'lan', arm['name'])
    if live != arm:
        raise RuntimeError('无线连接已发生变化，请重新确认')
    args = ['nmcli', '-e', 'no', '--show-secrets', '-g', '802-11-wireless-security.psk',
            'connection', 'show', 'uuid', live['uuid']]
    result = subprocess.run(args, capture_output=True, timeout=6, env=dict(os.environ, LC_ALL='C'))
    if result.returncode or not result.stdout.strip():
        raise RuntimeError('当前网络没有可用的 WPA2 个人版配对信息，请手动填写 WiFi 密码')
    return wifi.build(live, cat, mode='lan', psk=result.stdout.decode().rstrip('\n'))


def setup(journal, role, plan, run, *, active=False):
    from . import wifi_peer
    state = wifi.preflight(role, plan, run)
    if active:
        if plan['wifi']['mode'] != 'lan' or not state['present']:
            raise RuntimeError('原无线地址尚未就绪，请核对现有配对')
        wifi.verify(role,plan,run)
        wifi_peer.install(journal,role,plan,run)
        return dict(ready=True)
    journal.meta['wifi'] = state
    journal.save()
    if state.get('ap80'):
        from . import node, ap80
        node.backup_units(journal,[ap80.SERVICE])
    for path, content, mode in wifi.files(role, plan):
        journal.write(path, content, mode, (0,0))
    wifi.activate(role, plan, run, journal=journal)
    wifi_peer.install(journal,role,plan,run)
    if role == 'cat' and wifi.ap80.enabled(plan['wifi']):
        from . import radio_setup
        radio_setup.install_cat(journal, run, state['name'], state['mac'], plan['wifi']['bssid'])
    return dict(ready=True)


def update(journal, role, plan, home, owner, run):
    """Upgrade only the running collector, paired routes and helpers. No CAN or UVC setup."""
    from . import node, timesync
    if (plan[role+'_user'] != home.name or plan[role+'_home'] != str(home)
            or len(devices.enabled_links(plan)) < 2):
        raise RuntimeError('扩展链路的设备或目录不匹配')
    primary = devices.profile(plan)
    root = home/(layout.SHARED if role=='arm' else layout.NODE)
    key = node.existing_link(role, home, primary)
    if node.sha(key) != plan['key_digest']:
        raise RuntimeError('配对密钥已变化，拒绝更新')
    old = layout.json_at(root/'network.json')
    if old.get('local_ip') != devices.LINK_IPS[primary][role]:
        raise ValueError('请先切回部署时的有线连接')
    if primary == 'ethernet':
        if old.get('ethernet_mac') != devices.lan_binding(plan,role)['mac']:
            raise RuntimeError('千兆直连网卡已变更')
    elif old.get('rndis_serial') != plan['rndis']['serial']:
        raise RuntimeError('RNDIS 设备已变更')
    net = devices.paired_network(role, plan, old)
    if set(old.get('paired_profiles', ())) - set(net['paired_profiles']):
        raise ValueError('请同时勾选已有链路，避免移除配对')
    # Only code and network bindings are replaced. All camera assignments,
    # tuning, gripper settings, model files, indexes and recordings stay put.
    services = ['piper-cat-node', 'piper-cat-video'] if role == 'cat' else []
    node.backup_units(journal, services)
    node.stop(services)
    for name in layout.DIRS[role]:
        source = layout.ROOT/role/name
        for path in source.glob('*.py'):
            if path.is_symlink() or not layout.runtime_source(Path(path.name)):
                continue
            text = layout.render(path.read_text(), plan)
            compile(text, str(path), 'exec')
            target = home/name/path.name
            if not target.exists() or target.read_text() != text:
                mode = 0o755 if path.name in ('live_archive.py','archive_serve.py') else 0o644
                journal.write(target,text,mode,owner)
    journal.write(root/'network.json', net, 0o600, owner)
    if role == 'arm':
        for name in ('piper-cat-storage-launch', 'piper-cat-storage-transport'):
            path = '/usr/local/sbin/'+name
            journal.write(path, layout.render((layout.ROOT/'arm/system-config'/path[1:]).read_text(),plan),0o755,(0,0))
        journal.write('/etc/sudoers.d/piper-storage',layout.storage_sudo(plan),0o440,(0,0))
        run('visudo','-cf','/etc/sudoers.d/piper-storage')
        for path, value, mode in layout.assistant(home, plan):
            journal.write(path, value, mode, owner)
    else:
        auth = home/'.ssh/authorized_keys'
        journal.write(auth,layout.authorized(auth.read_text(),plan),0o600,owner)
    units = timesync.units(role)
    saved = ([timesync.CLIENT_UNIT] if role == 'cat' else []) + units
    node.backup_units(journal, saved)
    node.stop(saved)
    for path, value, mode in timesync.files(role, plan, link=key):
        journal.write(path,value,mode,(0,0))
    run('systemctl','daemon-reload')
    for unit in services + units:
        run('systemctl','restart',unit,timeout=100)
    journal.finish('applied')
    return dict(warnings=[])
