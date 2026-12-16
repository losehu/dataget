"""Wireless deployment, using a fake radio and a command recorder only."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deploy import devices, transaction, wifi


ARM = dict(name='wlxabcdef', mac='02:11:22:33:44:55', managed=True, connected=False, ap=True,
           uuid='', ssid='', bssid='')
CAT = dict(ARM, name='wlan0', mac='02:11:22:33:44:66', ap=False)
UPLINK = dict(ARM, connected=True, ssid='采集:办公室', bssid='02:33:44:55:66:77',
              uuid='12345678-beef-91ac-8160-0123456789ab', ap=False)
SECRET = 'TestOnly! 97a/+;'  # synthetic passphrase, never placed in command arguments


class Wireless(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.replace(devices, 'NET', self.root/'net')
        self.replace(devices, 'NM', str(self.root/'nm'))
        self.replace(wifi, 'MACHINE_ID', self.root/'machine-id')
        self.replace(wifi.ap80, 'UNIT', self.root/'piper-host-ap.service')
        self.replace(wifi, 'DISPATCHER', str(self.root/'nm/92-piper-wifi'))
        self.arm = dict(ARM)
        self.cat = dict(CAT)
        for dev in (ARM, CAT):
            net = devices.NET/dev['name']
            (net/'device').mkdir(parents=True)
            (net/'phy80211').symlink_to(net.parent/('phy-' + dev['name']))
            (net/'phy80211').resolve().mkdir()
            (net/'type').write_text('1\n')
            (net/'address').write_text(dev['mac']+'\n')
        self.routes = {'-4': [dict(dst='default', dev='eth0')], '-6': []}
        self.calls = []
        self.ips = []
        self.current = ''
        self.role = 'arm'
        self.leg = self.arm
        self.plan = dict(wifi=wifi.build(self.arm, self.cat))
        self.real_scan = wifi.scan
        self.scan = self.replace(wifi, 'scan', side_effect=lambda role: [self.leg])

    def replace(self, obj, name, *args, **kw):
        p = patch.object(obj, name, *args, **kw)
        self.addCleanup(p.stop)
        return p.start()

    def command(self, *args, **kw):
        self.calls.append(args)
        if args[:3] == ('ip', '-j', 'addr'):
            return json.dumps([{'addr_info': self.ips}])
        if args[:4] == ('ip', '-j', '-4', 'route') and args[4] == 'get':
            return json.dumps([dict(dev=self.leg['name'], prefsrc=wifi.IP[self.role])])
        if args[:2] == ('ip', '-j'):
            return json.dumps(self.routes[args[2]])
        if args[:3] == ('ip', '-4', 'address'):
            self.ips = ([dict(family='inet',local=wifi.IP[self.role],prefixlen=24)]
                        if args[3] == 'add' else [])
            return ''
        if args[:3] == ('nmcli', '-g', 'connection.uuid'):
            return args[-1]
        if args[:3] == ('nmcli', '-g', 'GENERAL.CON-UUID'):
            return self.current
        if args[:2] == ('nmcli', '-w'):
            self.current = args[6] if args[4] == 'up' else ''
            return ''
        if args[:2] == ('nmcli', 'connection'):
            return ''
        raise AssertionError(args)

    def prepare(self):
        state = wifi.preflight(self.role, self.plan, self.command)
        for path, text, mode in wifi.files(self.role, self.plan):
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
            p.chmod(mode)
        return state

    def lan(self):
        self.arm = self.leg = dict(UPLINK)
        self.plan = dict(wifi=wifi.build(self.arm, self.cat, mode='lan', psk=SECRET))
        self.current = UPLINK['uuid']
        self.routes['-4'] = [dict(dst='default', dev=UPLINK['name'])]
        self.ips = [dict(family='inet',local='192.0.2.35',prefixlen=24)]

    def test_scan_physical_cards_only_never_rescan(self):
        def read(*cmd):
            self.assertNotIn('--show-secrets', cmd)
            if 'device' in cmd and 'show' in cmd:
                if cmd[-1] == UPLINK['name']:
                    return ('GENERAL.STATE:100 (connected)\nGENERAL.CON-UUID:' + UPLINK['uuid']
                            + '\nWIFI-PROPERTIES.AP:yes')
                return 'GENERAL.STATE:30 (disconnected)\nGENERAL.CON-UUID:--\nWIFI-PROPERTIES.AP:no'
            if cmd[0] == 'ethtool':
                return 'Permanent address: '+CAT['mac']
            if 'wifi' in cmd:
                self.assertEqual(cmd[-2:], ('--rescan', 'no'))
                return '*:' + UPLINK['bssid'].upper() + ':' + UPLINK['ssid']
            return UPLINK['ssid']

        self.replace(wifi, '_read', side_effect=read)
        (devices.NET/'eth0/device').mkdir(parents=True)
        (devices.NET/'eth0/type').write_text('1')
        (devices.NET/CAT['name']/'address').write_text('02:ab:cd:ef:12:34')
        results = {port['name']:port for port in self.real_scan('arm')}
        self.assertEqual(set(results), {ARM['name'], CAT['name']})
        self.assertEqual(results[ARM['name']]['bssid'], UPLINK['bssid'])
        self.assertEqual(results[ARM['name']]['ssid'], UPLINK['ssid'])
        self.assertEqual(results[CAT['name']]['mac'], CAT['mac'])
        self.assertTrue(results[ARM['name']]['ap'])
        self.assertFalse(results[CAT['name']]['ap'])

    def test_hotspot_name_follows_host_across_radios_and_modes(self):
        wifi.MACHINE_ID.write_text('0123456789ABCDEF' * 2 + '\n')
        first = wifi.build(ARM, CAT)
        self.assertEqual(first['ssid'], 'PiPER-717b1f74c483')
        other = dict(UPLINK, ap=True, mac='02:11:22:33:44:77')
        again = wifi.build(other, CAT, mode='concurrent')
        self.assertEqual(first['ssid'], again['ssid'])
        self.assertNotEqual(first['psk'], again['psk'])
        wifi.MACHINE_ID.write_text('c' * 32)
        self.assertNotEqual(first['ssid'], wifi.build(ARM, CAT)['ssid'])

    def test_hotspot_name_falls_back_to_radio_without_valid_machine_id(self):
        self.assertEqual(self.plan['wifi']['ssid'], 'PiPER-d77b2ee862b1')
        for invalid in (b'', b'uninitialized\n', b'0' * 32, b'F' * 31, b'\xff'):
            with self.subTest(invalid=invalid):
                wifi.MACHINE_ID.write_bytes(invalid)
                self.assertEqual(wifi.default_ssid(ARM), self.plan['wifi']['ssid'])
        self.assertNotEqual(wifi.default_ssid(ARM), wifi.default_ssid(dict(ARM, mac=CAT['mac'])))

    def test_custom_and_existing_ssids_bypass_default(self):
        self.replace(wifi, 'default_ssid', side_effect=AssertionError)
        self.assertEqual(wifi.build(ARM, CAT, ssid='PiPER-lab')['ssid'], 'PiPER-lab')
        self.assertEqual(wifi.build(UPLINK, CAT, mode='lan', psk=SECRET)['ssid'], UPLINK['ssid'])

    def test_dedicated_ap_has_matching_secret_and_static_ip(self):
        opts = self.plan['wifi']
        self.assertNotEqual(opts['psk'], wifi.build(ARM,CAT)['psk'])
        for role in ('arm', 'cat'):
            path, text, mode = next(wifi.files(role, self.plan))
            self.assertEqual(mode, 0o600)
            self.assertIn('psk='+opts['psk']+'\n',text)
            self.assertIn('ssid='+opts['ssid']+'\n',text)
            self.assertIn('address1='+wifi.IP[role]+'/24\n',text)
            self.assertIn('never-default=true',text)
            self.assertNotIn('method=shared',text)
            self.assertNotIn('gateway=',text)
            self.assertIn('mode=ap' if role == 'arm' else 'mode=infrastructure',text)
            if role == 'cat':
                self.assertIn('bssid='+ARM['mac'],text)

    def test_no_ethtool_permanent_mac_and_no_claiming_unidentified_live_connections(self):
        (devices.NET/CAT['name']/'address').write_text('02:aa:bb:cc:dd:ee')

        def read(*cmd):
            if cmd[0] == 'ethtool':
                return ''
            if cmd[0] == 'ip':
                return json.dumps([{'permaddr': CAT['mac']}])
            state = '100 (connected)' if cmd[-1] == UPLINK['name'] else '30 (disconnected)'
            return f'GENERAL.STATE:{state}\nGENERAL.CON-UUID:--\nWIFI-PROPERTIES.AP:yes'

        self.replace(wifi, '_read', side_effect=read)
        results = {port['name']: port for port in self.real_scan('cat')}
        self.assertEqual(results[CAT['name']]['mac'], CAT['mac'])
        self.assertFalse(wifi.usable('arm', results[UPLINK['name']], 'ap'))
        self.assertFalse(wifi.usable('arm', results[UPLINK['name']], 'lan'))

    def test_older_iproute_uses_nm_permanent_mac_or_rejects_random_address(self):
        dev = CAT['name']
        path = '/org/freedesktop/NetworkManager/Devices/12'
        temporary = '02:aa:bb:cc:dd:ee'
        (devices.NET/dev/'addr_assign_type').write_text('3')
        read = self.replace(wifi, '_read', side_effect=['', '[{}]', 's "' + CAT['mac'].upper() + '"'])
        self.assertEqual(wifi._permanent(dev, path, temporary), CAT['mac'])
        self.assertEqual(read.call_args.args[-1], 'PermHwAddress')
        read.side_effect = ['', '[{}]', 's ""']
        self.assertEqual(wifi._permanent(dev, path, temporary), '')

    def test_no_invalid_or_active_or_unmanaged_radio(self):
        for bad in (dict(managed=False), dict(name='wlan0\nx'), dict(mac=CAT['mac']),
                    dict(mac='ff:00:00:00:00:00'), dict(connected=True), dict(ap=False)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wifi.build(dict(ARM, **bad), CAT)
        for key in ('123', 'test\nsecret', 'a'*65):
            with self.assertRaises(ValueError):
                wifi.build(UPLINK, CAT, mode='lan', psk=key)
        with self.assertRaises(ValueError):
            wifi.build(UPLINK, CAT, mode='lan', ssid='Other', psk=SECRET)
        with self.assertRaises(ValueError):
            wifi.build(ARM, dict(CAT, connected=True))
        with self.assertRaises(ValueError):
            wifi.build(ARM, CAT, ssid='a\n[ipv4]')

    def test_conflicting_addresses_and_routes(self):
        for route in (dict(dst='default',dev=ARM['name']),
                      dict(dst='default',nexthops=[dict(dev=ARM['name'])]),
                      dict(dst='192.168.57.0/24', dev='tun0'),
                      dict(dst='192.168.0.0/16', dev='eth1')):
            self.routes['-4'] = [route]
            with self.subTest(route=route), self.assertRaises(RuntimeError):
                self.prepare()
        self.routes['-4'] = []
        self.ips = [dict(family='inet', local='10.0.0.5',prefixlen=24)]
        with self.assertRaises(RuntimeError):
            self.prepare()
        self.lan()
        self.ips.append(dict(family='inet',local=wifi.IP['arm'],prefixlen=24))
        with self.assertRaises(RuntimeError):
            self.prepare()

    def test_duplicate_or_changed_card_and_unexpected_hotspot(self):
        self.scan.side_effect = lambda role: [self.arm, self.arm]
        with self.assertRaises(RuntimeError):
            self.prepare()
        self.lan()
        for changed in (dict(bssid='02:ab:cd:12:34:56'),dict(ssid='Other'),dict(mac=CAT['mac'])):
            self.scan.side_effect = lambda role: [dict(self.arm, **changed)]
            with self.subTest(changed=changed), self.assertRaises(RuntimeError):
                self.prepare()

    def test_lan_dispatcher_and_secondary_address_preserve_uplink(self):
        self.lan()
        state = self.prepare()
        script = Path(wifi.DISPATCHER).read_text()
        compile(script,'dispatcher','exec')
        self.assertIn(UPLINK['uuid'],script)
        self.assertIn(UPLINK['mac'],script)
        station = next(wifi.files('cat', self.plan))[1]
        self.assertIn('bssid='+UPLINK['bssid'],station)
        self.assertNotIn(SECRET,station)
        wifi.activate('arm',self.plan,self.command)
        wifi.deactivate('arm',self.plan,self.command,state)
        wifi.restore('arm',state,self.command)
        self.assertEqual([c[3] for c in self.calls if c[:3]==('ip','-4','address')],['add','del'])
        self.assertFalse(any(c[0] == 'nmcli' and c[1] != '-g' for c in self.calls))
        for value in (self.calls,state,script):
            self.assertNotIn(self.plan['wifi']['psk'],str(value))
            self.assertNotIn(SECRET,str(value))

    def test_existing_secondary_address_left_on_rollback(self):
        self.lan()
        self.prepare()
        self.ips.append(dict(family='inet',local=wifi.IP['arm'],prefixlen=24))
        self.routes['-4'].append(dict(dst='192.168.57.0/24',dev=ARM['name']))
        state = self.prepare()
        wifi.activate('arm',self.plan,self.command)
        wifi.deactivate('arm',self.plan,self.command,state)
        self.assertFalse(any(c[:3] == ('ip','-4','address') for c in self.calls))

    def test_dedicated_hotspot_migrates_only_old_overlay_and_rolls_back(self):
        self.replace(transaction.os,'fchown')
        self.lan()
        self.prepare()
        old = Path(wifi.DISPATCHER).read_bytes()
        self.arm = self.leg = dict(ARM, name='wlan5', mac='02:11:22:33:44:99')
        self.plan = dict(wifi=wifi.build(self.arm,self.cat))
        newdev = devices.NET/self.arm['name']
        newdev.mkdir()
        (newdev/'address').write_text(self.arm['mac'])
        self.current = ''
        self.ips = []
        overlay = [dict(family='inet',local='192.0.2.35',prefixlen=24),
                   dict(family='inet',local=wifi.IP['arm'],prefixlen=24)]
        routes = self.routes['-4']
        routes.append(dict(dst='192.168.57.0/24',dev=UPLINK['name']))

        def run(*args,**kw):
            if args[-1] != UPLINK['name']:
                return self.command(*args,**kw)
            if args[:3] == ('nmcli','-g','GENERAL.CON-UUID'):
                return UPLINK['uuid']
            if args[:3] == ('ip','-j','addr'):
                return json.dumps([dict(addr_info=overlay)])
            if args[:3] == ('ip','-4','address'):
                self.assertEqual(args[4], '192.168.57.1/24')
                if args[3] == 'del':
                    overlay.pop()
                    routes.pop()
                else:
                    overlay.append(dict(family='inet',local=wifi.IP['arm'],prefixlen=24))
                return ''
            raise AssertionError(args)

        j = transaction.Journal('20261216-120000-abcd1234',self.root/'journal',create=True)
        j.meta['wifi'] = wifi.preflight('arm', self.plan, run)
        for path, text, mode in wifi.files('arm', self.plan):
            j.write(path, text, mode)
        with self.assertRaisesRegex(RuntimeError,'备份'):
            wifi.activate('arm',self.plan,run)
        self.assertEqual(Path(wifi.DISPATCHER).read_bytes(),old)
        wifi.activate('arm',self.plan,run,journal=j)
        self.assertFalse(Path(wifi.DISPATCHER).exists())
        self.assertEqual([a['local'] for a in overlay],['192.0.2.35'])
        self.assertEqual(routes,[dict(dst='default',dev=UPLINK['name'])])
        wifi.deactivate('arm',j.meta,run)
        j.restore()
        wifi.restore('arm',j.meta['wifi'],run)
        self.assertEqual(Path(wifi.DISPATCHER).read_bytes(),old)
        self.assertEqual([a['local'] for a in overlay],['192.0.2.35',wifi.IP['arm']])
        self.assertFalse(wifi._path('arm').exists())

    def test_hotspot_migration_does_not_claim_foreign_script_or_same_adapter(self):
        self.lan()
        self.prepare()
        self.arm = self.leg = dict(ARM)
        self.plan = dict(wifi=wifi.build(self.arm,self.cat))
        with self.assertRaisesRegex(RuntimeError,'另一张'):
            wifi.preflight('arm',self.plan,self.command)
        with Path(wifi.DISPATCHER).open('a') as f:
            f.write('# custom\n')
        with self.assertRaisesRegex(RuntimeError,'已被修改'):
            wifi.preflight('arm',self.plan,self.command)

    def test_activation_rollback_and_no_secret_in_command(self):
        for self.role,self.leg in (('cat',self.cat),('arm',self.arm)):
            state = self.prepare()
            wifi.activate(self.role,self.plan,self.command)
            self.assertEqual(self.current,state['uuid'])
            wifi.deactivate(self.role,{'wifi':state},self.command)
            self.assertEqual(self.current,'')
            self.assertNotIn(self.plan['wifi']['psk'], str(self.calls))
            self.assertNotIn(self.plan['wifi']['psk'], str(state))
            self.current = UPLINK['uuid']
            wifi.deactivate(self.role, self.plan, self.command, state)
            self.assertEqual(self.current,UPLINK['uuid'])
            self.current = ''


if __name__ == '__main__':
    unittest.main()
