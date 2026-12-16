"""Private synthetic files only. No package, module, USB or network commands."""
import hashlib
import io
from pathlib import Path
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from deploy import wifi_driver as wd


class DriverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = self.base = Path(tmp.name).resolve()
        paths = dict(USB='usb', BLOCK='block', NET='net', MOUNTS='mountinfo', CD_MOUNT='media',
                     LOADED='loaded', KDIR='modules', FIRMWARE='firmware', SOURCE='src', RULE='74-rule',
                     POWER='74-power.conf')
        p = patch.multiple(wd, **{k:base/v for k,v in paths.items()})
        p.start()
        self.addCleanup(p.stop)
        for path in (wd.BLOCK, wd.NET, wd.CD_MOUNT, wd.FIRMWARE, wd.SOURCE):
            path.mkdir()
        wd.MOUNTS.write_text('')
        self.port = wd.USB/'2-1.3'
        self.port.mkdir(parents=True)
        self.set_id(wd.LOADER)
        self.files = {'driver':('Makefile', b'no-op'), 'firmware':('aic.bin', b'firmware')}
        pins = {}
        for key, (name, data) in self.files.items():
            folder = wd.SOURCE if key == 'driver' else wd.FIRMWARE
            (folder/name).write_bytes(data)
            digest = hashlib.sha256(name.encode()+b'\0'+hashlib.sha256(data).digest())
            pins[key] = (1, digest.hexdigest())
        pin = patch.object(wd, 'PINS', pins)
        pin.start()
        self.addCleanup(pin.stop)
        self.archive = wd.prepare(base/'out')
        (wd.FIRMWARE/'aic.bin').unlink()
        self.journal = Mock(folder=base)
        self.run = Mock(return_value='')

    def set_id(self, value):
        for name, part in zip(('idVendor', 'idProduct'), value.split(':')):
            (self.port/name).write_text(part)

    def test_package_both_ends_verify_hash_before_effects(self):
        self.assertEqual(self.archive.name, 'wifi-driver.tar.gz')
        self.assertEqual(self.archive.stat().st_mode & 0o777, 0o600)
        self.assertEqual(wd._verified(self.archive)['driver'][Path('Makefile')], b'no-op')
        (wd.FIRMWARE/'aic.bin').write_bytes(b'other')
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            wd.prepare(self.base)
        self.assertFalse((self.base/wd.ARCHIVE).exists())
        with patch.dict(wd.PINS, firmware=(1, 'x'*64)):
            with self.assertRaisesRegex(ValueError, 'SHA256'):
                wd.install(self.journal, self.archive, self.run)
        self.assertFalse(self.journal.mock_calls or self.run.mock_calls)

    def test_hostile_archive_has_no_write_or_build_path(self):
        for name, kind in [('driver/../evil', tarfile.REGTYPE), ('/etc/bad', tarfile.REGTYPE),
                           ('driver/Makefile', tarfile.SYMTYPE), ('driver/Makefile', tarfile.REGTYPE)]:
            with tarfile.open(self.archive, 'w:gz') as tf:
                for _ in range(2):
                    info = tarfile.TarInfo(name)
                    info.type = kind
                    tf.addfile(info, io.BytesIO())
            with self.assertRaisesRegex(ValueError, '非法文件'):
                wd.install(self.journal, self.archive, self.run)
        self.assertFalse(self.journal.mock_calls or self.run.mock_calls)
        self.assertFalse((self.base/'evil').exists())

    def test_identify_only_one_real_port_and_supported_adapter(self):
        self.assertTrue(wd.available())
        self.set_id('ffff:5723')
        self.assertFalse(wd.available())
        self.set_id(wd.CD)
        (wd.USB/'2-1.3:1.0').symlink_to(self.port)
        self.assertTrue(wd.available())
        (wd.USB/'3-1').symlink_to(self.port)
        self.assertFalse(wd.available())

    def test_mount_must_resolve_to_adapter_read_only_setup_disk(self):
        disk = self.port/'block/sda/sda1'
        disk.mkdir(parents=True)
        (disk/'dev').write_text('8:1')
        (wd.BLOCK/'sda1').symlink_to(disk)
        line = f'40 31 8:1 / {wd.CD_MOUNT} ro,nosuid - iso9660 /dev/sda1 ro\n'
        wd.MOUNTS.write_text(line)
        with self.assertRaises(RuntimeError):
            wd._mounted_cd(self.port)
        (wd.CD_MOUNT/'Setup.exe').touch()
        self.assertEqual(wd._mounted_cd(self.port), wd.CD_MOUNT)
        for bad in (line.replace('ro,', 'rw,'), line+line, line.replace('sda1', 'sdb1')):
            wd.MOUNTS.write_text(bad)
            with self.assertRaises(RuntimeError):
                wd._mounted_cd(self.port)
        wd.MOUNTS.write_text(line.replace('8:1','8:2'))
        self.assertIsNone(wd._mounted_cd(self.port))

    def test_compat_only_in_driver_sources(self):
        old = b'timer_delete_sync(t); if (in_hardirq()) a(hdr->addr2, -1, GFP_ATOMIC);'
        self.assertEqual(wd._compat(Path('aic8800_fdrv/rwnx_rx.c'), old),
                         b'del_timer_sync(t); if (in_irq()) a(hdr->addr2, GFP_ATOMIC);')
        self.assertEqual(wd._compat(Path('aic_load_fw/example.c'), old), old)

    def install(self):
        with patch.object(wd.os, 'uname', return_value=SimpleNamespace(machine='aarch64', release=wd.KERNEL)), \
             patch.object(wd.os, 'access', return_value=True), patch.object(wd.time,'sleep'), \
             patch.object(wd, '_build', return_value={n:n.encode() for n in wd.MODULES}):
            return wd.install(self.journal, self.archive, self.run)

    def test_refuse_external_module_and_conflicting_firmware(self):
        self.run.return_value = '/lib/modules/example/kernel/aic_load_fw.ko'
        with self.assertRaisesRegex(RuntimeError, '已有其他无线驱动'):
            self.install()
        self.run.return_value = ''
        (wd.FIRMWARE/'aic.bin').write_bytes(b'in use')
        with self.assertRaisesRegex(RuntimeError, '已有无线网卡固件'):
            self.install()
        self.assertFalse(self.journal.mock_calls)
        self.assertTrue(all(c.args[0] == 'modinfo' for c in self.run.call_args_list))

    def test_install_journals_only_new_files_and_switches_specific_adapter(self):
        self.set_id(wd.CD)
        net = wd.NET/'wlan0'
        (net/'wireless').mkdir(parents=True)
        (net/'device').symlink_to(self.port/'2-1.3:1.0')
        def commands(*args, **kwargs):
            if args[0] == wd.MODE_SWITCH:
                self.assertEqual(args[1:], ('-K','-Q','-v','0xa69c','-p','0x5723'))
                self.set_id(wd.LOADER)
            if args == ('modprobe', 'aic_load_fw'):
                self.set_id(wd.RADIO)
            return ''
        self.run.side_effect = commands
        self.assertEqual(self.install(), 'wlan0')
        self.assertEqual({c.args[0].name for c in self.journal.write.call_args_list},
                         {wd.RULE.name, wd.POWER.name, 'aic.bin', 'aic_load_fw.ko', 'aic8800_fdrv.ko'})
        self.assertEqual([c.args[0] for c in self.run.call_args_list],
                         ['modinfo','modinfo','depmod',wd.MODE_SWITCH,'modprobe','modprobe',
                          'udevadm','udevadm'])
        self.assertIn('ATTRS{idProduct}=="5723"', wd.RULE_TEXT)


if __name__ == '__main__':
    unittest.main()
