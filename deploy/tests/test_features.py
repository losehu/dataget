"""Incremental installation with isolated files, synthetic units and hidden Tk."""
import argparse
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from deploy import layout, node, preempt, session, timesync, transaction
from deploy.tests.test_node import OfflineRoot, TAG


class SupplementTests(OfflineRoot):
    def existing(self, role):
        home = self.home(role)
        cfg = home / layout.APP[role] / 'config.json'
        cfg.parent.mkdir(parents=True)
        cfg.write_bytes(b'{"cameras": [],"tuning": "custom"}\n')
        shared = home / (layout.SHARED if role == 'arm' else layout.NODE)
        shared.mkdir(exist_ok=True)
        (shared / 'link.key').write_bytes(b'Z' * 32)
        (shared / 'network.json').write_text('{"connection_profile":"usb_rndis"}')
        self.plan.update(key_digest=transaction.sha(b'Z' * 32), supplement=True)
        self.plan.pop('link')
        return home

    def test_pair_key_dispatch_is_independent_of_joystick_keys(self):
        user = self.plan['arm_user']
        account = Mock(pw_dir=self.plan['arm_home'], pw_uid=1000, pw_gid=1000)
        request = dict(user=user, role='arm', action='keys', tag=TAG, plan=self.plan)
        request['plan'] = dict(self.plan, arm_home=str(self.home('arm')))
        with patch.object(node.pwd, 'getpwnam', return_value=account), \
             patch.object(node, 'Journal', return_value=self.journal), \
             patch.object(node, 'idle'), patch.object(node,'keys',return_value={'ok': True}) as keys:
            self.assertEqual(node.execute(request), {'ok':True})
            keys.assert_called_once()

    def test_native_camera_install_never_requires_realsense_watcher(self):
        from deploy import cameras
        home = self.home('cat')
        ports = ('2-1.2', '2-1.1', '2-1.4')
        self.plan.update(cameras=[dict(cameras.DCXIN, usb_path=x, serial='dcxin-'+x,
                                       factory_serial='dcxin-'+x, usb_speed_mbps=5000) for x in ports],
                         assignments={'cam%d'%i:dict(factory_serial='dcxin-'+x)
                                      for i,x in enumerate(ports)}, mode=[1920,1200,30])
        marker=self.stage/'.piper-build/standard-uvc'
        marker.parent.mkdir(parents=True)
        marker.touch()
        watcher='piper-cat-rgb-uvc'
        f=self.path('/etc/systemd/system/'+watcher+'.service')
        f.parent.mkdir(parents=True)
        f.touch()
        self.units.add(watcher)
        self.enabled.add(watcher)
        self.install('cat')
        cfg=layout.json_at(home/layout.NODE/'config.json')
        self.assertEqual(cfg['camera_backend'],'remote_v4l2_mjpeg_passthrough')
        self.assertEqual(cfg['height'],1200)
        self.assertNotIn(watcher,self.units | self.enabled)
        self.assertNotIn(watcher,node.verify('cat',home)['services'])
        self.assertFalse(any('register' in cmd for cmd in self.commands))
        node.undo(self.journal)
        self.assertIn(watcher,self.units & self.enabled)

    def test_arm_only_adds_requested_features_and_reverts(self):
        home = self.existing('arm')
        app = home / layout.DOOR
        base = app / 'base_velocity.json'
        source = dict(enabled=False, source_command=['prior'], max_age_s=.12)
        base.write_text(json.dumps(source))
        (app / 'base_feed.py').touch()
        self.path(preempt.RELEASE).parent.mkdir(parents=True)
        self.path(preempt.RELEASE).write_text('test')
        self.path('/boot').mkdir()
        self.path('/boot/config-test').write_text('CONFIG_PREEMPT_DYNAMIC=y\n')
        self.plan['base'] = True
        info = node.supplement(self.journal, 'arm', self.plan, home, self.owner)
        self.assertEqual(info['preempt']['state'], 'active')
        self.assertEqual(layout.json_at(base), dict(source, enabled=True, require_for_record=True))
        self.assertEqual(self.units, {timesync.SERVER_UNIT})
        self.assertEqual(self.enabled, self.units)
        self.assertTrue(node.feature_result('arm')['time_ready'])
        self.assertEqual((app / 'config.json').read_bytes(), b'{"cameras": [],"tuning": "custom"}\n')
        self.assertEqual(len(self.path(timesync.KEY_PATH).read_bytes()), 32)
        self.assertNotEqual(self.path(timesync.KEY_PATH).read_bytes(), b'Z' * 32)
        self.assertFalse(any(cmd[0] in ('nmcli', 'udevadm', 'update-grub') for cmd in self.commands))
        node.undo(self.journal)
        self.assertFalse(self.units or self.enabled)
        self.assertFalse(self.path(timesync.KEY_PATH).exists())
        self.assertFalse(self.path(timesync.PROGRAM).exists())
        self.assertEqual(layout.json_at(base), source)

    def test_cat_timer_keeps_capture_and_restores_previous_service(self):
        home = self.existing('cat')
        self.units.update(['piper-cat-node', 'piper-cat-video', timesync.TIMER_UNIT])
        originals = self.units.copy()
        file = self.path(timesync.PROGRAM)
        file.parent.mkdir(parents=True)
        file.write_bytes(b'original')
        node.supplement(self.journal, 'cat', self.plan, home, self.owner)
        self.assertEqual(self.units, originals)
        self.assertEqual(self.enabled, {timesync.TIMER_UNIT})
        self.assertFalse(any(cmd[0] == 'systemctl' and cmd[-1].startswith('piper-cat-')
                             for cmd in self.commands))
        self.assertIn('CAP_SYS_TIME', self.path('/etc/systemd/system', timesync.CLIENT_UNIT).read_text())
        node.undo(self.journal)
        self.assertEqual(self.units, originals)
        self.assertFalse(self.enabled)
        self.assertEqual(file.read_bytes(), b'original')

    def test_wrong_profile_and_changed_key_stop_before_services(self):
        home = self.existing('arm')
        self.plan['key_digest'] = 'old'
        with self.assertRaisesRegex(RuntimeError, '密钥'):
            node.supplement(self.journal, 'arm', self.plan, home, self.owner)
        (home / layout.SHARED / 'network.json').write_text('{"connection_profile":"wifi"}')
        with self.assertRaisesRegex(RuntimeError, 'RNDIS'):
            node.supplement(self.journal, 'arm', self.plan, home, self.owner)
        self.assertFalse(self.commands)
        self.assertFalse(self.journal.meta['files'])

    def test_failed_grub_rebuild_does_not_prevent_service_restoration(self):
        self.journal.meta['services']['prior'] = dict(active=True, enabled=True)
        with patch.object(preempt, 'after_restore', side_effect=RuntimeError('menu')):
            with self.assertRaisesRegex(RuntimeError, '请勿重启'):
                node.undo(self.journal)
        self.assertEqual(self.enabled, {'prior'})
        self.assertEqual(self.units, {'prior'})
        self.assertNotEqual(self.journal.meta['status'], 'reverted')

    def test_unchanged_file_is_not_overwritten_during_undo(self):
        p = self.root / 'config'
        p.write_bytes(b'same')
        self.journal.write(p, b'same', p.stat().st_mode & 0o777)
        p.write_bytes(b'later')
        self.journal.restore()
        self.assertEqual(p.read_bytes(), b'later')

    def test_interrupted_second_authorization_write_is_recoverable(self):
        auth = self.root / 'authorized_keys'
        auth.write_bytes(b'original')
        self.journal.write(auth, b'relay', 0o600)
        atomic = transaction.atomic
        def interrupt(path, *args):
            if Path(path) == auth:
                raise OSError('interrupted')
            atomic(path, *args)
        with patch.object(transaction, 'atomic', side_effect=interrupt):
            with self.assertRaises(OSError):
                self.journal.write(auth, b'relay and storage', 0o600)
        self.assertEqual(auth.read_bytes(), b'relay')
        transaction.Journal(TAG, self.journal.root).restore()
        self.assertEqual(auth.read_bytes(), b'original')


