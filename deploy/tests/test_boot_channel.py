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
