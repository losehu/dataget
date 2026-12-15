"""Offline installation and rollback. All writes go to a private temporary root.
No host commands, system services, physical interfaces, cameras or SSH connections.
"""
import base64
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from deploy import layout, node, transaction
from deploy.tests.test_layout import pair

TAG = '20261214-121314-f1e2d3c4'


class SandboxJournal(transaction.Journal):
    def __init__(self, root):
        self.sandbox = root
        super().__init__(TAG, root / 'var/lib/piper-deploy', create=True)

    def path(self, path, *parts):
        path = Path(path, *parts)
        if path.is_absolute() and not path.is_relative_to(self.sandbox):
            path = self.sandbox / path.relative_to('/')
        if not path.resolve().is_relative_to(self.sandbox):
            raise AssertionError('outside test tree')
        return path

    def write(self, path, *args, **kwargs):
        return super().write(self.path(path), *args, **kwargs)

    def record(self, path):
        return super().record(self.path(path))


class OfflineRoot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.journal = SandboxJournal(self.root)
        self.path = self.journal.path
        self.plan = dict(pair(), link=base64.b64encode(b'X' * 32).decode())
        self.stage = self.journal.folder / 'stage'
        self.owner = os.getuid(), os.getgid()
        self.units = set()
        self.enabled = set()
        self.commands = []
        self.failing = None
        self.mock(node, 'Path', self.path)
        self.mock(node, 'RGB', self.path('/opt/piper-cat-rgb-uvc'))
        self.mock(node, 'run', self.fake_run)
        self.mock(node, 'camera_info', lambda stage: self.plan['cameras'])
        from deploy import deps
        self.mock(deps, 'system_files', lambda role, stage: {})
        self.mock(node.devices, 'scan', lambda: {
            'can': [self.plan['arm_can'], self.plan['cat_can']],
            'rndis': [dict(self.plan['rndis'], name='piperusb0')]})
        for func in ('chown', 'fchown'):
            self.mock(os, func, lambda *args: None)
        self.mock(node.subprocess, 'run', self.block)
        self.mock(node.subprocess, 'Popen', self.block)
        self.path('/proc').mkdir()
        self.path('/proc/cmdline').write_text('preempt=full')
        self.path('/mnt').mkdir()
        node.RGB.mkdir(parents=True)

    def mock(self, obj, name, replacement):
        mock = patch.object(obj, name, replacement)
        mock.start()
        self.addCleanup(mock.stop)

    def block(self, *args, **kwargs):
        self.fail('attempted to launch a real command')

    def fake_run(self, *args, **kwargs):
        args = tuple(map(str, args))
        self.commands.append(args)
        if args == self.failing:
            raise RuntimeError('simulated failure')
        if args[0] == 'systemctl':
            action, unit = args[1], args[-1]
            if action == 'is-active':
                return 'active' if unit in self.units else 'inactive'
            if action == 'is-enabled':
                return 'enabled' if unit in self.enabled else 'disabled'
            if action == 'enable':
                self.enabled.add(unit)
            if action == 'disable':
                self.enabled.discard(unit)
            if action in ('start', 'restart'):
                self.units.add(unit)
            if action == 'stop':
                self.units.discard(unit)
            if action == 'show':
                return 'success'
        if args[0] == node.PY and 'register' in args:
            (node.RGB / 'cameras.json').write_text('{"registered":true}')
        return ''

    def home(self, role):
        return self.path(self.plan[role + '_home'])

    def install(self, role):
        home = self.home(role)
        home.mkdir(exist_ok=True, parents=True)
        layout.stage_sources(role, self.stage)
        return node.write_install(self.journal, role, self.plan, self.stage, home, self.owner)


