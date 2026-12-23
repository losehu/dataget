import tempfile
from unittest import TestCase, mock
from pathlib import Path
from deploy import boot_channel as b

INFO = ''.join(f'* {5000+5*c} MHz [{c}] (20 dBm)\n' for c in b.CHANNELS)
SCAN = 'BSS 00\n freq: 5180.0\n signal: -40.00 dBm\n * channel width: 1 (80 MHz)\n'
BASE = ('channel=36\nht_capab=[HT40+][SHORT-GI-20][SHORT-GI-40]\n'
        'vht_oper_chwidth=1\nvht_oper_centr_freq_seg0_idx=42\n')


class TestChannel(TestCase):
    def test_width(self):
        self.assertEqual(b.choose(INFO,[SCAN]),(149,153))
        self.assertEqual(b.choose(INFO,[SCAN.replace('5180','5745')]),(36,40))
        self.assertEqual(b.choose(INFO,[SCAN.split(' *')[0]]),(44,48))
        self.assertIsNone(b.choose(INFO,['']))
        self.assertIsNone(b.choose(INFO.replace('dBm','no IR'),[SCAN]))
        self.assertEqual(b.choose(INFO.replace('[149]', '[149] (disabled)'),[SCAN]),(157,161))

    def radio(self, replies, other=''):
        """Fake iw: each scan of the AP radio returns the next reply."""
        calls, replies = [], iter(replies)

        def run(args, **kw):
            calls.append(args)
            text = ''
            if args[1:] == ('dev',):
                text = 'phy#1\n\tInterface ap0\nphy#0\n\tInterface wl0\n'
            elif args[-1] == 'info' and args[1] == 'dev':
                text = 'Interface ap0\n\taddr 02:00:00:00:00:01\n\ttype managed\n\twiphy 1\n'
            elif args[-1] == 'info':
                text = INFO
            elif args[-1] == 'dump':
                text = other
            elif 'scan' in args:
                text = next(replies)
                if isinstance(text, Exception):
                    raise text
            return mock.Mock(stdout=text)
        with mock.patch.object(b.subprocess, 'run', side_effect=run), mock.patch.object(b.time, 'sleep'):
            return b.scan_radio('ap0'), calls

    def test_one_heard_beacon_is_enough(self):
        far = 'BSS aa:00:00:00:00:02(on ap0)\n freq: 5785.0\n signal: -75.00 dBm\n'
        near = SCAN.replace('BSS 00', 'BSS aa:00:00:00:00:01(on ap0)')
        pair, calls = self.radio([far]*(b.SCANS-1) + [far+near])
        self.assertEqual(pair, (149,153))
        scans = [c for c in calls if 'scan' in c and 'dump' not in c]
        self.assertEqual(len(scans), b.SCANS)
        self.assertEqual({'passive' in c for c in scans}, {True, False})

    def test_a_failed_scan_does_not_discard_the_others(self):
        busy = b.subprocess.CalledProcessError(240, 'iw')
        near = SCAN.replace('BSS 00', 'BSS aa:00:00:00:00:01(on ap0)')
        self.assertEqual(self.radio([busy, near] + [busy]*b.SCANS)[0], (149,153))
        self.assertIsNone(self.radio([busy]*b.SCANS)[0])

    def test_other_radio_reports_its_router_but_not_our_own_ap(self):
        far = 'BSS aa:00:00:00:00:02(on ap0)\n freq: 5785.0\n signal: -75.00 dBm\n'
        router = SCAN.replace('BSS 00', 'BSS aa:00:00:00:00:01(on wl0) -- associated').replace('5180', '5240')
        ours = 'BSS 02:00:00:00:00:01(on wl0)\n freq: 5745.0\n signal: -28.00 dBm\n'
        self.assertEqual(self.radio([far]*b.SCANS, router+ours)[0], (149,153))

    def test_merge_adds_up_neighbours_heard_in_different_scans(self):
        one = 'BSS aa:00:00:00:00:01(on ap0)\n freq: 5180.0\n signal: %d.00 dBm\n'
        two = one.replace('00:01(', '00:02(')
        merged = b.merge([one % -60, two % -50, one % -50])
        self.assertEqual(merged.count('BSS '), 2)
        self.assertAlmostEqual(b.occupancy(merged)[36], 2*b.occupancy(one % -50)[36])

    def test_fallback(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(b,'PENDING',Path(td)/'pending'), mock.patch.object(b,'scan_radio',return_value=(149,153)) as scan:
            path=Path(td)/'ap'
            path.write_text(BASE)
            b.configure(path,'mock')
            self.assertTrue(b.matches(path.read_text(),'type AP\n channel 153 (5765 MHz), width: 40 MHz, center1: 5755 MHz'))
            self.assertFalse(b.matches(path.read_text(),'type AP\n channel 153 (5765 MHz), width: 80 MHz, center1: 5775 MHz'))
            path.write_text(BASE)
            b.configure(path,'mock')
            scan.assert_called_once()
            self.assertEqual(path.read_text(),BASE)
            self.assertTrue(b.matches(BASE,'type AP\n channel 40 (5200 MHz), width: 80 MHz, center1: 5210 MHz'))

    def test_narrow_picks_the_quietest_single_channel(self):
        ap = 'BSS aa:00:00:00:00:%02x(on ap0)\n freq: %d.0\n signal: %d.00 dBm\n'
        wide = ap % (1,5240,-50) + ' * channel width: 1 (80 MHz)\n'
        others = wide + ap % (2,5745,-60) + ap % (3,5805,-60)
        # Next to neither neighbour beats merely unused; 153 and 157 tie on leakage.
        self.assertEqual(b.choose_narrow(INFO,[others],157),157)
        self.assertEqual(b.choose_narrow(INFO,[others],149),153)
        self.assertEqual(b.choose_narrow(INFO,[wide + ap % (2,5745,-60)],149),157)
        self.assertEqual(b.choose_narrow(INFO,[ap % (2,5785,-40)],157),36)
        self.assertIsNone(b.choose_narrow(INFO,[''],149))

    def test_narrow_auto_scans_only_on_request_and_falls_back(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
                b.os.environ, PIPER_AP_CHANNEL='149', PIPER_AP_WIDTH='20', PIPER_AP_AUTO='1'), \
                mock.patch.object(b,'PENDING',Path(td)/'pending'), \
                mock.patch.object(b,'scan_radio',return_value=44) as scan:
            path = Path(td) / 'ap'

            def run(iface=None):
                path.write_text(BASE)
                self.assertTrue(b.configure_fixed(path, iface))
                return path.read_text()
            self.assertIn('channel=149\n', run())
            scan.assert_not_called()
            config = run('ap0')
            self.assertIn('channel=44\n', config)
            self.assertTrue(b.PENDING.exists())
            self.assertTrue(b.matches(config, 'type AP\n channel 44 (5220 MHz), width: 20 MHz, center1: 5220 MHz'))
            self.assertIn('channel=149\n', run('ap0'))       # the selected channel failed to start
            b.PENDING.unlink()
            scan.side_effect = b.subprocess.CalledProcessError(1, 'iw')
            self.assertIn('channel=149\n', run('ap0'))
            self.assertFalse(b.PENDING.exists())
            with mock.patch.dict(b.os.environ, PIPER_AP_AUTO='0'):
                scan.reset_mock()
                self.assertIn('channel=149\n', run('ap0'))
                scan.assert_not_called()

    def test_fixed_width_uses_only_the_primary_channel(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
                b.os.environ, PIPER_AP_CHANNEL='149', PIPER_AP_WIDTH='20'):
            path = Path(td) / 'ap'
            path.write_text(BASE)
            self.assertTrue(b.configure_fixed(path))
            config = path.read_text()
            self.assertIn('ht_capab=[SHORT-GI-20]\n', config)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertTrue(b.matches(config, 'type AP\n channel 149 (5745 MHz), width: 20 MHz, center1: 5745 MHz'))
            self.assertFalse(b.matches(config, 'type AP\n channel 149 (5745 MHz), width: 40 MHz, center1: 5755 MHz'))
            self.assertFalse(b.matches(config, 'type AP\n channel 153 (5765 MHz), width: 20 MHz, center1: 5765 MHz'))
            with mock.patch.dict(b.os.environ, PIPER_AP_WIDTH='40'), self.assertRaises(ValueError):
                b.configure_fixed(path)
            self.assertEqual(path.read_text(), config)
