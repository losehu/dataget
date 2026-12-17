"""Simulate USB enumeration, a stalled eject and a healthy AP without touching hardware."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from deploy import arm_radio as radio, radio_setup as setup, transaction


class ArmRadioTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        for module, names in ((radio, ('USB', 'NET', 'BLOCK', 'MOUNTS', 'BIND')),
                              (setup, ('UNIT', 'PROGRAM', 'RULE'))):
            edits = patch.multiple(module, **{k: self.base/k for k in names})
            edits.start()
            self.addCleanup(edits.stop)
        for d in (radio.USB, radio.NET, radio.BLOCK):
            d.mkdir()
        radio.MOUNTS.write_text('')
        radio.BIND.write_text('')
        self.port = radio.USB/'1-4'
        self.iface = self.port/'1-4:1.0'
        self.iface.mkdir(parents=True)
        (self.iface/'bInterfaceClass').write_text('08')
        self.mode(radio.CD)
        for k, v in [('product','Aic MSC'), ('busnum','1'), ('devnum','7')]:
            (self.port/k).write_text(v)
        self.command = self.mock(radio, 'command')
        self.sleep = self.mock(radio.time, 'sleep')
        output = redirect_stdout(StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def mock(self, obj, name):
        p = patch.object(obj, name)
        self.addCleanup(p.stop)
        return p.start()

    def mode(self, kind):
        for k, v in zip(('idVendor','idProduct'), kind.split(':')):
            (self.port/k).write_text(v)

    def disk(self, read_only='1'):
        device = self.iface/'sda'
        (device/'holders').mkdir(parents=True)
        (device/'ro').write_text(read_only)
        (device/'size').write_text('7392')
        (device/'dev').write_text('8:0')
        (radio.BLOCK/'sda').symlink_to(device)

    def online(self, parent=None):
        self.mode(radio.RADIO)
        net = radio.NET/'wlx1'
        (net/'phy80211').mkdir(parents=True)
        (net/'device').symlink_to(parent or self.port)

    def test_detached_storage_rebind_then_retry_despite_exit_zero(self):
        def tick(_):
            if radio.BIND.read_text() and not (radio.BLOCK/'sda').exists():
                self.disk()
        def switch(*args):
            self.assertEqual(radio.BIND.read_text(), '1-4:1.0')
            if self.command.call_count == 2:
                self.online()
        self.sleep.side_effect = tick
        self.command.side_effect = switch
        radio.initialize()
        eject = call(radio.SWITCH, '-K', '-v', '0xa69c', '-p', '0x5723', '-b', '1', '-g', '7')
        self.assertEqual(self.command.call_args_list, [eject, eject])

    def test_mounted_partition_even_when_disk_itself_is_unmounted(self):
        self.disk()
        part = self.iface/'sda/sda1'
        (part/'holders').mkdir(parents=True)
        (part/'dev').write_text('8:1')
        (part/'partition').write_text('1')
        (radio.BLOCK/'sda1').symlink_to(part)
        radio.MOUNTS.write_text('34 0 8:1 / /media/sda1 ro - vfat /dev/sda1 ro\n')
        with self.assertRaisesRegex(RuntimeError, '挂载'):
            radio.initialize()
        self.command.assert_not_called()

    def test_no_eject_of_writable_disk_or_different_device(self):
        self.disk('0')
        self.assertFalse(radio.disk_ready(self.port))
        (self.port/'product').write_text('Flash disk')
        with self.assertRaisesRegex(RuntimeError, '身份'):
            radio.initialize()
        self.command.assert_not_called()

    def test_new_usb_address_aborts_retry(self):
        self.sleep.side_effect = lambda _: (self.port/'devnum').write_text('8')
        with self.assertRaisesRegex(RuntimeError, '编号'):
            radio.initialize()
        self.command.assert_not_called()

    def test_never_bind_or_eject_healthy_radio(self):
        self.online()
        radio.initialize()
        self.assertEqual(radio.interface(self.port), 'wlx1')
        self.assertEqual(radio.BIND.read_text(), '')
        self.command.assert_not_called()

    def test_loader_reenumerates_at_same_port(self):
        self.mode(radio.LOADER)
        self.sleep.side_effect = lambda _: self.online(self.iface)
        radio.initialize()
        self.command.assert_not_called()

    def test_silent_failure_is_bounded(self):
        self.disk()
        with self.assertRaisesRegex(RuntimeError, '原 USB'):
            radio.initialize()
        self.assertEqual(self.command.call_count, 3)

    def test_ambiguity_and_explicit_other_radio(self):
        (radio.NET/'other').mkdir()
        self.assertIsNone(setup.target('other'))
        other = radio.USB/'2-1.3'
        other.mkdir()
        (other/'idVendor').write_text('368b')
        (other/'idProduct').write_text('8d85')
        with self.assertRaisesRegex(RuntimeError, '多个'):
            radio.initialize()
        self.command.assert_not_called()

    def test_legacy_rule_backup_udev_install_and_rollback(self):
        self.online()
        setup.RULE.write_text(setup.LEGACY + '\n')
        journal = transaction.Journal('20261217-120000-01234567', root=self.base/'backup', create=True)
        run = Mock(return_value='ok')
        owner = (self.base.stat().st_uid, self.base.stat().st_gid)
        # Simulate root-owned writes with this test user's uid.
        def write(path, payload, mode, _owner):
            transaction.Journal.write(journal, path, payload, mode, owner)
        with patch.object(journal, 'write', side_effect=write), \
                patch('deploy.node.backup_units'), patch.object(setup.deps, 'ensure_ap80') as deps, \
                patch.object(setup.wifi, 'scan', return_value=[dict(name='wlx1')]), \
                patch.object(setup.wifi, 'usable', return_value=True):
            self.assertEqual(setup.prepare(journal,run,'/offline'), 'wlx1')
            deps.assert_called_once_with('/offline', aic=True)
        self.assertIn('SYSTEMD_WANTS', setup.RULE.read_text())
        self.assertNotIn('RUN+=', setup.RULE.read_text())
        self.assertIn('multi-user.target', setup.UNIT.read_text())
        self.assertIn(call('systemctl','enable',setup.SERVICE), run.call_args_list)
        self.assertFalse(any('restart' in c.args for c in run.call_args_list))
        journal.restore()
        self.assertEqual(setup.RULE.read_text(), setup.LEGACY + '\n')
        self.assertFalse(setup.UNIT.exists() or setup.PROGRAM.exists())

    def test_foreign_rule_not_overwritten(self):
        setup.RULE.write_text('unrelated')
        journal = Mock()
        with self.assertRaisesRegex(RuntimeError, '未覆盖'):
            setup.install(journal, Mock(), self.port)
        journal.write.assert_not_called()

    def test_cat_install_only_for_paired_port_and_no_live_network_restart(self):
        self.online()
        mac, bssid = '02:11:22:33:44:55', '02:44:55:66:77:88'
        (radio.NET/'wlx1/address').write_text(mac)
        program, unit = self.base/'cat-boot', self.base/'cat.service'
        journal, run = Mock(), Mock()
        with patch.multiple(setup, CAT_PROGRAM=program, CAT_UNIT=unit), \
                patch.multiple(setup.cat_wifi_boot, USB=radio.USB, NET=radio.NET), \
                patch('deploy.node.backup_units') as backup:
            self.assertFalse(setup.install_cat(journal, run, 'other', mac, bssid))
            journal.write.assert_not_called()
            unit.write_text('foreign')
            with self.assertRaisesRegex(RuntimeError, '未覆盖'):
                setup.install_cat(journal, run, 'wlx1', mac, bssid)
            unit.unlink()
            self.assertTrue(setup.install_cat(journal, run, 'wlx1', mac, bssid))
            backup.assert_called_once_with(journal, [setup.CAT_SERVICE])
            self.assertEqual(journal.write.call_count, 2)
            self.assertIn('wlx1 ' + mac + ' ' + bssid, journal.write.call_args.args[1])
            self.assertEqual(run.call_args_list, [call('systemctl','daemon-reload'),
                                                  call('systemctl','enable',setup.CAT_SERVICE)])
