"""Synthetic Ubuntu sysfs, GRUB menu, service manager and real temporary Journal."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deploy import preempt
from deploy.transaction import Journal


RELEASE = '6.8.0-64-generic'
OLD = ('\tlinux /boot/vmlinuz-' + RELEASE + ' root=UUID=abc ro quiet splash\n'
       '\tlinux /boot/vmlinuz-' + RELEASE + ' root=UUID=abc ro recovery nomodeset\n')
FULL = OLD.replace('ro quiet', 'ro preempt=full quiet')
TAG = '20261214-123456-1a2b3c4d'


class PreemptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.journal = Journal(TAG, self.root / 'state', create=True)
        machine = patch.object(preempt.platform, 'machine', return_value='x86_64')
        self.machine = machine.start()
        self.addCleanup(machine.stop)
        self.write('/etc/os-release', 'ID=ubuntu\nVERSION_ID="24.04"')
        self.write(preempt.RELEASE, RELEASE)
        self.write(preempt.BOOT, '00000000-0000-0000-0000-000000000001')
        self.write('/boot/config-' + RELEASE, 'CONFIG_PREEMPT_DYNAMIC=y\nCONFIG_PREEMPT_VOLUNTARY=y')
        self.write('/proc/cmdline', 'root=UUID=abc ro quiet')
        self.write(preempt.LOCKDOWN, 'none [integrity] confidentiality')
        self.write(preempt.EFI, b'\x06\0\0\0\x01')
        self.write('/etc/default/grub', 'GRUB_CMDLINE_LINUX_DEFAULT="quiet splash"')
        self.write('/usr/sbin/update-grub', '')
        self.write('/usr/bin/grub-script-check', '')
        self.write(preempt.GRUB, OLD)
        self.commands = []
        self.menu = FULL

    def path(self, p):
        return self.root / p.lstrip('/')

    def write(self, p, value):
        path = self.path(p)
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(value, bytes):
            path.write_bytes(value)
        else:
            path.write_text(value)

    def command(self, *args, **kwargs):
        self.commands.append(args)
        if args == ('update-grub',):
            self.write(preempt.GRUB, self.menu if self.path(preempt.DROP).exists() else OLD)
        elif args == ('grub-script-check', str(self.path(preempt.GRUB))):
            if self.path(preempt.GRUB).read_text() == 'syntax error':
                raise RuntimeError('syntax')
        elif args == ('systemctl', 'restart', preempt.UNIT):
            self.write(preempt.DEBUG, 'none voluntary (full)')
        elif args not in (('systemctl', 'enable', preempt.UNIT), ('systemctl', 'disable', preempt.UNIT)):
            self.fail('Unexpected command ' + str(args))

    def apply(self):
        return preempt.apply(self.journal, self.command, path=self.path)

    def verify(self):
        return preempt.verify(path=self.path)

    def test_lockdown_dropin_boot_and_revert(self):
        self.journal.meta['services'][preempt.UNIT] = dict(enabled=True, active=False)
        initial = self.path('/etc/default/grub').read_bytes()
        result = self.apply()
        self.assertTrue(result['secure_boot'])
        self.assertEqual(result['lockdown'], 'integrity')
        self.assertEqual(result['state'], 'reboot_required')
        self.assertFalse(result['active'])
        self.assertTrue(result['needs_reboot'])
        drop = self.path(preempt.DROP)
        self.assertIn('GRUB_CMDLINE_LINUX_DEFAULT="${GRUB_CMDLINE_LINUX_DEFAULT:-} preempt=full"', drop.read_text())
        self.assertNotIn('lockdown=', drop.read_text())
        self.assertEqual(self.path('/etc/default/grub').read_bytes(), initial)
        self.assertIn(('systemctl', 'disable', preempt.UNIT), self.commands)
        self.assertEqual(self.apply(), result)
        self.assertEqual(self.commands.count(('update-grub',)), 1)
        self.write(preempt.BOOT, '00000000-0000-0000-0000-000000000002')
        self.assertEqual(self.verify()['state'], 'failed')
        self.write('/proc/cmdline', 'root=UUID=abc preempt=full ro quiet')
        self.assertTrue(self.verify()['active'])
        self.assertTrue(self.apply()['active'])
        self.assertEqual(self.commands.count(('update-grub',)), 1)
        reloaded = Journal(TAG, self.journal.root)
        preempt.precheck(reloaded, path=self.path)
        reloaded.restore()
        preempt.after_restore(reloaded, self.command, path=self.path)
        self.assertFalse(drop.exists())
        self.assertEqual(self.commands.count(('update-grub',)), 2)
        self.assertEqual(self.path(preempt.GRUB).read_text(), OLD)
        self.assertEqual(self.path(preempt.EFI).read_bytes(), b'\x06\0\0\0\x01')

    def test_efi_or_lockdown_selects_grub(self):
        self.path(preempt.EFI).unlink()
        self.write(preempt.LOCKDOWN, 'none integrity [confidentiality]')
        self.assertEqual(self.apply()['method'], 'grub')
        self.assertIsNone(self.verify()['secure_boot'])

    def test_secure_boot_with_no_lockdown_file(self):
        self.path(preempt.LOCKDOWN).unlink()
        self.assertTrue(self.apply()['needs_reboot'])
        self.assertFalse(any(c[0] == 'systemctl' for c in self.commands))

    def test_ordinary_kernel_switches_and_restores_only_same_boot(self):
        self.write(preempt.EFI, b'\x06\0\0\0\x00')
        self.write(preempt.LOCKDOWN, '[none] integrity confidentiality')
        self.write(preempt.DEBUG, 'none (voluntary) full')
        self.assertEqual(self.apply()['method'], 'service')
        self.assertTrue(self.verify()['active'])
        self.assertFalse(self.path(preempt.DROP).exists())
        self.assertEqual(self.commands, [('systemctl', 'enable', preempt.UNIT),
                                         ('systemctl', 'restart', preempt.UNIT)])
        self.journal.restore()
        preempt.after_restore(self.journal, self.command, path=self.path)
        self.assertEqual(self.path(preempt.DEBUG).read_text().strip(), 'voluntary')
        self.write(preempt.DEBUG, 'none voluntary (full)')
        self.write(preempt.BOOT, '00000000-0000-0000-0000-000000000002')
        preempt.after_restore(self.journal, self.command, path=self.path)
        self.assertEqual(self.path(preempt.DEBUG).read_text(), 'none voluntary (full)')

    def test_effective_mode_has_priority(self):
        self.write('/proc/cmdline', 'quiet preempt=full')
        self.assertTrue(self.apply()['active'])
        self.write(preempt.DEBUG, 'none (voluntary) full')
        self.assertFalse(self.apply()['active'])
        self.write(preempt.DEBUG, 'none voluntary (full)')
        self.assertTrue(self.apply()['active'])
        self.assertFalse(self.commands)

    def test_statically_preemptible_and_unsupported_kernels(self):
        self.write('/boot/config-' + RELEASE, 'CONFIG_PREEMPT=y')
        self.assertTrue(self.apply()['active'])
        self.write('/boot/config-' + RELEASE, 'CONFIG_PREEMPT_VOLUNTARY=y')
        self.write('/proc/cmdline', 'preempt=full')
        self.assertEqual(self.apply()['state'], 'unsupported')
        self.assertFalse(self.commands)

    def test_unsupported_host_or_absent_bootloader(self):
        self.machine.return_value = 'aarch64'
        self.assertEqual(self.apply()['state'], 'unsupported')
        self.machine.return_value = 'x86_64'
        self.path('/usr/bin/grub-script-check').unlink()
        self.assertEqual(self.apply()['state'], 'unsupported')
        self.assertFalse(self.commands)

    def test_existing_operator_parameters_never_overwritten(self):
        self.write(preempt.GRUB, OLD.replace('quiet', 'preempt=voluntary quiet'))
        self.assertEqual(self.apply()['state'], 'unsupported')
        self.write(preempt.GRUB, FULL)
        self.assertTrue(self.apply()['needs_reboot'])
        self.write(preempt.DROP, '# operator file')
        self.assertEqual(self.apply()['state'], 'unsupported')
        self.assertEqual(self.path(preempt.DROP).read_text(), '# operator file')
        self.assertFalse(self.commands)

    def test_conflicts_and_fake_parameters(self):
        self.write('/proc/cmdline', 'preempt=full preempt=none')
        self.assertEqual(self.apply()['state'], 'failed')
        self.write('/proc/cmdline', 'nopreempt=full -- preempt=full')
        self.assertFalse(self.verify()['active'])
        self.assertFalse(self.commands)

    def test_bad_generated_menus_are_recovered(self):
        for menu in ('syntax error', OLD, '', FULL.replace('preempt=full', 'nopreempt=full'),
                     FULL.replace('preempt=full', 'preempt=full preempt=none'),
                     FULL.replace('preempt=full', '-- preempt=full')):
            with self.subTest(menu=menu):
                self.menu = menu
                self.commands.clear()
                with self.assertRaisesRegex(RuntimeError, '已移除'):
                    self.apply()
                self.assertEqual(self.commands.count(('update-grub',)), 2)
                self.assertEqual(self.path(preempt.GRUB).read_text(), OLD)
                self.assertFalse(self.path(preempt.DROP).exists())

    def test_persistent_update_failure_not_masked(self):
        def unavailable(*args, **kwargs):
            raise RuntimeError('no disk')
        with self.assertRaisesRegex(RuntimeError, '请勿重启'):
            preempt.apply(self.journal, unavailable, path=self.path)
        self.assertFalse(self.path(preempt.DROP).exists())
        self.assertEqual(self.path(preempt.GRUB).read_text(), OLD)

    def test_stale_generated_menu_rejected_on_undo(self):
        self.apply()
        self.journal.restore()
        with self.assertRaisesRegex(RuntimeError, '请勿重启'):
            preempt.after_restore(self.journal, lambda *a, **kw: None, path=self.path)

    def test_service_success_without_effective_mode_is_failed(self):
        self.write(preempt.EFI, b'\x06\0\0\0\0')
        self.write(preempt.LOCKDOWN, '[none] integrity confidentiality')
        self.write(preempt.DEBUG, 'none (voluntary) full')
        calls = []
        result = preempt.apply(self.journal, lambda *a, **kw: calls.append(a), path=self.path)
        self.assertEqual(result['state'], 'failed')
        self.assertIn(('systemctl', 'disable', preempt.UNIT), calls)
        self.assertFalse(self.path(preempt.DROP).exists())

    def test_administrator_edits_prevent_rollback(self):
        self.apply()
        self.write(preempt.DROP, 'operator change')
        with self.assertRaises(RuntimeError):
            preempt.precheck(self.journal, path=self.path)
        self.assertEqual(self.path(preempt.DROP).read_text(), 'operator change')


if __name__ == '__main__':
    unittest.main()
