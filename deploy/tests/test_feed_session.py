"""Three-host deployment tests with simulated SSH and no hardware or user files.

Exercise the real Session, Board command construction, IPC installer and rollback
journal. Simulate privileged ARM/Cat operations and ROS, using a throwaway IPC home.
"""
import contextlib
import copy
import json
from pathlib import Path
import shlex
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from deploy import joystick, joystick_ipc, session, transport
from deploy.tests.test_layout import pair, public_key


CAT = '192.168.10.51'
PC = '192.168.10.50'
IPC = '10.42.0.106'
SOURCE = '10.42.0.238'
TAG = '20261214-130000-a1b2c3d4'
CAT_DEST = 'cat-lab@' + CAT
IPC_DEST = 'navuser@' + IPC


class FeedSessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()/'navuser'
        self.home.mkdir(mode=0o700)
        self.hardware = pair()
        self.options = dict(host=CAT, cat_user='cat-lab', cat_password='cat-login',
                            cat_sudo='cat-sudo', arm_password='arm-sudo',
                            pair_joystick=True, ipc_host=IPC, ipc_user='navuser',
                            ipc_password='ipc-login', ipc_cidr=SOURCE+'/24', ipc_interface='eth2')
        self.cat_key, self.ipc_key = public_key(5), public_key(6)
        self.relay_key, self.feed_key = public_key(7), public_key(8)
        self.events, self.requests, self.logins, self.closed = [], {}, [], []
        self.journals = {'arm': {}, 'cat': {}}
        self.saved_ipc = None
        self.confirm = Mock(return_value=True)
        self.fault = None
        self.probe_error = False
        self.ready = True
        self.digests = dict(arm='paired-hmac',cat='paired-hmac')
        self.arm_inventory = dict(can=[self.hardware['arm_can']], rndis=[self.hardware['rndis']])
        with contextlib.ExitStack() as stack:
            for mock in (
                patch.object(session.getpass, 'getuser', return_value='arm-team'),
                patch.object(Path, 'home', return_value=Path('/home/arm-team')),
                patch.object(session.shutil, 'which', return_value=None),
                patch.object(session, 'previous', return_value=dict(mode=[1280, 720, 30])),
                patch.object(session.devices, 'scan', return_value=self.arm_inventory),
                patch.object(transport, 'invoke', side_effect=self.invoke),
                patch.object(transport, 'runner', side_effect=self.endpoint),
                patch.object(transport, 'askpass', side_effect=lambda *_: contextlib.nullcontext({})),
                patch.object(transport.subprocess, 'run', side_effect=self.process),
                patch.object(transport.Board, 'transfer', autospec=True, side_effect=self.transfer),
                patch.object(joystick_ipc, 'check', side_effect=lambda home: dict(ready=self.ready)),
                patch.object(joystick, 'probe', side_effect=self.probe),
            ):
                stack.enter_context(mock)
            self.addCleanup(stack.pop_all().close)

    def new(self, **options):
        job = session.Session(dict(self.options, **options), Mock(), self.confirm)
        self.addCleanup(job.close)
        return job

    def process(self, cmd, **kwargs):
        # Capture SSH multiplexing arguments, never execute the actual commands.
        if cmd[0] == 'ssh':
            if '-fMN' in cmd:
                self.logins.append(cmd)
            elif '-O' in cmd and 'exit' in cmd:
                self.closed.append(cmd[-1])
            else:
                self.fail(cmd)
        elif cmd[0] == '/bin/bash':
            self.assertIn('-n', cmd)  # shell syntax check in the IPC installer
        else:
            self.fail(cmd)
        return SimpleNamespace(returncode=0)

    def transfer(self, board, root, paths, subdir=''):
        if board.dest == IPC_DEST:
            self.assertEqual({str(p) for p in paths}, {'deploy/joystick_ipc.py',
                             'ipc/x1w_joystick_feed/x1w_joystick_feed.py',
                             'ipc/x1w_joystick_feed/x1w_joystick_feed.sh'})
        else:
            self.assertEqual(board.dest, CAT_DEST)

    def record(self, role, action, request):
        event = role + '.' + action
        self.events.append(event)
        self.requests[event] = copy.deepcopy(request)
        if event == self.fault:
            raise RuntimeError('test failure at ' + event)

    def invoke(self, cmd, **kwargs):
        if cmd[0] == 'ssh-keyscan':
            self.assertIn(cmd[-1], (CAT, session.USB))  # no direct IPC route
            return cmd[-1] + ' ' + self.cat_key
        self.assertEqual(cmd[0], 'ssh')
        if '-O' in cmd:
            self.assertIn('check', cmd)
            return ''
        destination, script = cmd[-2:]
        if 'mktemp -d' in script:
            return '/var/tmp/piper-install.0123456789'
        if script.startswith('rm -rf -- '):
            return ''
        if destination == IPC_DEST:
            self.assertEqual(script, '/usr/bin/python3 -I -B /var/tmp/piper-install.0123456789/deploy/joystick_ipc.py')
            req = json.loads(kwargs['stdin'])
            self.assertNotIn('password', req)
            self.record('ipc', req['action'], req)
            return json.dumps(joystick_ipc.execute(req, self.home))
        self.assertEqual(destination, CAT_DEST)
        if script.startswith('ssh-keyscan '):
            self.assertEqual(shlex.split(script)[-1], IPC)
            self.record('cat', 'ipc-fingerprint', script)
            return IPC + ' ' + self.ipc_key
        if 'platform.machine()' in script:
            return json.dumps(['/home/cat-lab', 'aarch64'])
        if script == 'date +%s':
            return str(int(time.time()))
        if 'SSH_CONNECTION' in script:
            return PC+' 40000 '+CAT+' 22'
        if 'deploy.devices scan' in script:
            return json.dumps({'can': [self.hardware['cat_can']]})
        self.fail(script)

    def endpoint(self, cmd, req, log, **kwargs):
        role, action, tag = req['role'], req['action'], req['tag']
        self.assertIn(role, ('arm', 'cat'))
        self.assertEqual(req['password'], role+'-sudo')
        self.assertNotIn('ipc-login', json.dumps(req))
        if role == 'cat':
            self.assertEqual(cmd[-2], CAT_DEST)
        self.record(role, action, req)
        journal = self.journals[role]
        if action == 'begin':
            journal[tag] = 'preparing'
        elif action == 'existing':
            return {'key_digest': self.digests[role]}
        elif action == 'scan-cameras':
            return self.hardware['cameras']
        elif action == 'joystick-network':
            self.assertEqual(req['management'], PC)
            return dict(req['connection'])
        elif action == 'joystick-keys':
            self.saved_ipc = copy.deepcopy(req['connection'])
            return dict(relay=self.relay_key, feed=self.feed_key)
        elif action == 'keys':
            return dict(link='hmac', storage_pub=public_key(1), archive_pub=public_key(2))
        elif action in ('apply', 'supplement'):
            journal[tag] = 'applied'
            return {'warnings': []}
        elif action == 'history':
            return sorted(journal.items(), reverse=True)
        elif action == 'commit':
            journal[tag] = 'installed'
        elif action == 'ipc-info':
            self.assertEqual(tag, TAG)
            return self.saved_ipc
        elif action == 'rollback':
            journal[tag] = 'reverted'
        return {}

    def probe(self, home, *, board):
        self.assertIsNotNone(board)
        self.record('arm', 'probe', str(home))
        if self.probe_error:
            raise RuntimeError('simulated 50 Hz verification failure')
        return dict(hz=49.9, lines=89)

    def prepare(self, **options):
        job = self.new(**options)
        job.tag = TAG
        job.connect()
        job.scan()
        return job, job.make_plan('NEW-A', 'NEW-C', self.hardware['assignments'], True)

    def install(self):
        job, plan = self.prepare()
        self.assertEqual(job.install(plan), [])
        self.assertFalse(job.pending)
        job.close()
        return job

    def ordered(self, *labels):
        indexes = [self.events.index(label) for label in labels]
        self.assertEqual(indexes, sorted(indexes), self.events)

    def test_admin_proxy_and_three_machine_commit_order(self):
        job = self.install()
        self.assertEqual([cmd[-1] for cmd in self.logins], [CAT_DEST, IPC_DEST])
        cat, ipc = self.logins
        proxy, = [arg for arg in ipc if arg.startswith('ProxyCommand=')]
        relay = shlex.split(proxy.split('=',1)[1])
        self.assertEqual(relay[relay.index('-S')+1], cat[cat.index('-S')+1])
        self.assertEqual(relay[-2:], [CAT_DEST, f'exec /usr/bin/nc -4 -s {SOURCE} -w 60 {IPC} 22'])
        self.assertNotIn('ipc-login', str(self.logins))
        self.assertEqual(self.closed, [IPC_DEST, CAT_DEST])
        self.assertEqual(self.saved_ipc['ipc_key'], self.ipc_key)
        self.assertEqual(self.requests['cat.joystick-relay']['connection']['relay'], self.relay_key)
        self.assertEqual(self.requests['ipc.install']['pub'], self.feed_key)
        self.assertIn(self.feed_key, (self.home/joystick_ipc.AUTH).read_text())
        self.assertNotIn(self.relay_key, (self.home/joystick_ipc.AUTH).read_text())
        self.assertIn('49.9', str(job.results))
        self.ordered('arm.keys','cat.joystick-network','cat.ipc-fingerprint','ipc.check',
                     'arm.joystick-keys','cat.joystick-relay','ipc.install','cat.apply','arm.apply',
                     'cat.verify','arm.verify','arm.probe','ipc.commit','cat.commit','arm.commit')

    def test_new_feed_failure_reverts_every_host_before_losing_ipc_route(self):
        job, plan = self.prepare()
        self.probe_error = True
        with self.assertRaisesRegex(RuntimeError, '50 Hz'):
            job.install(plan)
        self.assertTrue(job.pending)
        self.assertFalse(any(e.endswith('.commit') for e in self.events))
        job.cancel()
        self.assertFalse(job.pending)
        self.ordered('arm.probe','ipc.history','ipc.precheck','arm.precheck','cat.precheck',
                     'ipc.rollback','arm.rollback','cat.rollback')
        self.assertFalse((self.home/joystick_ipc.AUTH).exists())

    def test_missing_sdk_never_installs_feed_or_keys(self):
        job, plan = self.prepare()
        self.ready = False
        with self.assertRaisesRegex(RuntimeError, '未就绪'):
            job.install(plan)
        job.cancel()
        self.assertNotIn('arm.joystick-keys', self.events)
        self.assertNotIn('ipc.install', self.events)
        self.assertNotIn('ipc.rollback', self.events)
        self.ordered('ipc.check','arm.rollback','cat.rollback')

    def test_ipc_install_fails_before_any_journal_written(self):
        job, plan = self.prepare()
        self.fault = 'ipc.install'
        with self.assertRaisesRegex(RuntimeError, 'ipc.install'):
            job.install(plan)
        job.cancel()
        self.assertNotIn('ipc.rollback', self.events)
        self.ordered('ipc.install','ipc.history','arm.rollback','cat.rollback')

    def test_existing_source_only_warns_without_replacing_keys(self):
        self.probe_error = True
        with patch.object(session.layout, 'json_at', return_value={'source_command':['existing-feed']}):
            job = self.new(pair_joystick=False)
            warnings = job.supplement(True)
        self.assertIn('50 Hz', str(warnings))
        self.assertNotIn('ipc.install', self.events)
        self.assertNotIn('arm.keys', self.events)
        self.assertNotIn('arm.joystick-keys', self.events)
        self.ordered('cat.supplement','arm.supplement','arm.probe','cat.commit','arm.commit')

    def test_supplement_requires_matching_original_keys(self):
        job = self.new()
        self.digests['cat'] = 'different-key'
        with self.assertRaisesRegex(RuntimeError, '密钥不一致'):
            job.supplement(True)
        job.cancel()
        self.assertNotIn('cat.joystick-network', self.events)
        self.assertNotIn('ipc.install', self.events)

    def test_supplement_pairs_ipc_without_rotating_arm_cat_link_keys(self):
        job = self.new()
        job.tag = TAG
        self.assertEqual(job.supplement(True), [])
        self.ordered('cat.existing', 'cat.joystick-network', 'ipc.check', 'ipc.install',
                     'cat.supplement', 'arm.supplement', 'cat.check-features',
                     'arm.check-features', 'arm.probe', 'ipc.commit')
        self.assertNotIn('arm.keys', self.events)
        self.assertNotIn('arm.apply', self.events)

    def test_rollback_uses_saved_ipc_account_and_immutable_host_key(self):
        self.install()
        self.events.clear()
        self.ipc_key = public_key(15)
        other = self.new(ipc_user='newuser', ipc_host='10.42.0.11')
        with self.assertRaisesRegex(RuntimeError, '指纹'):
            other.rollback()
        self.assertFalse(any(event.endswith('.rollback') for event in self.events))
        self.assertEqual(self.logins[-1][-1], CAT_DEST)
        self.assertTrue((self.home/joystick_ipc.AUTH).exists())
        self.assertEqual(self.events.count('cat.ipc-fingerprint'), 1)

    def test_fresh_rollback_restores_ipc_first_using_original_batch(self):
        self.install()
        self.events.clear()
        self.assertEqual(self.new(ipc_host='10.42.0.11',ipc_user='changed').rollback(), TAG)
        self.assertEqual(self.requests['ipc.rollback']['tag'], TAG)
        self.ordered('arm.ipc-info','cat.ipc-fingerprint','ipc.history','ipc.precheck',
                     'arm.precheck','cat.precheck','ipc.rollback','arm.rollback','cat.rollback')
        self.assertFalse((self.home/joystick_ipc.AUTH).exists())

    def test_missing_committed_ipc_history_must_not_report_success(self):
        self.install()
        self.events.clear()
        (self.home / joystick_ipc.STORE / (TAG + '.json')).unlink()
        with self.assertRaisesRegex(RuntimeError, '工控机|IPC'):
            self.new().rollback()
        self.assertIn('ipc.history', self.events)
        self.assertFalse(any(e.endswith('.rollback') for e in self.events))
        self.assertTrue((self.home / joystick_ipc.AUTH).exists())

    def test_newer_unrelated_ipc_install_prevents_older_rollback(self):
        self.install()
        self.events.clear()
        req = dict(self.requests['ipc.install'], tag='20261215-000000-1234abcd')
        joystick_ipc.execute(req, self.home)
        with self.assertRaisesRegex(RuntimeError, '工控机已有更新'):
            self.new().rollback()
        self.assertFalse(any(e.endswith('.rollback') for e in self.events))

    def test_ipc_precheck_conflict_blocks_changes_on_every_host(self):
        self.install()
        self.events.clear()
        auth=self.home/joystick_ipc.AUTH
        auth.write_text(auth.read_text()+public_key(12)+' other login\n')
        with self.assertRaisesRegex(RuntimeError, '外部修改'):
            self.new().rollback()
        self.assertFalse(any(e.endswith('.rollback') for e in self.events))
        self.assertIn(public_key(12), auth.read_text())

    def test_retry_after_arm_rollback_failure_keeps_cat_route(self):
        self.install()
        self.events.clear()
        self.fault = 'arm.rollback'
        with self.assertRaisesRegex(RuntimeError, 'arm.rollback'):
            self.new().rollback()
        self.assertNotIn('cat.rollback', self.events)
        self.assertIn('ipc.rollback', self.events)
        self.fault = None
        self.assertEqual(self.new().rollback(), TAG)
        self.assertEqual(self.events.count('ipc.rollback'), 1)
        self.assertEqual(self.events.count('cat.rollback'), 1)

    def test_retry_cat_only_after_ipc_route_was_removed(self):
        self.install()
        self.fault = 'cat.rollback'
        with self.assertRaisesRegex(RuntimeError, 'cat.rollback'):
            self.new().rollback()
        self.assertEqual(self.journals['arm'][TAG], 'reverted')
        self.events.clear()
        self.fault = 'cat.ipc-fingerprint'
        self.assertEqual(self.new().rollback(), TAG)
        self.assertNotIn('ipc.rollback', self.events)
        self.assertNotIn('arm.rollback', self.events)
        self.assertIn('cat.rollback', self.events)

    def test_ipc_rollback_error_preserves_arm_cat_recovery_route(self):
        self.install()
        self.events.clear()
        self.fault = 'ipc.rollback'
        with self.assertRaisesRegex(RuntimeError, 'ipc.rollback'):
            self.new().rollback()
        self.assertNotIn('arm.rollback', self.events)
        self.assertNotIn('cat.rollback', self.events)
        self.fault = None
        self.assertEqual(self.new().rollback(), TAG)


if __name__ == '__main__':
    unittest.main()