@unittest.skipUnless(os.environ.get('PIPER_TEST_TK') == '1', 'needs X')
class FeatureDialog(unittest.TestCase):
    def test_existing_system_addon_does_not_start_camera_workflow(self):
        from deploy import gui
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        opts = argparse.Namespace(offline_dir='', vendor='', rebind=False, supplement=True)
        with patch.object(gui.devices, 'scan', return_value={'rndis': []}), \
             patch.object(session, 'previous', return_value={'base': True, 'rndis_serial': None}):
            w = gui.Wizard(root, opts)
        self.assertEqual(w.mode.get(), gui.MODES[1])
        self.assertEqual(w.action['text'], '应用增补配置')
        job = Mock(tag=TAG, rebind=False, options={'supplement': True}, results=['50 Hz'])
        job.supplement.return_value = []
        w.pair.set(True)
        w.work = lambda title, start, done: done(start())
        with patch.object(session, 'Session', return_value=job) as create, \
             patch.object(gui.messagebox, 'askokcancel', return_value=True), \
             patch.object(w, 'ipc_settings', return_value=False):
            w.login()
            create.assert_not_called()
            w.pair_confirmed = True
            w.vars['ipc_password'].set('temporary')
            w.login()
        self.assertTrue(create.call_args.args[0]['pair_joystick'])
        job.supplement.assert_called_once_with(True)
        job.prepare.assert_not_called()
        job.close.assert_called_once()
        self.assertFalse(w.vars['ipc_password'].get())
        self.assertEqual(w.step, 2)