class InstallationTests(OfflineRoot):
    def test_gadget_requires_real_carrier_and_usb3(self):
        controller = self.path('/sys/kernel/config/usb_gadget/rockchip/UDC')
        controller.parent.mkdir(parents=True)
        controller.write_text('fc000000.usb\n')
        base = self.path('/sys/class/udc/fc000000.usb')
        base.mkdir(parents=True)
        (base/'state').write_text('not attached\n')
        (base/'current_speed').write_text('UNKNOWN\n')
        with patch.object(node.time,'sleep'), self.assertRaisesRegex(RuntimeError,'OTG'):
            node.check_gadget_link()
        link = self.path('/sys/kernel/debug/usb/fc000000.usb/link_state')
        link.parent.mkdir(parents=True)
        link.write_text('Compliance\n')
        (base/'current_speed').write_text('super-speed\n')
        with patch.object(node.time,'sleep'), self.assertRaisesRegex(RuntimeError,'Compliance'):
            node.check_gadget_link()
        (base/'state').write_text('configured\n')
        (base/'current_speed').write_text('UNKNOWN\n')
        with patch.object(node.time,'sleep'), self.assertRaisesRegex(RuntimeError,'协商速率'):
            node.check_gadget_link()
        (base/'current_speed').write_text('high-speed\n')
        with self.assertRaisesRegex(RuntimeError,'USB 2.0'):
            node.check_gadget_link()
        (base/'current_speed').write_text('super-speed\n')
        node.check_gadget_link()

    def test_preinstall_cannot_overwrite_an_existing_pair(self):
        home=self.home('cat')
        folder=home/layout.NODE
        folder.mkdir(parents=True)
        (folder/'link.key').write_bytes(b'X'*32)
        with self.assertRaisesRegex(RuntimeError,'已有配置'):
            node.check_new('cat',home)
        self.assertEqual((folder/'link.key').read_bytes(), b'X'*32)

    def test_bullseye_oneshot_does_not_immediately_stop_rndis(self):
        version=self.path('/etc/debian_version')
        version.parent.mkdir(parents=True,exist_ok=True)
        version.write_text('11.11\n')
        unit=self.path('/lib/systemd/system/usbdevice.service')
        unit.parent.mkdir(parents=True)
        unit.write_text('[Service]\nType=forking\nExecStart=/usr/bin/usbdevice start\n')
        node.configure_gadget_service(self.journal)
        drop=self.path('/etc/systemd/system/usbdevice.service.d/90-piper-rndis.conf')
        self.assertIn('RemainAfterExit=yes',drop.read_text())
        self.assertIn(('systemctl','daemon-reload'),self.commands)
        self.assertNotIn(('systemctl','restart','usbdevice'),self.commands)

    def test_cat_gadget_bootstrap_requires_management_connection(self):
        with self.assertRaisesRegex(RuntimeError, '临时'):
            node.network(self.journal, 'cat', {})
        self.assertNotIn(('systemctl', 'restart', 'usbdevice'), self.commands)
        def bootstrap(*args, **kwargs):
            if args == ('systemctl', 'restart', 'usbdevice'):
                self.path('/sys/class/net/usb0').mkdir(parents=True)
            if args[:2] == ('ip', '-4'):
                return '192.168.56.1/24'
            return self.fake_run(*args, **kwargs)
        self.mock(node, 'run', bootstrap)
        self.assertEqual(node.network(self.journal, 'cat', {'management': True}),
                         {'address': '192.168.56.1'})
        self.assertEqual(self.path('/etc/init.d/.usb_config').read_text().strip(), 'usb_rndis_en')
        self.assertNotIn(('systemctl', 'restart', 'NetworkManager'), self.commands)
        self.assertNotIn(('systemctl', 'stop', 'usbdevice'), self.commands)

    def test_arm_renames_only_selected_usb_and_rejects_gateway(self):
        selected = []
        self.mock(node.devices, 'bind_rndis', selected.append)
        self.path('/sys/class/net/piperusb0').mkdir(parents=True)
        route = dict(dev='piperusb0', prefsrc='192.168.56.100')
        def routing(*args, **kwargs):
            if args[:2] == ('ip', '-4'):
                return '192.168.56.100/24'
            if args[:4] == ('ip', '-j', 'route', 'get'):
                return json.dumps([route])
            return self.fake_run(*args, **kwargs)
        self.mock(node, 'run', routing)
        node.network(self.journal, 'arm', self.plan)
        self.assertEqual(selected, [self.plan['rndis']['serial']])
        self.assertEqual(self.journal.meta['network']['old_name'], self.plan['rndis']['name'])
        route['gateway'] = '192.168.56.254'
        with self.assertRaisesRegex(RuntimeError, '路由'):
            node.network(self.journal, 'arm', self.plan)

    def test_arm_install_then_undo_from_reloaded_journal(self):
        home = self.home('arm')
        app = home / layout.DOOR
        app.mkdir(parents=True)
        old = app / 'config.json'
        original = b'{"follow_preset":"standard","leader_gripper_closed_raw":-9000}'
        old.write_bytes(original)
        old.chmod(0o640)
        tuning = app / 'mit_assist_filtered.json'
        tuning.write_bytes(b'{"custom":true}')
        self.units.add('piper-arm-rt')
        self.enabled.add('piper-arm-rt')
        self.install('arm')
        self.assertEqual(self.journal.meta['status'], 'applied')
        self.assertEqual(layout.json_at(old)['follow_preset'], 'standard')
        link = home / layout.SHARED / 'link.key'
        self.assertEqual(link.read_bytes(), b'X' * 32)
        self.assertEqual(stat.S_IMODE(link.stat().st_mode), 0o600)
        self.assertEqual(self.enabled, set(layout.SERVICES['arm']) | set(node.timesync.units('arm')))
        self.assertTrue(node.verify('arm', home)['verified'])
        self.assertFalse(any('home_planner' in str(c) for c in self.commands))
        self.journal.finish('installed')
        # Simulate a later process, using persisted metadata instead of in-memory state.
        state = transaction.Journal(TAG, self.journal.root)
        node.undo(state)
        self.assertEqual(transaction.history(state.root), [(TAG, 'reverted')])
        self.assertEqual(old.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(old.stat().st_mode), 0o640)
        self.assertEqual(tuning.read_bytes(), b'{"custom":true}')
        self.assertFalse(link.exists())
        self.assertFalse(self.path('/etc/piper/can.json').exists())
        self.assertEqual(self.units, {'piper-arm-rt'})
        self.assertEqual(self.enabled, {'piper-arm-rt'})

    def test_cat_partial_install_restores_access_services_and_data(self):
        home = self.home('cat')
        auth = home / '.ssh/authorized_keys'
        auth.parent.mkdir(parents=True)
        auth.write_text('prior-operator\n')
        sample = home / layout.DATA / 'raw/episode.hdf5'
        sample.parent.mkdir(parents=True)
        sample.write_bytes(b'untouched episode data')
        camera = node.RGB / 'cameras.json'
        camera.write_text('{"old":1}')
        self.units.update({'usbdevice', 'piper-cat-video'})
        self.enabled.update({'usbdevice', 'piper-cat-video'})
        node.backup_units(self.journal, ['usbdevice'])
        node.pause_video(self.journal)
        self.assertNotIn('piper-cat-video', self.units)
        self.failing = ('systemctl', 'restart', 'piper-cat-video')
        with self.assertRaisesRegex(RuntimeError, 'simulated failure'):
            self.install('cat')
        self.assertIn(self.plan['archive_pub'], auth.read_text())
        self.assertEqual((home / layout.NODE / 'link.key').read_bytes(), b'X' * 32)
        self.assertEqual(self.journal.meta['status'], 'preparing')
        self.failing = None
        node.undo(self.journal)
        self.assertEqual(auth.read_text(), 'prior-operator\n')
        self.assertEqual(sample.read_bytes(), b'untouched episode data')
        self.assertEqual(camera.read_text(), '{"old":1}')
        self.assertFalse((home / layout.NODE / 'link.key').exists())
        self.assertEqual(self.units, {'usbdevice', 'piper-cat-video'})
        self.assertEqual(self.enabled, self.units)
        self.assertNotIn(('systemctl', 'stop', 'usbdevice'), self.commands)

    def test_identity_change_prevents_install_before_service_stop(self):
        self.mock(node.devices, 'scan', lambda: {'can': [], 'rndis': []})
        with self.assertRaisesRegex(RuntimeError, 'USB-CAN'):
            self.install('arm')
        self.assertFalse(self.journal.meta['files'])
        self.assertFalse(self.commands)

    def test_rebind_does_not_touch_services_keys_or_camera_history(self):
        home = self.home('arm')
        cfg = home / layout.DOOR / 'config.json'
        cfg.parent.mkdir(parents=True)
        cfg.write_text('{"follow_preset":"standard","default_task":"existing","leader":"kept_can"}')
        link = home / layout.SHARED / 'link.key'
        link.parent.mkdir()
        link.write_bytes(b'K' * 32)
        self.plan.update(rebind=True, mode=[640, 480, 30])
        self.install('arm')
        self.assertEqual(link.read_bytes(), b'K' * 32)
        new = layout.json_at(cfg)
        self.assertEqual(new['default_task'], 'existing')
        self.assertEqual(new['width'], 640)
        self.assertEqual(new['leader'], 'kept_can')
        self.assertNotIn('adapter_serials', new)
        self.assertEqual(new['cameras'][0]['serial'], self.plan['cameras'][0]['serial'])
        self.assertFalse(self.journal.meta['services'])
        self.assertTrue(all(Path(p).name == 'config.json'
                            for p in self.journal.meta['files']))
        self.assertFalse(any(c[0] == 'systemctl' and c[1] in ('stop', 'restart') for c in self.commands))


