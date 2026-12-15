"""Offline checks of the SSH installer. No sudo, remote host or display needed."""
import contextlib
import io
import json
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from deploy import cli, cameras

PIN = 'SHA256:' + 'A' * 43
PORTS = ['8-1.2','8-1.3','8-1.4']
ARGS = ['--fingerprint',PIN,'--camera-ports',','.join(PORTS),'--safe-to-install']


class HeadlessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.job = Mock(home=self.home, desktop=self.home/'桌面', tag='mock',
                        previous=dict(assignments={}, base=False, mode=[640,480,30]))
        self.job.board.py.return_value = '{}'
        self.job.install.return_value = ['需要重启']
        self.rows = dict(arm=[dict(serial='leader')],cat=[dict(serial='follower')],
                         cameras=[dict(cameras.DCXIN, serial='dcxin-'+p, usb_path=p,
                                       factory_serial='dcxin-'+p, usb_speed_mbps=5000)
                                  for p in reversed(PORTS)])
        self.job.prepare.return_value = self.rows
        self.factory = self.replace(cli.session,'Session',return_value=self.job)
        self.which = self.replace(cli.shutil,'which',return_value='/bin/mock')
        self.run = self.replace(cli.subprocess,'run')
        self.password = self.replace(cli.getpass,'getpass',side_effect=['host-secret','cat-secret'])
        self.replace(cli.platform,'system',return_value='Linux')
        self.replace(cli.platform,'machine',return_value='x86_64')
        self.replace(cli.os,'geteuid',return_value=1000)
        self.output = io.StringIO()

    def replace(self, instance, name, **kwargs):
        p = patch.object(instance,name,**kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def invoke(self, args=ARGS):
        with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.output):
            cli.main(args)

    def test_prepare_only_does_not_start_control_or_pair(self):
        self.invoke([*ARGS,'--direct','enp2s0','--prepare-only'])
        self.job.open.assert_called_once()
        self.job.connect.assert_not_called()
        self.job.prepare.assert_called_once()
        self.job.make_plan.assert_not_called()
        self.job.install.assert_not_called()
        self.assertEqual([x.args for x in self.job.step.call_args_list], [
            ('arm','check-new'),('cat','check-new'),('cat','preinstall'),
            ('arm','preinstall'),('cat','commit'),('arm','commit')])
        self.assertIn('尚未配对',self.output.getvalue())
        self.assertEqual(self.run.call_count,1)

    def test_prepare_requires_a_management_path(self):
        with self.assertRaises(SystemExit):
            self.invoke([*ARGS,'--prepare-only'])
        self.factory.assert_not_called()

    def test_new_pair_uses_explicit_order_and_plain_account(self):
        self.invoke([*ARGS,'--host','192.168.246.2'])
        self.assertEqual(self.password.call_args_list,
                         [call('ARM sudo password: '),call('Cat SSH password: ')])
        opts, _, check = self.factory.call_args.args
        self.assertEqual(opts['host'],'192.168.246.2')
        self.assertEqual(opts['cat_user'],'cat')
        self.assertEqual(opts['direct'],'')
        self.assertFalse(opts['pair_joystick'])
        self.assertTrue(check('cat@192.168.246.2', PIN))
        self.assertEqual(self.job.previous['mode'],[1280,720,30])
        self.job.connect.assert_called_once()
        self.job.prepare.assert_called_once()
        self.job.make_plan.assert_called_once_with('leader','follower',{
            'cam0':dict(factory_serial='dcxin-8-1.2',rotation=0),
            'cam1':dict(factory_serial='dcxin-8-1.3',rotation=0),
            'cam2':dict(factory_serial='dcxin-8-1.4',rotation=90)},False)
        self.job.install.assert_called_once_with(self.job.make_plan.return_value)
        self.job.cancel.assert_not_called()
        self.job.close.assert_called_once()
        self.assertIn('需要重启',self.output.getvalue())
        self.assertNotIn('secret',self.output.getvalue())
        self.assertEqual(len(self.run.call_args_list),3)
        for c in self.run.call_args_list:
            self.assertEqual(c.args[0][:2],['gio','set'])
            self.assertEqual(Path(c.args[0][2]).parent,self.job.desktop)
            self.assertEqual(c.args[0][-2:],['metadata::trusted','true'])

    def test_direct_bootstrap_reuses_password_without_arguments_or_network(self):
        for role in ('arm','cat'):
            (self.home/role).mkdir()
            (self.home/role/'manifest.json').write_text('{}')
        self.which.side_effect = lambda name, **kw: None if name == 'ethtool' else name
        self.invoke([*ARGS,'--direct','enp128s31f6','--offline-dir',str(self.home)])
        opts = self.factory.call_args.args[0]
        self.assertEqual(opts['direct'],'enp128s31f6')
        self.assertEqual(opts['host'],'')
        first = self.run.call_args_list[0]
        self.assertIn('bootstrap',first.args[0])
        self.assertIn('--offline',first.args[0])
        self.assertEqual(first.kwargs['input'],b'host-secret\n')
        self.assertNotIn('secret',str(first.args))
        self.assertEqual(self.password.call_count,2)

    def test_incomplete_or_ambiguous_args_cannot_reach_sudo_or_login(self):
        for args in (ARGS[:-1], ARGS[2:], [*ARGS,'--host','192.168.1.2','--direct','eth0'],
                     [*ARGS,'--camera-ports','8-1.2,8-1.2,8-1.3'], [*ARGS,'--fingerprint','bad'],
                     [*ARGS,'--host','8.8.8.8'], [*ARGS,'--offline-dir',str(self.home)]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.invoke(args)
        self.password.assert_not_called()
        self.factory.assert_not_called()
        self.run.assert_not_called()

    def test_no_terminal_does_not_fall_back_to_echo(self):
        self.password.side_effect = cli.getpass.GetPassWarning()
        with self.assertRaisesRegex(SystemExit,'ssh -t'):
            self.invoke()
        self.factory.assert_not_called()

    def test_fingerprint_mismatch_cancels_before_prepare(self):
        self.job.connect.side_effect = lambda: self.factory.call_args.args[2]('cat','SHA256:'+'B'*43)
        with self.assertRaisesRegex(SystemExit,'指纹'):
            self.invoke()
        self.job.prepare.assert_not_called()
        self.job.cancel.assert_called_once()
        self.job.close.assert_called_once()

    def test_missing_or_multiple_can_rejected(self):
        self.rows['cat'].append(dict(serial='other'))
        with self.assertRaisesRegex(SystemExit,'从臂'):
            self.invoke()
        self.job.cancel.assert_called_once()
        self.job.install.assert_not_called()

    def test_replugged_usb_or_incomplete_camera_set_rejected(self):
        self.rows['cameras'][1]['usb_speed_mbps'] = 480
        with self.assertRaisesRegex(SystemExit,'USB 3'):
            self.invoke()
        self.job.cancel.assert_called_once()
        self.job.install.assert_not_called()

    def test_existing_camera_conflict_on_arm(self):
        self.job.previous['assignments'] = cli.assignments(PORTS[::-1],{})
        with self.assertRaisesRegex(SystemExit,'视角'):
            self.invoke()
        self.job.connect.assert_not_called()
        self.job.close.assert_called_once()

    def test_existing_camera_conflict_on_cat(self):
        self.job.board.py.return_value = json.dumps({'cam0':['other',0]})
        with self.assertRaisesRegex(SystemExit,'Cat 已有'):
            self.invoke()
        self.job.prepare.assert_not_called()
        self.job.cancel.assert_called_once()

    def test_preserve_enabled_joystick_mode_rotation(self):
        mapping = cli.assignments(PORTS,{})
        mapping['cam0']['rotation'] = 180
        self.job.previous.update(assignments=mapping,base=True,mode=[1920,1200,30])
        self.replace(cli.layout,'json_at', return_value={'require_for_record':True})
        self.invoke()
        self.job.make_plan.assert_called_once_with('leader','follower',mapping,True)
        self.assertEqual(self.job.previous['mode'],[1920,1200,30])

    def test_cancel_failure_includes_batch_and_clears_passwords_from_log(self):
        self.job.install.side_effect = RuntimeError('bad host-secret')
        self.job.cancel.side_effect = RuntimeError('bad cat-secret')
        with self.assertRaisesRegex(SystemExit,'回退未完成') as err:
            self.invoke()
        self.assertNotIn('secret',str(err.exception))
        self.assertIn('mock',str(err.exception))
        self.job.close.assert_called_once()

    def test_interrupt_rolls_back_and_closes(self):
        self.job.prepare.side_effect = KeyboardInterrupt()
        with self.assertRaises(SystemExit):
            self.invoke()
        self.job.cancel.assert_called_once()
        self.job.close.assert_called_once()

    def test_hangup_rolls_back_once_despite_second_signal_and_lost_terminal(self):
        prior = {s:signal.getsignal(s) for s in (signal.SIGHUP,signal.SIGTERM,signal.SIGINT)}
        def deliver(sig):
            handler = signal.getsignal(sig)
            self.assertIsNot(handler, prior[sig])
            handler(sig,None)
        self.job.prepare.side_effect = lambda: deliver(signal.SIGHUP)
        self.job.cancel.side_effect = lambda: deliver(signal.SIGTERM)
        self.job.close.side_effect = lambda: deliver(signal.SIGINT)
        with patch('builtins.print',side_effect=OSError('lost SSH terminal')), \
                self.assertRaisesRegex(SystemExit,'SIGHUP'):
            self.invoke([*ARGS,'--direct','enp2s0'])
        self.job.cancel.assert_called_once()
        self.job.close.assert_called_once()
        self.job.install.assert_not_called()
        for sig, old in prior.items():
            self.assertIs(signal.getsignal(sig), old)

    def test_termination_and_cleanup_error_report_both_and_restore_handler(self):
        previous = signal.getsignal(signal.SIGTERM)
        self.job.prepare.side_effect = lambda: signal.getsignal(signal.SIGTERM)(signal.SIGTERM,None)
        self.job.close.side_effect = RuntimeError('network cleanup')
        with self.assertRaisesRegex(SystemExit,'SIGTERM.*mock.*network cleanup'):
            self.invoke()
        self.job.cancel.assert_called_once()
        self.assertIs(signal.getsignal(signal.SIGTERM),previous)

    def test_cleanup_error_after_commit_does_not_claim_rollback(self):
        self.job.close.side_effect = RuntimeError('network cleanup')
        with self.assertRaisesRegex(SystemExit,'安装已提交.*network cleanup'):
            self.invoke()
        self.job.cancel.assert_not_called()


if __name__ == '__main__':
    unittest.main()
