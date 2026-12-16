"""Walk the real Tk connection form with synthetic adapters and mocked sessions."""
from argparse import Namespace
import os
import unittest
from unittest.mock import Mock, patch

from deploy import session


@unittest.skipUnless(os.environ.get('PIPER_TEST_TK') == '1', 'Run inside an X session with PIPER_TEST_TK=1')
class EthernetWizardTests(unittest.TestCase):
    def setUp(self):
        from deploy import gui
        self.gui = gui
        self.root = gui.tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.port = dict(name='enp8s0', mac='02:00:00:00:00:04', carrier=True, speed_mbps=1000)
        self.found = dict(rndis=[dict(name='piperusb0', serial='USB123', speed_mbps=5000)],
                          ethernet=[self.port])
        scan = patch.object(gui.devices, 'scan', return_value=self.found)
        self.addCleanup(scan.stop)
        self.scan = scan.start()

    def wizard(self, **saved):
        opts = Namespace(offline_dir='', vendor='', rebind=False)
        prior = dict(base=False, assignments={}, rndis_serial=None, **saved)
        with patch.object(session, 'previous', return_value=prior):
            return self.gui.Wizard(self.root, opts)

    def check_lan(self, opts):
        self.assertEqual(opts['connection_profile'], 'ethernet')
        self.assertEqual(opts['ethernet_interface'], 'enp8s0')
        self.assertEqual([opts[k] for k in ('host','direct','usb')], ['', '', ''])

    def test_usb_default_and_separate_explicit_lan_selection(self):
        w = self.wizard()
        self.assertEqual(w.link.get(), 'USB RNDIS')
        self.assertEqual(w.connection_options()['usb'], 'USB123')
        w.vars['host'].set('192.168.10.2')
        w.lan_box.set('enp8s0')
        self.assertEqual(w.connection_options()['direct'], 'enp8s0')
        w.link.set('千兆网线')
        w.set_link()
        self.assertIn('disabled', w.usb_box.state())
        self.assertEqual(w.host_entry['state'], 'disabled')
        self.assertEqual(w.host_entry.get(), '192.168.1.3')
        self.assertEqual(w.lan_label['text'], '采集网口')
        self.assertEqual(w.lan_box.get(), '')
        with patch.object(self.gui.messagebox, 'showwarning') as warning:
            self.assertIsNone(w.connection_options())
            warning.assert_called_once()
        w.lan_box.set('enp8s0')
        w.show_lan_rate()
        self.assertIn('1000 Mbps', w.lan_rate['text'])
        self.check_lan(w.connection_options())
        w.link.set('USB RNDIS')
        w.set_link()
        self.assertEqual(w.host_entry.get(), '192.168.10.2')
        self.assertEqual(w.host_entry['state'], 'normal')
        self.assertIn('readonly', w.usb_box.state())
        opts = w.connection_options()
        self.assertEqual([opts[k] for k in ('direct','host','usb','ethernet_interface')],
                         ['enp8s0','','USB123',''])

    def test_lan_hotplug_never_selects_another_adapter(self):
        w = self.wizard(connection_profile='ethernet', ethernet_interface='enp8s0')
        self.assertEqual(w.link.get(), '千兆网线')
        self.assertEqual(w.lan_box.get(), 'enp8s0')
        self.assertIn('1000 Mbps', w.lan_rate['text'])
        with patch.object(self.gui.messagebox, 'showwarning') as warning:
            self.port['speed_mbps'] = 100
            w.probe(automatic=True)
            self.assertIn('100 Mbps', w.lan_rate['text'])
            self.assertIsNone(w.connection_options())
            self.port.update(carrier=False, speed_mbps=0)
            w.probe(automatic=True)
            self.assertIn('未接通', w.lan_rate['text'])
            self.found['ethernet'] = [dict(self.port, name='enp0s2', speed_mbps=1000, carrier=True)]
            self.assertIsNone(w.connection_options())
            self.assertIn('未发现', w.lan_rate['text'])
            self.assertEqual(w.lan_box.get(), 'enp8s0')
            self.scan.side_effect = OSError('unplugged')
            self.assertIsNone(w.connection_options())
            self.assertEqual(warning.call_count, 3)
            self.scan.side_effect = None
        self.found.update(ethernet=[dict(self.port, carrier=True, speed_mbps=1000)], rndis=[])
        w.probe(automatic=True)
        self.assertIn('达标', w.lan_rate['text'])
        self.check_lan(w.connection_options())
        self.scan.assert_called_with(include_can=False)

    def test_all_operations_use_the_same_ethernet_options(self):
        w = self.wizard(connection_profile='ethernet', ethernet_interface='enp8s0')
        w.work = lambda title, fn, done: fn()
        with patch.object(session, 'Session') as factory, \
                patch.object(self.gui.messagebox, 'askokcancel', return_value=True), \
                patch.object(self.gui.filedialog, 'askdirectory', return_value='/mock/empty'):
            for mode in self.gui.MODES:
                w.mode.set(mode)
                if mode==self.gui.MODES[3]:
                    w.wifi_mode.set('使用主机当前 WiFi')
                    w.wifi_reuse.set(True)
                w.set_mode()
                w.login()
                opts = factory.call_args.args[0]
                self.check_lan(opts)
                self.assertEqual(opts['rebind'], mode == self.gui.MODES[2])
                self.assertEqual(opts['supplement'], mode == self.gui.MODES[1])
                if mode==self.gui.MODES[3]:
                    self.assertEqual(opts['wifi_mode'], 'lan')
                    self.assertTrue(opts['wifi_reuse'])
                    factory.return_value.extend_links.assert_called_once()
            w.login(rollback=True)
            self.check_lan(factory.call_args.args[0])
            w.bundle()
            self.check_lan(factory.call_args.args[0])
            self.assertEqual(factory.call_count, len(self.gui.MODES)+2)

    def test_wide_hotspot_offline_and_install_use_same_option(self):
        w = self.wizard(connection_profile='ethernet', ethernet_interface='enp8s0')
        w.work = lambda title, fn, done: fn()
        w.mode.set(self.gui.MODES[3])
        w.set_mode()
        with patch.object(session,'Session') as factory, \
                patch.object(self.gui.messagebox,'askokcancel',return_value=True), \
                patch.object(self.gui.filedialog,'askdirectory',return_value='/mock/empty'):
            for name in self.gui.WIRELESS:
                w.wifi_mode.set(name)
                w.bundle()
                opts=factory.call_args.args[0]
                self.assertEqual(opts['wifi_ap80'],name==self.gui.AP80)
                if opts['wifi_mode']=='ap':
                    w.login()
                    self.assertEqual(factory.call_args.args[0]['wifi_ap80'],opts['wifi_ap80'])

    def test_finished_shows_the_chosen_port(self):
        w = self.wizard(connection_profile='ethernet', ethernet_interface='enp8s0')
        w.job = Mock(options=w.connection_options(), results=[], rebind=True, tag='example')
        w.finished([])
        labels = [child['text'] for child in w.body.winfo_children()]
        self.assertTrue(any('千兆网线 enp8s0' in text and '1000 Mbps' in text for text in labels))
        self.assertFalse(any('RNDIS' in text for text in labels))


if __name__ == '__main__':
    unittest.main()