class JournalTests(OfflineRoot):
    def test_atomic_failure_retains_preexisting_bytes(self):
        path = self.root / 'original'
        path.write_bytes(b'old')
        with patch.object(transaction.os, 'replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                transaction.atomic(path, b'broken')
        self.assertEqual(path.read_bytes(), b'old')
        self.assertFalse(list(self.root.glob('.piper-*')))

    def test_changed_authorized_keys_reject_undo_before_stopping_services(self):
        auth = self.root / 'authorized_keys'
        auth.write_text('old')
        self.journal.write(auth, 'managed')
        self.journal.write(auth, 'managed twice')
        self.journal.meta['services']['piper-cat-video'] = dict(active=True, enabled=True)
        auth.write_text('new operator change')
        with self.assertRaises(RuntimeError):
            node.undo(self.journal)
        self.assertEqual(auth.read_text(), 'new operator change')
        self.assertFalse(self.commands)
        auth.write_text('managed twice')
        self.journal.restore()
        self.assertEqual(auth.read_text(), 'old')

    def test_reject_corrupt_or_redirected_backup(self):
        target = self.root / 'target'
        target.write_text('before')
        self.journal.write(target, 'after')
        backup = self.journal.folder / self.journal.meta['files'][str(target)]['backup']
        backup.write_text('damaged')
        with self.assertRaises(RuntimeError):
            self.journal.restore()
        self.assertEqual(target.read_text(), 'after')
        redirect = self.root / 'link'
        redirect.symlink_to(target)
        with self.assertRaises(ValueError):
            self.journal.write(redirect, 'wrong destination')
        with self.assertRaises(ValueError):
            transaction.Journal('../outside', self.journal.root, create=True)
        self.assertEqual(target.read_text(), 'after')


if __name__ == '__main__':
    unittest.main()
