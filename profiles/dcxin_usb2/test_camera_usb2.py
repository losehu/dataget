"""Synthetic sysfs and fake USB descriptors only. No device opens or real USB calls."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import camera_usb2 as m


def attrs(folder, **items):
    folder.mkdir(parents=True, exist_ok=True)
    for name, value in items.items():
        (folder/name).write_text(str(value) + '\n')


class CameraPorts(unittest.TestCase):
    # Ghn layout: USB 2 hub on another controller (no peer links), CAN on port 1.
    SS_HUB, HS_HUB = ('6-1', 6, 7), ('1-1', 1, 2)
    CAMERA_PORTS, CAN_PORT, PEER = (2, 3, 4), 1, False

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for field in ('USB', 'VIDEO', 'PROC'):
            path = root/field
            path.mkdir()
            stack.enter_context(patch.object(m, field, path))
        for field in ('SS', 'HS', 'PORTS'):
            stack.enter_context(patch.object(m, field, getattr(m, field)))
        self.seconds = 0.
        stack.enter_context(patch.object(m, 'time', SimpleNamespace(
            monotonic=lambda: self.seconds, sleep=self.sleep)))
        self.usb = stack.enter_context(patch.object(m, 'fcntl', Mock()))
        self.usb.ioctl.side_effect = self.transfer
        self.os = stack.enter_context(patch.object(m, 'os', Mock(wraps=os)))
        self.os.O_RDWR, self.os.O_NOFOLLOW, self.os.O_CLOEXEC = os.O_RDWR, os.O_NOFOLLOW, os.O_CLOEXEC
        self.os.O_RDONLY = os.O_RDONLY
        self.os.open.return_value = 42
        self.os.close.return_value = None
        ss, bus, num = self.SS_HUB
        self.os.fstat.return_value = SimpleNamespace(
            st_mode=stat.S_IFCHR, st_rdev=os.makedev(189, (bus-1)*128 + num-1))
        self.transfers = []
        for (name, bus, num), pid, speed in [(self.SS_HUB, '0626', '5000'), (self.HS_HUB, '0610', '480')]:
            self.hub(name, bus, num, pid, speed)
        hs = self.HS_HUB[0]
        if self.PEER:
            for port in range(1, 5):
                link = (m.USB/hs).resolve()/f'{hs}:1.0'/f'{hs}-port{port}'
                target = (m.USB/ss).resolve()/f'{ss}:1.0'/f'{ss}-port{port}'
                link.mkdir(parents=True)
                target.mkdir(parents=True)
                (link/'peer').symlink_to(target)
        # The USB-CAN on the HS branch must not be examined as a camera or changed.
        can = (m.USB/hs).resolve()/f'{hs}.{self.CAN_PORT}'
        attrs(can, idVendor='1d50', idProduct='606f', dev='189:900')
        (m.USB/can.name).symlink_to(can)
        self.config = root/'config.json'
        self.write_config([f'{hs}.{p}' for p in self.CAMERA_PORTS])
        for port in self.CAMERA_PORTS:
            self.camera(ss, port)
        m.setup(self.config)

    def hub(self, name, bus, num, pid, speed, firmware='0663'):
        hub = self.root/f'usb{bus}'/name
        attrs(hub, idVendor='05e3', idProduct=pid, speed=speed, bcdDevice=firmware,
              bDeviceClass='09', maxchild='4', busnum=bus, devnum=num,
              dev=f'189:{(bus-1)*128 + num-1}')
        (m.USB/name).symlink_to(hub)

    def write_config(self, paths, mbps=480):
        self.config.write_text(json.dumps({
            'camera_usb_mbps': mbps, 'require_usb3': False,
            'cameras': [{'usb_path': p, 'usb_vid': '1bcf', 'usb_pid': '2d50'} for p in paths]}))

    def sleep(self, delay):
        self.seconds += delay

    def camera(self, name, port):
        device = (m.USB/name).resolve()/f'{name}.{port}'
        hs = name == self.HS_HUB[0]
        attrs(device, idVendor='1bcf', idProduct='2d50', speed='480' if hs else '5000',
              product='DCXIN Camera', dev=f'189:{port+int(name.split("-")[0])*128}')
        (m.USB/device.name).symlink_to(device)
        if not hs:
            iface = device/(device.name+':1.0')
            iface.mkdir(exist_ok=True)
            video = m.VIDEO/f'video{port}'
            attrs(video, index=0, dev=f'81:{port}')
            if (video/'device').is_symlink():
                (video/'device').unlink()
            (video/'device').symlink_to(iface)

    def switch(self, port):
        (m.USB/f'{m.SS}.{port}').unlink()
        self.camera(m.HS, port)

    def transfer(self, fd, ioctl, packet, mutate):
        self.assertEqual((fd, ioctl, len(packet), mutate), (42, 0xC0185500, 24, True))
        req, feat, value, idx, length, timeout, ptr = m.CTRL.unpack(packet)
        self.assertEqual((req, feat, value, idx >> 8, length, timeout, ptr),
                         (0x23, 3, 5, 4, 0, 1000, 0))
        port = idx & 0xff
        self.assertIn(port, self.CAMERA_PORTS)
        self.assertNotEqual(port, self.CAN_PORT)
        self.transfers.append(port)
        self.switch(port)
        return 0

    def test_layout_from_config_and_dynamic_hub_number(self):
        self.assertEqual((m.SS, m.HS, m.PORTS),
                         (self.SS_HUB[0], self.HS_HUB[0], self.CAMERA_PORTS))
        m.run()
        self.assertEqual(self.transfers, list(self.CAMERA_PORTS))
        ss, bus, num = self.SS_HUB
        self.assertEqual(self.os.open.call_args.args[0], f'/dev/bus/usb/{bus:03d}/{num:03d}')
        self.os.close.assert_called_once_with(42)
        can = m.USB/f'{self.HS_HUB[0]}.{self.CAN_PORT}'
        self.assertEqual((can/'idProduct').read_text().strip(), '606f')
        self.os.open.reset_mock()
        m.run()
        m.run(check=True)
        self.os.open.assert_not_called()
        self.assertEqual(self.usb.ioctl.call_count, len(self.CAMERA_PORTS))

    def test_reconnected_cameras_return_to_usb2_once(self):
        m.recover()
        self.assertEqual(self.transfers, list(self.CAMERA_PORTS))
        self.os.open.reset_mock()
        with patch('builtins.print') as message:
            m.recover()
            m.recover()
        self.os.open.assert_not_called()
        message.assert_not_called()
        self.assertEqual(self.usb.ioctl.call_count, len(self.CAMERA_PORTS))

    def test_recovery_keeps_busy_camera_untouched(self):
        with patch.object(m, 'idle', side_effect=m.Unsafe('camera busy')):
            with self.assertRaises(m.Unsafe):
                m.recover()
        self.os.open.assert_not_called()
        self.usb.ioctl.assert_not_called()

    def test_recovery_picks_up_a_camera_that_returns_late(self):
        first = self.CAMERA_PORTS[0]
        for port in self.CAMERA_PORTS[1:]:
            self.switch(port)
        late = []
        real = m.run
        def run_then_replug(*args):
            real(*args)
            if not late:
                late.append(1)
                (m.USB/f'{m.HS}.{self.CAMERA_PORTS[-1]}').unlink()
                self.camera(m.SS, self.CAMERA_PORTS[-1])
        with patch.object(m, 'run', run_then_replug):
            m.recover()
        self.assertEqual(self.transfers, [first, self.CAMERA_PORTS[-1]])

    def test_mixed_and_read_only(self):
        self.switch(self.CAMERA_PORTS[1])
        with self.assertRaises(m.Unsafe):
            m.run(check=True)
        self.os.open.assert_not_called()
        m.run()
        self.assertEqual(self.transfers, [self.CAMERA_PORTS[0], self.CAMERA_PORTS[2]])

    def test_reserved_or_unexpected_port(self):
        for n in (0, self.CAN_PORT, 5, -1, 258):
            with self.assertRaises(m.Unsafe):
                m.disable_ss(42, n)
        self.usb.ioctl.assert_not_called()

    def test_changed_identity(self):
        ss, hs, p = self.SS_HUB[0], self.HS_HUB[0], self.CAMERA_PORTS
        for path in (f'{hs}/bcdDevice', f'{ss}/idProduct', f'{ss}/busnum', f'{ss}.{p[0]}/product',
                     f'{ss}.{p[2]}/idVendor', f'{ss}.{p[1]}/speed'):
            f = m.USB/path
            old = f.read_text()
            f.write_text('0')
            with self.assertRaises(m.Unsafe):
                m.run()
            f.write_text(old)
        self.usb.ioctl.assert_not_called()

    def test_other_device_changes_during_switch(self):
        can = m.USB/f'{self.HS_HUB[0]}.{self.CAN_PORT}'/'dev'
        def transfer(*args):
            self.transfers.append(1)
            can.write_text('189:901\n')
            return 0
        self.usb.ioctl.side_effect = transfer
        with self.assertRaises(m.Unsafe):
            m.run()
        self.assertEqual(len(self.transfers), 1)

    def test_wrong_usb_parent(self):
        p = m.USB/f'{self.SS_HUB[0]}.{self.CAMERA_PORTS[1]}'
        p.unlink()
        q = self.root/p.name
        q.mkdir()
        p.symlink_to(q)
        with self.assertRaises(m.Unsafe):
            m.run()
        self.usb.ioctl.assert_not_called()

    def test_occupied_target(self):
        self.camera(self.HS_HUB[0], self.CAMERA_PORTS[2])
        with self.assertRaises(m.Unsafe):
            m.run()
        self.usb.ioctl.assert_not_called()

    def test_busy_node(self):
        fds = m.PROC/'123'/'fd'
        fds.mkdir(parents=True)
        (fds/'2').touch()
        real = Path.stat
        busy = os.makedev(81, self.CAMERA_PORTS[1])
        def fake(p, *args, **kwargs):
            if p.parent == fds:
                return SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=busy)
            return real(p, *args, **kwargs)
        with patch.object(Path, 'stat', fake), self.assertRaisesRegex(m.Unsafe, '123'):
            m.run()
        self.os.open.assert_not_called()
        self.usb.ioctl.assert_not_called()

    def test_changed_hub_descriptor(self):
        self.os.fstat.return_value.st_rdev = os.makedev(189, 999)
        with self.assertRaises(m.Unsafe):
            m.run()
        self.usb.ioctl.assert_not_called()
        self.os.close.assert_called_once_with(42)

    def test_missing_camera_has_deadline(self):
        (m.USB/f'{self.SS_HUB[0]}.{self.CAMERA_PORTS[0]}').unlink()
        with self.assertRaises(FileNotFoundError):
            m.run()
        self.assertLess(self.seconds, 13)
        self.usb.ioctl.assert_not_called()

    def test_failed_request_or_failed_renegotiation_stops_at_first_port(self):
        for effect in (OSError('USB error'), lambda *a: 0):
            self.usb.ioctl.reset_mock()
            self.usb.ioctl.side_effect = effect
            with self.assertRaises((OSError, m.Unsafe)):
                m.run()
            self.assertEqual(self.usb.ioctl.call_count, 1)
        self.assertLess(self.seconds, 4)

    def test_config_pointing_at_can_port_is_refused(self):
        hs = self.HS_HUB[0]
        self.write_config([f'{hs}.{self.CAN_PORT}'] + [f'{hs}.{p}' for p in self.CAMERA_PORTS[:2]])
        m.setup(self.config)
        with self.assertRaises(m.Unsafe):
            m.run()
        self.usb.ioctl.assert_not_called()

    def test_usb3_config_is_left_alone(self):
        self.write_config([f'{self.SS_HUB[0]}.{p}' for p in self.CAMERA_PORTS], mbps=5000)
        with patch('builtins.print') as message:
            self.assertEqual(m.main(['--config', str(self.config), '--recover']), 0)
        self.assertIn('不切换', message.call_args.args[0].args[0])
        self.os.open.assert_any_call(m.LOCK, os.O_RDONLY | os.O_CLOEXEC)
        self.usb.ioctl.assert_not_called()

    def test_bad_config(self):
        for paths in ([], ['7-1.2', '1-1.3'], ['1-1.2', '1-1.2'], ['1-1.5'], ['x']):
            self.write_config(paths)
            with self.assertRaises(m.Unsafe):
                m.setup(self.config)
        self.usb.ioctl.assert_not_called()

    def test_main_reports_failure_without_traceback(self):
        (m.USB/f'{self.SS_HUB[0]}.{self.CAMERA_PORTS[0]}').unlink()
        with patch('builtins.print'):
            self.assertEqual(m.main(['--config', str(self.config)]), 1)
        self.usb.ioctl.assert_not_called()


class PeerLinkedPorts(CameraPorts):
    # arm Cat layout: both halves on one xHCI (kernel peer links), CAN on port 3.
    SS_HUB, HS_HUB = ('8-1', 8, 2), ('7-1', 7, 2)
    CAMERA_PORTS, CAN_PORT, PEER = (1, 2, 4), 3, True

    def test_peer_link_wins_over_other_usb3_hubs(self):
        self.hub('9-1', 9, 3, '0626', '5000')
        m.setup(self.config)
        self.assertEqual(m.SS, '8-1')


class AmbiguousHub(unittest.TestCase):
    def test_two_usb3_hubs_without_peer_links(self):
        case = CameraPorts('test_layout_from_config_and_dynamic_hub_number')
        case.setUp()
        try:
            case.hub('9-1', 9, 3, '0626', '5000')
            with self.assertRaisesRegex(m.Unsafe, '唯一'):
                m.setup(case.config)
        finally:
            case.doCleanups()

    def test_firmware_mismatch(self):
        case = CameraPorts('test_layout_from_config_and_dynamic_hub_number')
        case.setUp()
        try:
            (m.USB/'6-1'/'bcdDevice').write_text('0664\n')
            with self.assertRaisesRegex(m.Unsafe, '固件'):
                m.setup(case.config)
        finally:
            case.doCleanups()


if __name__ == '__main__':
    unittest.main()
