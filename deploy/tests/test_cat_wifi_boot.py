"""No hardware, real time delays or external commands."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from deploy import cat_wifi_boot as boot, wifi


DEV, MAC, AP = ARGS = ('wlan0', '6c:1f:f7:00:ab:cd', '6c:1f:f7:00:aa:bb')
UID = wifi._uid('cat', MAC)
ONLINE = '100 (connected)\n' + UID


class CatWifiBoot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.sleep = Mock()
        self.probes, self.activations = [], []
        self.profile = ['piper-wifi-cat', DEV, MAC.upper(), AP.upper(), '192.168.57.2/24', 'yes']
        self.status = '30 (disconnected)\n--'
        probe = Mock(spec=Path)
        probe.write_text.side_effect = lambda iface: self.probes.append((self.sleep.call_count, iface))
        for p in (patch.multiple(boot, USB=root/'usb', NET=root/'net', PROBE=probe),
                  patch.object(boot.time, 'sleep', self.sleep), patch('builtins.print'),
                  patch.object(boot.subprocess, 'run', self.command)):
            p.start()
            self.addCleanup(p.stop)
        self.port = boot.USB/'2-1.4'
        self.iface = self.port/'2-1.4:1.0'
        self.iface.mkdir(parents=True)
        for key, value in [('idVendor', '368b'), ('idProduct', '8d85'),
                           ('authorized', '1'), ('bNumInterfaces', '1')]:
            (self.port/key).write_text(value)
        (self.iface/'bInterfaceClass').write_text('ff')

    def attach(self, mac=MAC):
        net = boot.NET/DEV
        (net/'phy80211').mkdir(parents=True)
        (net/'device').symlink_to(self.iface)
        (net/'address').write_text(mac)

    def command(self, cmd, **kwargs):
        if cmd == ['/usr/sbin/tc', 'qdisc', 'show', 'dev', DEV]:
            return subprocess.CompletedProcess(cmd, 0, stdout='qdisc mq 0: root')
        self.assertEqual(cmd[:3], ['/usr/bin/nmcli', '-e', 'no'])
        self.assertLessEqual(kwargs['timeout'], 15)
        args = cmd[3:]
        if args[:1] == ['-g'] and args[2:] == ['connection', 'show', 'uuid', UID]:
            result = '\n'.join(self.profile)
        elif args == ['-g', 'GENERAL.STATE,GENERAL.CON-UUID', 'device', 'show', DEV]:
            result = self.status
        else:
            self.assertEqual(args, ['-w', '10', 'connection', 'up', 'uuid', UID, 'ifname', DEV])
            self.activations.append(self.sleep.call_count)
            raise subprocess.TimeoutExpired(cmd, 14)
        return subprocess.CompletedProcess(cmd, 0, stdout=result + '\n')

    def test_already_online_needs_no_action(self):
        self.attach()
        self.status = ONLINE
        boot.check(*ARGS)
        self.sleep.assert_not_called()
        self.assertFalse(self.probes or self.activations)

    def test_late_driver_empty_nm_response_then_association(self):
        def tick(seconds):
            self.assertEqual(seconds, 4)
            if self.sleep.call_count == 5:
                self.attach()
                self.status = ''
            elif self.sleep.call_count == 6:
                self.status = '30 (disconnected)\n--'
            elif self.activations:
                self.status = ONLINE
        self.sleep.side_effect = tick
        boot.check(*ARGS)
        self.assertEqual(self.probes, [(4, '2-1.4:1.0')])
        self.assertEqual(self.activations, [7])

    def test_bounded_probe_and_connection_retries(self):
        with self.assertRaisesRegex(RuntimeError, '未能确认'):
            boot.check(*ARGS)
        self.assertEqual(self.probes, [(4, self.iface.name), (10, self.iface.name)])
        self.assertEqual(self.sleep.call_count, 17)
        self.sleep.reset_mock()
        self.attach()
        with self.assertRaisesRegex(RuntimeError, '未能确认'):
            boot.check(*ARGS)
        self.assertEqual(self.activations, [2, 7, 13])
        self.assertEqual(self.sleep.call_count, 17)

    def test_changed_pair_or_multiple_radios_abort_before_probe(self):
        for i, value in enumerate(['other', 'wlan1', AP, MAC, '192.168.1.2/24', 'no']):
            with patch.object(self, 'profile', self.profile[:i] + [value] + self.profile[i+1:]), \
                    self.assertRaisesRegex(RuntimeError, '配对'):
                boot.check(*ARGS)
        other = boot.USB/'1-3'
        other.mkdir()
        for key in ('idVendor', 'idProduct'):
            (other/key).write_text((self.port/key).read_text())
        boot.probe(self.port)
        with self.assertRaisesRegex(RuntimeError, '多个'):
            boot.check(*ARGS)
        self.assertFalse(self.probes or self.activations)

    def test_no_takeover_of_foreign_network_or_handshake(self):
        self.attach()
        for state, message in [('60 (connecting)\n' + UID, '未能确认'),
                               ('100 (connected)\n' + wifi._uid('cat', AP), '其他网络')]:
            self.status = state
            with self.assertRaisesRegex(RuntimeError, message):
                boot.check(*ARGS)
        self.assertFalse(self.probes or self.activations)

    def test_wrong_netdev_or_mac_never_triggers_activation(self):
        self.attach(mac=AP)
        with self.assertRaisesRegex(RuntimeError, '未能确认'):
            boot.check(*ARGS)
        device = boot.NET/DEV/'device'
        device.unlink()
        device.symlink_to(boot.USB/'2-1.40')
        with self.assertRaisesRegex(RuntimeError, '不属于'):
            boot.check(*ARGS)
        self.assertFalse(self.probes or self.activations)

    def test_never_probe_other_usb_devices_or_bound_interfaces(self):
        for path, value in [(self.port/'idVendor', 'ffff'), (self.port/'idProduct', '5723'),
                            (self.port/'authorized', '0'), (self.port/'bNumInterfaces', '2'),
                            (self.iface/'bInterfaceClass', '08')]:
            old = path.read_text()
            path.write_text(value)
            boot.probe(self.port)
            path.write_text(old)
        for net in (self.port/'net', self.iface/'net'):
            net.mkdir()
            boot.probe(self.port)
            net.rmdir()
        (self.iface/'driver').symlink_to(boot.USB/'driver')
        boot.probe(self.port)
        self.assertFalse(self.probes)

    def test_keeper_reconnects_only_after_sustained_outage(self):
        self.attach()
        (self.port/'power').mkdir()
        (self.port/'power'/'control').write_text('auto')
        with patch.object(boot, 'reachable', return_value=True):
            self.status = ONLINE
            boot.keep(*ARGS, rounds=20, sleep=self.sleep)
        self.assertFalse(self.activations)
        self.assertEqual((self.port/'power'/'control').read_text(), 'on')
        # A wedged radio that NM still calls connected.
        with patch.object(boot, 'reachable', return_value=False):
            boot.keep(*ARGS, rounds=boot.DEAD_AFTER - 1, sleep=self.sleep)
            self.assertFalse(self.activations)
            boot.keep(*ARGS, rounds=boot.DEAD_AFTER, sleep=self.sleep)
        self.assertEqual(len(self.activations), 1)
        # NM gave up and left the radio idle.
        self.status = '30 (disconnected)\n--'
        boot.keep(*ARGS, rounds=boot.DOWN_AFTER, sleep=self.sleep)
        self.assertEqual(len(self.activations), 2)

    def test_keeper_never_interrupts_handshake_or_other_network(self):
        self.attach()
        for status in ('50 (connecting (configuring))\n' + UID, '100 (connected)\nother-uuid'):
            self.status = status
            with patch.object(boot, 'reachable', return_value=False):
                boot.keep(*ARGS, rounds=30, sleep=self.sleep)
        self.assertFalse(self.activations)
