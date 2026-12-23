import os
from pathlib import Path
import re
import tempfile
import types
import unittest
from unittest import mock

from deploy import build_boot_channel

NAME, MAC, UID = 'wlx001122334455', '00:11:22:33:44:55', 'uid'


class StandaloneHelper(unittest.TestCase):
    """The file installed on a new host: 20 MHz, scanned when the collector opens."""

    def setUp(self):
        self.ap = ap = types.ModuleType('piper_ap80')
        exec(compile(build_boot_channel.standalone(), 'piper-ap80', 'exec'), ap.__dict__)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root/NAME).mkdir()
        (root/NAME/'address').write_text(MAC)
        self.request, path = root/'request', ap.Path
        ap.NET, ap.CONFIG, ap.PENDING = root, root/'hostapd.conf', root/'pending'
        ap.Path = lambda p, *a: self.request if p == '/run/piper-app-scan' else path(p, *a)
        ap.profile = lambda *a: ('4142', 'a'*64)
        ap._private = ap._exclusive = lambda *a: None
        ap._radio = lambda *a: dict(ifindex=1, address=MAC)
        ap._nm = lambda *a: 'unmanaged'
        ap.run = lambda *a, **k: ''
        ap.scan_radio = self.scan = mock.Mock(return_value=44)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in ('PIPER_AP_CHANNEL', 'PIPER_AP_WIDTH', 'PIPER_AP_AUTO'):
            os.environ.pop(key, None)

    def prepare(self, request):
        if request:
            self.request.touch()
        self.ap.prepare(NAME, MAC, UID)
        return dict(re.findall(r'(?m)^(channel|vht_oper_chwidth)=(.*)$', self.ap.CONFIG.read_text()))

    def verify(self, channel):
        info = f'type AP\nchannel {channel} ({5000+5*channel} MHz), width: 20 MHz, center1: {5000+5*channel} MHz'
        def run(*args, **kwargs):
            if args[0] == self.ap.IW:
                return info
            if 'get' in args:
                return '[{"dev": "%s", "prefsrc": "192.168.57.1"}]' % NAME
            return '[]'
        self.ap.run = run
        self.ap.time = mock.Mock()
        self.ap.verify(NAME, MAC, UID)

    def test_boot_uses_the_default_channel_without_scanning(self):
        self.assertEqual(self.prepare(False), {'channel': '149', 'vht_oper_chwidth': '0'})
        self.scan.assert_not_called()
        self.verify(149)

    def test_opening_the_collector_scans_and_is_confirmed(self):
        self.assertEqual(self.prepare(True)['channel'], '44')
        self.assertFalse(self.request.exists())
        with self.assertRaises(RuntimeError):
            self.verify(149)
        self.assertTrue(self.ap.PENDING.exists())
        self.verify(44)
        self.assertFalse(self.ap.PENDING.exists())

    def test_80_mhz_only_when_asked(self):
        os.environ['PIPER_AP_WIDTH'] = '80'
        self.assertEqual(self.prepare(False)['vht_oper_chwidth'], '1')
        self.scan.assert_not_called()


if __name__ == '__main__':
    unittest.main()
