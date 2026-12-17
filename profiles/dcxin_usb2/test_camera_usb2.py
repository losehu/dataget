"""Synthetic sysfs and fake USB descriptors only. No device opens or real USB calls."""
from contextlib import ExitStack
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
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for field in ('USB', 'VIDEO', 'PROC'):
            path = root/field
            path.mkdir()
            stack.enter_context(patch.object(m, field, path))
        self.seconds = 0.
        stack.enter_context(patch.object(m, 'time', SimpleNamespace(
            monotonic=lambda: self.seconds, sleep=self.sleep)))
        self.usb = stack.enter_context(patch.object(m, 'fcntl', Mock()))
        self.usb.ioctl.side_effect = self.transfer
        self.os = stack.enter_context(patch.object(m, 'os', Mock(wraps=os)))
        self.os.O_RDWR, self.os.O_NOFOLLOW, self.os.O_CLOEXEC = os.O_RDWR, os.O_NOFOLLOW, os.O_CLOEXEC
        self.os.open.return_value = 42
        self.os.close.return_value = None
        self.os.fstat.return_value = SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(189, 646))
        self.transfers = []
        for name, pid, speed, bus, num in [('6-1', '0626', '5000', 6, 7), ('1-1', '0610', '480', 1, 2)]:
            hub = root/f'usb{bus}'/name
            attrs(hub, idVendor='05e3', idProduct=pid, speed=speed, bcdDevice='0663',
                  bDeviceClass='09', maxchild='4', busnum=bus, devnum=num,
                  dev=f'189:{(bus-1)*128 + num-1}')
            (m.USB/name).symlink_to(hub)
        # A CAN device on the HS branch must not be examined or changed.
        attrs((m.USB/'1-1').resolve()/'1-1.1', idVendor='1d50', idProduct='606f')
        (m.USB/'1-1.1').symlink_to((m.USB/'1-1').resolve()/'1-1.1')
        for port in (2, 3, 4):
            self.camera('6-1', port)

    def sleep(self, delay):
        self.seconds += delay

    def camera(self, name, port):
        device = (m.USB/name).resolve()/f'{name}.{port}'
        attrs(device, idVendor='1bcf', idProduct='2d50', speed='480' if name == m.HS else '5000',
              product='DCXIN Camera', dev=f'189:{port+int(name[0])*128}')
        (m.USB/device.name).symlink_to(device)
        if name == m.SS:
            iface = device/(device.name+':1.0')
            iface.mkdir()
            video = m.VIDEO/f'video{port}'
            attrs(video, index=0, dev=f'81:{port}')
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
        self.assertIn(port, (2, 3, 4))
        self.transfers.append(port)
        self.switch(port)
        return 0

    def test_only_three_data_ports_and_dynamic_hub_number(self):
        m.run()
        self.assertEqual(self.transfers, [2, 3, 4])
        self.assertEqual(self.os.open.call_args.args[0], '/dev/bus/usb/006/007')
        self.os.close.assert_called_once_with(42)
        self.assertEqual((m.USB/'1-1.1'/'idProduct').read_text().strip(), '606f')
        self.os.open.reset_mock()
        m.run()
        m.run(check=True)
        self.os.open.assert_not_called()
        self.assertEqual(self.usb.ioctl.call_count, 3)

    def test_duyidong_ports(self):
        ss, hs = m.PAIRS['duyidong']
        with patch.object(m, 'SS', ss), patch.object(m, 'HS', hs):
            for name, pid, speed, bus, num in [(ss, '0626', '5000', 8, 32), (hs, '0610', '480', 7, 21)]:
                hub = self.root/f'usb{bus}'/name
                attrs(hub, idVendor='05e3', idProduct=pid, speed=speed, bcdDevice='0663',
                      bDeviceClass='09', maxchild='4', busnum=bus, devnum=num,
                      dev=f'189:{(bus-1)*128 + num-1}')
                (m.USB/name).symlink_to(hub)
            self.os.fstat.return_value.st_rdev = os.makedev(189, 7*128+31)
            for port in (2,3,4):
                (m.VIDEO/f'video{port}'/'device').unlink()
                self.camera(ss, port)
            m.run()
            self.assertEqual(self.transfers, [2,3,4])
            self.assertEqual(self.os.open.call_args.args[0], '/dev/bus/usb/008/032')
            m.run(check=True)
            self.assertTrue((m.USB/'6-1.2').exists())

    def test_mixed_and_read_only(self):
        self.switch(3)
        with self.assertRaises(m.Unsafe):
            m.run(check=True)
        self.os.open.assert_not_called()
        m.run()
        self.assertEqual(self.transfers, [2, 4])

    def test_reserved_or_unexpected_port(self):
        for n in (0, 1, 5, -1, 258):
            with self.assertRaises(m.Unsafe):
                m.disable_ss(42, n)
        self.usb.ioctl.assert_not_called()

    def test_changed_identity(self):
        for path in ('1-1/bcdDevice', '6-1/idProduct', '6-1/busnum', '6-1.2/product',
                     '6-1.4/idVendor', '6-1.3/speed'):
            p = m.USB/path
            old = p.read_text()
            p.write_text('0')
            with self.assertRaises(m.Unsafe):
                m.run()
            p.write_text(old)
        self.usb.ioctl.assert_not_called()

    def test_wrong_usb_parent(self):
        p = m.USB/'6-1.3'
        p.unlink()
        q = self.root/'6-1.3'
        q.mkdir()
        p.symlink_to(q)
        with self.assertRaises(m.Unsafe):
            m.run()
        self.usb.ioctl.assert_not_called()

    def test_occupied_target(self):
        self.camera('1-1', 4)
        with self.assertRaises(m.Unsafe):
            m.run()
        self.usb.ioctl.assert_not_called()

    def test_busy_node(self):
        fds = m.PROC/'123'/'fd'
        fds.mkdir(parents=True)
        (fds/'2').touch()
        real = Path.stat
        def fake(p, *args, **kwargs):
            if p.parent == fds:
                return SimpleNamespace(st_mode=stat.S_IFCHR, st_rdev=os.makedev(81, 3))
            return real(p, *args, **kwargs)
        with patch.object(Path, 'stat', fake), self.assertRaisesRegex(m.Unsafe, '123'):
            m.run()
        self.os.open.assert_not_called()
        self.usb.ioctl.assert_not_called()

    def test_changed_hub_descriptor(self):
        self.os.fstat.return_value.st_rdev = os.makedev(189, 647)
        with self.assertRaises(m.Unsafe):
            m.run()
        self.usb.ioctl.assert_not_called()
        self.os.close.assert_called_once_with(42)

    def test_missing_camera_has_deadline(self):
        (m.USB/'6-1.2').unlink()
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


if __name__ == '__main__':
    unittest.main()
