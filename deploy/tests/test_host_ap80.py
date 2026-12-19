"""Exercise the standalone helper with temporary files and a simulated Linux radio."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deploy import host_ap80 as ap, wifi


NAME, MAC = 'wlx001122334455', '00:11:22:33:44:55'
UID = wifi._uid('arm', MAC)
ARGS = (NAME, MAC, UID)
OTHER = '02:11:22:33:44:66'
KEY = 'af' * 32
INFO = 'Interface ' + NAME + '\n\ttype AP\n\tchannel 149 (5745 MHz), width: 80 MHz, center1: 5775 MHz'


class HostAP80(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        for obj, field, value in (
                (ap, 'NET', root/'net'), (ap, 'PROFILE', root/'profile'),
                (ap, 'CONFIG', root/'run/hostapd.conf'), (ap, 'ROOT_UID', os.getuid()),
                (ap, 'run', self.run_fake), (ap.time, 'sleep', lambda _: None)):
            p = patch.object(obj, field, value)
            p.start()
            self.addCleanup(p.stop)
        ap.CONFIG.parent.mkdir(mode=0o700)
        (ap.NET/NAME/'phy80211').mkdir(parents=True)
        (ap.NET/NAME/'address').write_text(MAC)
        self.make_profile()
        self.radio = dict(ifname=NAME, address=MAC, ifindex=11)
        self.states = ['10 (unmanaged)']
        self.current = '--'
        self.addresses = [dict(family='inet6', scope='link', local='fe80::3', prefixlen=64)]
        self.routes = {'-4': [dict(dev='eth0', dst='default')], '-6': []}
        self.lookup = dict(dev=NAME, prefsrc=ap.LOCAL, dst=ap.PEER)
        self.network = []
        self.writes = []
        self.iw = INFO

    def make_profile(self, ssid='PiPER-unit'):
        text = wifi._keyfile('arm', dict(ssid=ssid, psk=KEY, mode='ap', ap80=True),
                             dict(name=NAME, mac=MAC))
        text = text.replace('band=bg\nchannel=6', 'band=a\nchannel=149')
        ap.PROFILE.write_text(text)
        ap.PROFILE.chmod(0o600)

    def run_fake(self, *args, **kw):
        self.assertNotIn(KEY, str(args))
        if args[:2] == (ap.NMCLI, '-t'):
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            return f'GENERAL.STATE:{state}\nGENERAL.CON-UUID:{self.current}'
        if args[:3] == (ap.NMCLI, 'device', 'set'):
            self.writes.append(args)
            return ''
        if args[:3] == (ap.IP, '-j', 'link'):
            return json.dumps([self.radio])
        if args[:3] == (ap.IP, '-j', 'addr'):
            return json.dumps([{'addr_info': self.addresses}])
        if args[:2] == (ap.IP, '-j') and 'table' in args:
            return json.dumps(self.routes[args[2]])
        if args[:2] == (ap.IP, '-j') and 'exact' in args:
            return json.dumps(self.network)
        if args[:2] == (ap.IP, '-j') and 'get' in args:
            return json.dumps([self.lookup])
        if args[0] == ap.IP and '-j' not in args:
            self.writes.append(args)
            return ''
        if args == (ap.IW, 'dev', NAME, 'info'):
            return self.iw
        self.fail(args)

    def test_separate_primary_channel_and_narrow_channel(self):
        for ch, width, center in [(157, 80, 5775), (165, 20, 5825)]:
            with patch.dict(os.environ, PIPER_AP_CHANNEL=str(ch)):
                ap.render(NAME, '4142', KEY)
                config = ap.CONFIG.read_text().splitlines()
                self.assertIn(f'channel={ch}', config)
                self.assertIn(f'vht_oper_chwidth={int(width==80)}', config)
                self.assertIn(f'vht_oper_centr_freq_seg0_idx={(center-5000)//5}', config)
                self.iw = INFO.split('channel')[0]+f'channel {ch} ({5000+ch*5} MHz), width: {width} MHz, center1: {center} MHz'
                self.states = ['10 (unmanaged)']
                ap.verify(*ARGS)
        with patch.dict(os.environ, PIPER_AP_CHANNEL='1'), self.assertRaises(RuntimeError):
            ap.radio_plan()

    def test_regulatory_domain_and_no_idle_kick(self):
        ap.render(NAME, '4142', KEY)
        config = ap.CONFIG.read_text().splitlines()
        for line in ('country_code=CN', 'ieee80211d=1', 'disassoc_low_ack=0',
                     'ap_max_inactivity=3600', 'skip_inactivity_poll=1'):
            self.assertIn(line, config)
        with patch.dict(os.environ, PIPER_AP_COUNTRY='de'):
            ap.render(NAME, '4142', KEY)
            self.assertIn('country_code=DE', ap.CONFIG.read_text().splitlines())
        for bad in ('00', 'CHN', '1A'):
            with patch.dict(os.environ, PIPER_AP_COUNTRY=bad), self.assertRaises(RuntimeError):
                ap.render(NAME, '4142', KEY)

    def test_delayed_nm_and_restart_with_existing_address(self):
        self.states = ['', '20 (unavailable)', '30 (disconnected)', '10 (unmanaged)']
        self.addresses.append(dict(family='inet', prefixlen=24, local=ap.LOCAL))
        self.routes['-4'].append(dict(dst=ap.LOCAL, dev=NAME, table='local'))
        ap.prepare(*ARGS)
        self.assertEqual(self.writes, [(ap.NMCLI, 'device', 'set', NAME, 'managed', 'no'),
                                      (ap.IP, 'link', 'set', NAME, 'down')])
        self.assertEqual(ap.CONFIG.stat().st_mode & 0o777, 0o600)
        lines = ap.CONFIG.read_text().splitlines()
        for field in ('channel=149', 'ht_capab=[HT40+][SHORT-GI-20][SHORT-GI-40]',
                      'vht_oper_chwidth=1', 'vht_oper_centr_freq_seg0_idx=155',
                      'wpa=2', 'rsn_pairwise=CCMP', 'wpa_psk=' + KEY):
            self.assertIn(field, lines)
        ap.verify(*ARGS)
        self.assertIn((ap.IP, '-4', 'route', 'add', str(ap.SUBNET), 'dev', NAME,
                       'scope', 'link', 'src', ap.LOCAL), self.writes)
        self.writes.clear()
        self.network = [dict(dev=NAME, dst=str(ap.SUBNET))]
        self.routes['-4'].extend(self.network)
        ap.verify(*ARGS)
        self.assertEqual(self.writes, [(ap.IP, '-4', 'addr', 'replace', ap.ADDRESS, 'dev', NAME)])

    def test_ssid_bytes_and_scan_address_restored(self):
        self.radio.update(permaddr=MAC, address=OTHER)
        (ap.NET/NAME/'address').write_text(OTHER)
        for s in ('办公室 #5%', '人;机', 'end\\', '12;34;'):
            self.make_profile(s)
            ap.prepare(*ARGS)
            self.assertIn('ssid2=' + s.encode().hex(), ap.CONFIG.read_text().splitlines())
            self.assertEqual(self.writes[-1], (ap.IP, 'link', 'set', NAME, 'address', MAC))

    def test_profile_integrity_and_secret_suppression(self):
        original = ap.PROFILE.read_text()
        for a, b in [('channel=149', 'channel=44'), (MAC, OTHER), (UID, 'unknown'),
                     ('mode=ap', 'mode=infrastructure'), (NAME, 'other'),
                     ('PiPER-unit', '999;'), ('PiPER-unit', '97;10;98;'),
                     ('psk=' + KEY, 'psk=bad'), ('psk=' + KEY, 'malformed ' + KEY)]:
            ap.PROFILE.write_text(original.replace(a, b))
            with self.subTest(field=a[:5]), self.assertRaises(RuntimeError) as e:
                ap.prepare(*ARGS)
            self.assertNotIn(KEY, str(e.exception))
        self.assertFalse(ap.CONFIG.exists())
        self.assertFalse(self.writes)

    def test_insecure_profile_or_directory(self):
        for target in (ap.PROFILE, ap.CONFIG.parent):
            mode = target.stat().st_mode & 0o777
            target.chmod(mode | 0o004)
            with self.assertRaises(RuntimeError):
                ap.prepare(*ARGS)
            target.chmod(mode)
        with patch.object(ap, 'ROOT_UID', os.getuid() + 1), self.assertRaises(RuntimeError):
            ap.prepare(*ARGS)
        ap.PROFILE.symlink_to(ap.PROFILE.rename(ap.PROFILE.with_suffix('.orig')))
        with self.assertRaises(RuntimeError):
            ap.prepare(*ARGS)
        self.assertFalse(self.writes)

    def test_foreign_uplink_or_remapped_interface(self):
        self.current = wifi._uid('arm', OTHER)
        self.states = ['100 (connected)']
        with self.assertRaises(RuntimeError):
            ap.prepare(*ARGS)
        self.current = UID
        self.radio['permaddr'] = OTHER
        with self.assertRaises(RuntimeError):
            ap.prepare(*ARGS)
        self.radio['permaddr'] = MAC
        self.radio['master'] = 'br0'
        with self.assertRaises(RuntimeError):
            ap.prepare(*ARGS)
        self.assertFalse(self.writes)

    def test_replaced_adapter_and_nm_startup_timeout(self):
        self.states = ['20 (unavailable)']
        with self.assertRaisesRegex(RuntimeError, 'NetworkManager'):
            ap.prepare(*ARGS)
        self.states = ['20 (unavailable)', '30 (disconnected)']
        with patch.object(ap.time, 'sleep', lambda _: self.radio.update(ifindex=20)):
            with self.assertRaisesRegex(RuntimeError, '重新插入'):
                ap.prepare(*ARGS)
        self.assertFalse(self.writes)

    def test_no_address_or_default_route_takeover(self):
        self.states = ['30 (disconnected)']
        for family, route in (('-4', dict(dst='192.168.0.0/16', dev='tun0')),
                              ('-6', dict(dst='default', dev=NAME)),
                              ('-4', dict(dst='default', nexthops=[dict(dev=NAME)])),
                              ('-4', dict(dst=ap.PEER, dev=NAME))):
            self.routes[family].append(route)
            with self.assertRaises(RuntimeError):
                ap.prepare(*ARGS)
            self.routes[family].pop()
        self.addresses.append(dict(local='192.0.2.35', family='inet', prefixlen=24))
        with self.assertRaises(RuntimeError):
            ap.prepare(*ARGS)
        self.assertFalse(self.writes)

    def test_verify_rejects_wrong_width_mode_or_peer(self):
        for a, b in [('80 MHz', '20 MHz'), ('149', '153'), ('5775', '5210'), ('AP', 'managed')]:
            self.iw = INFO.replace(a, b)
            with self.assertRaises(RuntimeError):
                ap.verify(*ARGS)
        self.assertFalse(self.writes)
        self.iw = INFO
        for field in (dict(gateway='192.0.2.1'), dict(dev='eth0'), dict(prefsrc='192.0.2.3')):
            with patch.dict(self.lookup, field), self.assertRaises(RuntimeError):
                ap.verify(*ARGS)


if __name__ == '__main__':
    unittest.main()
