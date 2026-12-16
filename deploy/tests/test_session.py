"""Desktop integration checks. All device access, SSH and privileged operations are fake."""
import argparse
import base64
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

from deploy import session, transport
from deploy.tests.test_layout import pair


class Sessions(unittest.TestCase):
    def make(self):
        current = object.__new__(session.Session)
        current.tag='20260101-094101-12345678'
        current.log=Mock()
        current.board=Mock()
        current.host=session.USB
        current.rebind=False
        current.preview_worker=None
        current.roles=[]
        current.pending=False
        current.options={}
        current.rndis=pair()['rndis']
        current.setup_usb=Mock()
        current.open=Mock()
        current.inventory=Mock(return_value={'arm':[],'cat':[]})
        current.step=Mock(return_value={'warnings':[]})
        return current

    def test_first_boot_ethernet_before_arm_usb(self):
        s=self.make()
        s.host='192.168.1.9'
        history=[]
        s.setup_usb.side_effect=lambda:history.append('arm USB')
        s.step.side_effect=lambda role,action,**kw:history.append(role+' '+action)
        with patch.object(transport.Board,'read_key',return_value=s.board.host_key):
            s.connect()
        self.assertEqual(history,['arm begin','cat begin','cat network','arm USB'])
        self.assertTrue(s.pending)
        self.assertEqual(s.roles,['arm','cat'])

    def test_direct_up_lost_response_still_requests_scoped_cleanup(self):
        s = self.make()
        del s.open
        s.ipc = s.direct_guard = None
        s.direct = 'enp2s0'
        s.options = dict(arm_password='test', cat_password='test')
        s.step.side_effect = [KeyboardInterrupt(), {}]
        with patch.object(session.direct, 'reserve') as reserve:
            with self.assertRaises(KeyboardInterrupt):
                s.open()
            reserve.assert_called_once_with(s.tag)
            reserve.return_value.close.assert_not_called()
            s.close()
            s.close()
            reserve.return_value.close.assert_called_once()
        self.assertEqual(s.step.call_args_list, [
            call('arm','direct-up',interface=s.direct),call('arm','direct-down')])
        self.assertFalse(s.options)

    def test_direct_cleanup_failure_releases_owner_and_secrets(self):
        s = self.make()
        s.ipc = None
        guard = s.direct_guard = Mock()
        s.options = dict(arm_password='test', cat_password='test')
        s.board.close.side_effect = RuntimeError('SSH timeout')
        s.step.side_effect = RuntimeError('cleanup failed')
        with self.assertRaisesRegex(RuntimeError,'cleanup failed'):
            s.close()
        s.step.assert_called_once_with('arm','direct-down')
        guard.close.assert_called_once()
        self.assertIsNone(s.direct_guard)
        self.assertFalse(s.options)

    def test_busy_owner_does_not_trigger_other_sessions_cleanup(self):
        s = self.make()
        del s.open
        s.ipc = s.direct_guard = None
        s.direct = 'enp2s0'
        with patch.object(session.direct, 'reserve', side_effect=OSError('busy')):
            with self.assertRaisesRegex(OSError,'busy'):
                s.open()
            s.close()
        s.step.assert_not_called()

    def test_management_host_mismatch_cannot_install(self):
        s=self.make()
        with patch.object(transport.Board,'read_key',return_value='another board'):
            with self.assertRaisesRegex(RuntimeError,'指纹'):
                s.connect()
        s.inventory.assert_not_called()
        s.cancel()
        self.assertFalse(s.pending)
        self.assertEqual([c.args[0] for c in s.step.call_args_list if c.args[1]=='rollback'],['arm','cat'])

    def test_no_auto_selection_when_ambiguous(self):
        with self.assertRaises(ValueError):
            session.select([{'serial':'1'},{'serial':'2'}])
        with self.assertRaises(ValueError):
            session.select([{'serial':'1'},{'serial':'1'}],'1')
        with self.assertRaises(ValueError):
            transport.host_ip('192.168.56.1; whoami')

    def test_camera_only_does_not_regenerate_keys(self):
        s=self.make()
        s.rebind=True
        plan=pair()
        s.install(plan)
        self.assertNotIn('link',plan)
        self.assertEqual([(c.args[0], c.args[1]) for c in s.step.call_args_list],
                         [('cat','apply'),('arm','apply'),('cat','verify'),('arm','verify'),
                          ('cat','commit'),('arm','commit')])

    def test_only_ap80_installs_host_dependencies_before_network_change(self):
        for opts, expected in ((dict(wifi_mode='ap'), True),
                               (dict(wifi_mode='ap', wifi_ap80=False), False),
                               (dict(wifi_mode='lan'), False), (dict(wifi_mode='concurrent'), False),
                               (dict(add_usb=True), False), ({}, False)):
            with self.subTest(opts=opts), patch('deploy.extra_links.configure') as configure:
                s = self.make()
                s.options = dict(opts, offline_dir='/offline')
                step = call('arm', 'wifi-deps', offline_dir='/offline')
                configure.side_effect = lambda *_: self.assertEqual(step in s.step.call_args_list, expected)
                s.install(dict(pair(), extend_links=True))
                self.assertEqual(s.step.call_args_list.count(step), int(expected))

    def test_retaining_wifi_requires_both_ap80_flags(self):
        for first, second, expected in ((True, True, True), (False, True, False),
                                        (True, None, False), (True, 1, False)):
            with self.subTest(first=first, second=second):
                plan = {}
                paired = {'arm':dict(wifi='host', wifi_ap80=first), 'cat':dict(wifi='board')}
                if second is not None:
                    paired['cat']['wifi_ap80'] = second
                session.retain_wifi(plan, paired)
                self.assertEqual(plan['retained_wifi'], {'arm':'host', 'cat':'board'})
                self.assertIs(plan['retained_wifi_ap80'], expected)

    def test_failed_verification_cannot_commit(self):
        s=self.make()
        s.roles=['arm','cat']
        s.pending=True
        def fake(role,action,**kw):
            if action=='verify' and role=='arm':
                raise RuntimeError('camera time out')
            return {'warnings':[]}
        s.step.side_effect=fake
        with self.assertRaisesRegex(RuntimeError,'time out'):
            s.install(pair())
        self.assertTrue(s.pending)
        s.cancel()
        actions=[c.args[1] for c in s.step.call_args_list]
        self.assertNotIn('commit',actions)
        self.assertEqual(actions.count('rollback'),2)

    def test_cancel_does_not_roll_back_before_both_prechecks(self):
        cmd=Mock(side_effect=[{},ValueError('backup')])
        with self.assertRaisesRegex(RuntimeError,'backup'):
            session.rollback_pair(cmd,['arm','cat'],'tag',print)
        self.assertEqual([c.args[1] for c in cmd.call_args_list],['precheck','precheck'])

    def test_source_bundle_excludes_runtime_secrets(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            for name in ['cat/link.key','cat/logs/state.py','arm/.venv-py310/other.py',
                         'arm/home_planner.py','cat/.env','arm/config.json','cat/node.py']:
                file=root/name
                file.parent.mkdir(exist_ok=True,parents=True)
                file.touch()
            self.assertEqual(set(transport.deploy_files(root)),
                             {Path('cat/node.py'),Path('arm/config.json'),Path('install.sh')})

    def test_askpass_is_private_and_single_use(self):
        import socket
        with tempfile.TemporaryDirectory() as td:
            with transport.askpass(Path(td),'test-value') as env:
                self.assertNotIn('test-value',str(env))
                self.assertNotIn('test-value',Path(env['SSH_ASKPASS']).read_text())
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.connect(env['PIPER_ASK_SOCKET'])
                    self.assertEqual(sock.recv(128),b'test-value\n')
            self.assertFalse(Path(env['PIPER_ASK_SOCKET']).exists())


@unittest.skipUnless(os.environ.get('PIPER_TEST_TK')=='1','Run with PIPER_TEST_TK=1 inside an X session')
class Views(unittest.TestCase):
    def test_usb_hotplug_reports_speed_and_preserves_explicit_identity(self):
        from deploy import gui
        import tkinter as tk
        root=tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        row=pair()['rndis']
        saved=dict(assignments={},base=False,rndis_serial=None)
        with patch.object(gui.devices,'scan',return_value={'rndis':[]}) as scan, \
                patch.object(session,'previous',return_value=saved):
            w=gui.Wizard(root,argparse.Namespace(offline_dir='',vendor='',rebind=False))
            self.assertIn('未连接',w.usb_rate['text'])
            scan.return_value={'rndis':[dict(row,speed_mbps=480)]}
            w.probe(automatic=True)
            self.assertIn('480 Mbps · 过低',w.usb_rate['text'])
            scan.return_value={'rndis':[dict(row,serial='OTHER')]}
            w.probe(automatic=True)
            self.assertEqual(w.vars['usb'].get(),'')
            scan.return_value={'rndis':[row]}
            w.probe(automatic=True)
            self.assertIn('5000 Mbps · 达标',w.usb_rate['text'])
            scan.assert_called_with(include_can=False)

    def test_three_live_views_and_rebinding(self):
        from deploy import gui
        import tkinter as tk
        root=tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        plan=pair()
        saved={'assignments':plan['assignments'],'base':False,'rndis_serial':None,
               'arm_serial':plan['arm_can']['id_serial'],'cat_serial':plan['cat_can']['serial']}
        with patch.object(gui.devices,'scan',return_value={'rndis':[plan['rndis']]}), \
                patch.object(session,'previous',return_value=saved):
            w=gui.Wizard(root,argparse.Namespace(offline_dir='',vendor='',rebind=True))
        self.assertEqual(w.step,0)
        w.job=Mock(previous={})
        w.show_devices(dict(cameras=list(reversed(plan['cameras'])),arm=[plan['arm_can']],cat=[plan['cat_can']]))
        self.assertEqual(w.step,1)
        stream=io.BytesIO()
        gui.Image.new('RGB',(12,8),'blue').save(stream,format='JPEG')
        for i,c in enumerate(w.view_cards):
            serial=plan['cameras'][i]['factory_serial']
            self.assertEqual(c['mapping'][c['dev'].get()],serial)
            w.frame(dict(factory_serial=serial,jpeg=base64.b64encode(stream.getvalue())))
            with patch.object(c['picture'],'winfo_width',return_value=160), \
                    patch.object(c['picture'],'winfo_height',return_value=90):
                w.draw(c)
            self.assertIn('image',c)
        first,second,_=w.view_cards
        first['dev'].set(second['dev'].get())
        with patch.object(gui.messagebox,'showwarning') as warn:
            w.install()
            warn.assert_called_once()
        second['dev'].set(next(k for k,v in second['mapping'].items() if v==plan['cameras'][0]['factory_serial']))
        first['rot'].set('270°')
        w.work=lambda title,fn,callback:fn()
        w.install()
        args=w.job.make_plan.call_args.args
        self.assertEqual(args[:2],('NEW-A','NEW-C'))
        self.assertEqual(args[2]['cam0']['rotation'],270)
        self.assertEqual(args[2]['cam0']['factory_serial'],plan['cameras'][1]['factory_serial'])
        w.job.install.assert_called_once()


    def test_dcxin_selects_two_roles_and_mode_before_planning(self):
        from deploy import cameras, gui
        import tkinter as tk
        root=tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        plan=pair()
        saved={'assignments':plan['assignments'],'base':False,'rndis_serial':None,
               'arm_serial':plan['arm_can']['id_serial'],'cat_serial':plan['cat_can']['serial'],
               'mode':[1280,720,30]}
        with patch.object(gui.devices,'scan',return_value={'rndis':[plan['rndis']]}), \
                patch.object(session,'previous',return_value=saved):
            w=gui.Wizard(root,argparse.Namespace(offline_dir='',vendor='',rebind=False))
        w.job=Mock(previous={},options={})
        ports=['2-1.1','2-1.2']
        rows=[dict(cameras.DCXIN,usb_speed_mbps=5000,usb_path=port,
                   factory_serial='dcxin-'+port,serial='dcxin-'+port) for port in ports]
        detected=dict(cameras=rows,arm=[plan['arm_can']],cat=[plan['cat_can']])
        w.show_devices(detected)
        self.assertEqual(w.capture_modes[w.resolution.get()],(1280,720,30))
        first, second, third = w.view_cards
        self.assertEqual(third['dev'].get(),gui.UNUSED_VIEW)
        third['dev'].set(first['dev'].get())
        for row in rows:
            w.frame(dict(factory_serial=row['factory_serial'],jpeg=''))
        w.work=lambda title,fn,callback:fn()
        with patch.object(gui.messagebox,'showwarning') as warn:
            w.install()
            warn.assert_called_once()
            w.job.install.assert_not_called()
        first['dev'].set(gui.UNUSED_VIEW)
        requested=(1920,1080,30)
        w.resolution.set(next(k for k,v in w.capture_modes.items() if v==requested))
        def plan_mode(arm,cat,views,base):
            self.assertEqual(w.job.previous['mode'],list(requested))
            self.assertEqual(set(views),{'cam1','cam2'})
            self.assertEqual(views['cam2']['factory_serial'],'dcxin-2-1.1')
            return views
        w.job.make_plan.side_effect=plan_mode
        w.install()
        w.job.install.assert_called_once()
        saved.update(assignments=w.job.install.call_args.args[0],mode=list(requested))
        w.show_devices(detected)
        self.assertEqual(w.capture_modes[w.resolution.get()],requested)
        self.assertEqual(w.view_cards[0]['dev'].get(),gui.UNUSED_VIEW)


if __name__=='__main__':
    unittest.main()
