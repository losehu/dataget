"""Ethernet handoff without network, SSH, root, systemd or a real device."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from deploy import cameras, cli, devices, direct, lan, session, transaction, transport

TAG = '20261215-120000-ffeeddcc'
PORTS = dict(arm=dict(name='enp8s0', mac='02:11:22:33:44:55', speed_mbps=1000, carrier=True),
             cat=dict(name='eth0', mac='02:11:22:33:44:66', speed_mbps=1000, carrier=True))
PLAN = dict(connection_profile='ethernet', ethernet=PORTS)
DEV = PORTS['arm']['name']
PIN = 'SHA256:' + 'A' * 43
ARGS = ['--ethernet', DEV, '--fingerprint', PIN, '--safe-to-install',
        '--camera-ports', '8-1.2,8-1.3,8-1.4']


class Offline(unittest.TestCase):
    def replace(self, obj, name, *args, **kwargs):
        p = patch.object(obj, name, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()


class Network(Offline):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.replace(devices, 'NM', str(self.root) + '/')
        self.replace(direct, 'STATE', self.root)
        self.replace(transaction.os, 'fchown')
        self.replace(direct, '_current', return_value='management')
        self.replace(devices, 'scan', return_value={'ethernet': list(PORTS.values())})
        self.state = dict(tag=TAG, interface=DEV, uuid='management', previous='original')
        self.journal = transaction.Journal(TAG, self.root / 'backups', create=True)
        self.commands = []
        self.configure('arm')

    def configure(self, role, installed=False):
        port, peer = PORTS[role], PORTS[lan.OTHER[role]]
        self.address = (devices.LAN_IP if installed else lan.TEMP)[role]
        self.route = dict(dev=port['name'], prefsrc=self.address)
        self.link = dict(addr_info=[dict(family='inet', local=self.address, prefixlen=24),
                                    dict(family='inet6', scope='link', local='fe80::1')])
        self.neighbors = [dict(lladdr=peer['mac'].upper())]
        self.routes = [dict(dst='default', dev='wlan0')]
        if installed:
            self.routes.append(dict(dst='192.168.1.0/24', dev=port['name']))
        self.path = self.root / f'piper-gigabit-{role}.nmconnection'
        self.uid = lan.uid(role, port['mac'])
        (self.root / 'active.json').write_text(json.dumps(self.state))

    def run_cmd(self, *cmd, **kw):
        self.commands.append(cmd)
        if cmd[:5] == ('ip', '-j', '-4', 'route', 'get'):
            return json.dumps([self.route])
        if cmd[:4] == ('ip', '-j', 'addr', 'show'):
            return json.dumps([self.link])
        if cmd[:5] == ('ip', '-j', '-4', 'neigh', 'show'):
            return json.dumps(self.neighbors)
        if cmd[3:5] == ('route', 'show'):
            return json.dumps(self.routes if cmd[2]=='-4' else [])
        if cmd[:3] == ('nmcli', '-g', 'connection.uuid'):
            return self.uid
        if cmd[0] in ('nmcli', '/usr/bin/nmcli', 'systemd-run'):
            return ''
        raise AssertionError(cmd)

    def test_installed_pair_and_direct_route(self):
        for role in PORTS:
            self.configure(role, installed=True)
            self.assertEqual(lan.verify(PLAN, role, self.run_cmd), PORTS[role])
        self.configure('arm', installed=True)
        self.assertTrue(lan.connected(DEV, self.run_cmd))
        self.assertFalse(lan.connected('eth2', self.run_cmd))
        self.route['gateway'] = '192.168.1.4'
        self.assertFalse(lan.connected(DEV, self.run_cmd))
        with self.assertRaises(RuntimeError):
            lan.verify(PLAN, 'arm', self.run_cmd)

    def test_reject_default_and_overlapping_routes(self):
        for bad in [dict(dev=DEV), dict(dst='::/0', dev=DEV),
                    dict(dst='0.0.0.0/0', nexthops=[dict(dev='wlan0'),dict(dev=DEV)]),
                    dict(dst='192.168.0.0/16', dev='wlan0'),
                    dict(dst='192.168.1.3/32', dev='tun0'),
                    dict(dst='192.168.1.0/24', dev=DEV, gateway='192.168.1.9')]:
            with self.subTest(route=bad), self.assertRaises(RuntimeError):
                lan.check_routes([bad], DEV, installed=True)
        with self.assertRaises(RuntimeError):
            lan.check_routes([dict(dst='192.168.1.0/24', dev=DEV)], DEV, installed=False)
        self.routes.append(dict(dst='default', dev=DEV))
        with self.assertRaises(RuntimeError):
            lan.prepare(self.journal, 'arm', PLAN, self.run_cmd)
        self.assertFalse(self.path.exists())
        self.assertNotIn('lan', self.journal.meta)

    def test_wrong_peer_shared_adapter_or_stale_temporary_link(self):
        for neighbors in [[], [dict(lladdr='02:ab:cd:ef:12:34')], self.neighbors*2]:
            self.neighbors = neighbors
            with self.subTest(neighbors=neighbors), self.assertRaisesRegex(RuntimeError, 'MAC'):
                lan.verify(PLAN, 'arm', self.run_cmd, installed=False)
        self.configure('arm')
        self.link['master'] = 'bridge0'
        with self.assertRaises(RuntimeError):
            lan.inspect('arm', False, self.run_cmd)
        self.configure('arm')
        self.link['addr_info'].append(dict(family='inet', local='10.5.8.1', prefixlen=24))
        with self.assertRaises(RuntimeError):
            lan.inspect('arm', False, self.run_cmd)
        self.configure('arm')
        direct._current.return_value = 'operator-selected'
        with self.assertRaises(RuntimeError):
            lan.prepare(self.journal, 'arm', PLAN, self.run_cmd)
        self.assertFalse(self.path.exists())

    def test_new_profile_retains_previous_connection_and_releases_only_after_restore(self):
        lan.prepare(self.journal, 'arm', PLAN, self.run_cmd)
        text = self.path.read_text()
        self.assertIn('address1=192.168.1.1/24', text)
        self.assertIn('interface-name='+DEV, text)
        self.assertIn('mac-address='+PORTS['arm']['mac'], text)
        self.assertEqual(text.count('never-default=true'), 2)
        self.assertNotIn('gateway=', text)
        self.assertIn('ignore-auto-dns=true', text)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        restored = transaction.Journal(TAG, self.journal.root)
        self.assertEqual(restored.meta['lan']['previous'], 'original')
        self.assertEqual(lan.deferred(restored), [str(self.path)])
        lan.activate(restored, 'arm', self.run_cmd)
        self.assertEqual(self.commands[-1][-4:], ('uuid', self.uid, 'ifname', DEV))
        unrelated = self.root / 'application'
        restored.write(unrelated, 'test')
        restored.restore(defer=lan.deferred(restored))
        self.assertFalse(unrelated.exists())
        self.assertTrue(self.path.exists())
        self.assertEqual(lan.restore(restored, self.run_cmd), dict(scheduled=True))
        release = self.commands[-1]
        self.assertEqual(release[0], 'systemd-run')
        self.assertIn('--on-active=6s', release)
        self.assertEqual(release[-6:-1], (DEV, PORTS['arm']['mac'], self.uid, 'original', str(self.path)))
        self.assertEqual(release[-1], transaction.sha(self.path.read_bytes()))
        self.path.write_text('operator edit')
        with self.assertRaises(RuntimeError):
            lan.restore(restored, self.run_cmd)
        self.assertEqual(self.commands[-1], release)

    def test_cat_switch_is_deferred_and_checks_device_again(self):
        self.configure('cat')
        lan.prepare(self.journal, 'cat', PLAN, self.run_cmd)
        self.assertIn('address1=192.168.1.3/24', self.path.read_text())
        self.assertEqual(self.journal.meta['lan']['previous'], 'management')
        lan.activate(self.journal, 'cat', self.run_cmd)
        activate = self.commands[-1]
        self.assertEqual(activate[0], 'systemd-run')
        self.assertIn('--on-active=3s', activate)
        self.assertEqual(activate[-4:], ('uuid', self.uid, 'ifname', 'eth0'))
        with patch.object(direct, '_port', return_value='02:11:22:33:77:88'), self.assertRaises(RuntimeError):
            lan.activate(self.journal, 'cat', self.run_cmd)
        self.assertEqual(self.commands[-1], activate)

    def test_preserve_existing_profile_and_refuse_foreign_content(self):
        self.path.write_text('foreign profile')
        with self.assertRaises(RuntimeError):
            lan.prepare(self.journal, 'arm', PLAN, self.run_cmd)
        self.assertEqual(self.path.read_text(), 'foreign profile')
        previous = lan.profile('arm', PORTS['arm'])
        self.path.write_text(previous)
        self.path.chmod(0o640)
        lan.prepare(self.journal, 'arm', PLAN, self.run_cmd)
        self.assertTrue(self.journal.meta['files'][str(self.path)]['backup'])
        self.assertEqual(lan.deferred(self.journal), [])
        self.journal.restore(defer=lan.deferred(self.journal))
        self.assertEqual(self.path.read_text(), previous)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(lan.restore(self.journal, self.run_cmd), {})
        self.assertFalse(any(cmd[0]=='systemd-run' for cmd in self.commands))


class Handoff(Offline):
    """Drive the CLI and real session state machine. Stub SSH and all privileged steps."""
    def setUp(self):
        self.installed = False
        self.lease = PORTS['cat']['mac']
        self.actions = []
        self.previous = dict(assignments={}, base=False, mode=[1280,720,30])
        self.replace(session, 'previous', return_value=self.previous)
        self.replace(session.getpass, 'getuser', return_value='operator')
        self.replace(Path, 'home', return_value=Path('/home/operator'))
        self.replace(session.shutil, 'which', side_effect=lambda tool, **kw: None if tool=='xdg-user-dir' else '/bin/mock')
        self.replace(session.time, 'sleep')
        self.replace(direct, '_run', side_effect=self.route)
        self.reserve = self.replace(direct, 'reserve')
        self.board = self.replace(transport, 'Board', side_effect=self.login)
        self.board.read_key.return_value = 'pinned'
        self.replace(session.Session, 'step', autospec=True, side_effect=self.step)
        self.replace(session.Session, 'prepare', session.Session.scan)
        self.replace(session.Session, 'inventory', return_value={
            'arm': [dict(name='can0', serial='master', id_serial='Candle_M')],
            'cat': [dict(name='can1', serial='slave', id_serial='Candle_S')], 'rndis': []})
        self.replace(session.Session, 'setup_usb', side_effect=AssertionError('USB fallback'))
        self.replace(cli, 'trust_desktop')
        self.replace(cli.signal, 'signal')
        self.replace(cli.subprocess, 'Popen', side_effect=AssertionError('no child processes allowed'))
        self.log = Mock()

    def route(self, *cmd, **kw):
        self.assertEqual(cmd[:5], ('ip', '-j', '-4', 'route', 'get'))
        if cmd[-1] == '192.168.1.3' and self.installed:
            return json.dumps([dict(dev=DEV, prefsrc='192.168.1.1')])
        if cmd[-1] == direct.HOST and not self.installed:
            return json.dumps([dict(dev=DEV, prefsrc=direct.LOCAL)])
        return '[]'

    def login(self, host, user, password, confirm, *, expected=None):
        self.assertEqual(user, 'cat')
        if expected is None:
            self.assertTrue(confirm(host, PIN))
        else:
            self.assertEqual(expected, 'pinned')
        board = Mock(user=user, host_key='pinned')
        board.py.side_effect = [json.dumps(['/home/cat','aarch64']), '{}']
        board.remote.return_value = str(time.time())
        return board

    def step(self, job, role, action, **fields):
        self.actions.append((role, action))
        if action=='direct-up':
            self.assertEqual(fields['interface'], DEV)
            return dict(host=direct.HOST, mac=self.lease)
        if action=='lan-inspect':
            self.assertEqual(fields['installed'], self.installed)
            if role=='arm':
                self.assertEqual(fields['interface'], DEV)
                self.assertEqual(fields['peer_mac'], PORTS['cat']['mac'])
            return PORTS[role].copy()
        if action=='lan-activate' and role=='arm':
            self.installed = True
        if action=='scan-cameras':
            return [dict(cameras.DCXIN, serial='dcxin-'+p, factory_serial='dcxin-'+p,
                         usb_path=p, usb_speed_mbps=5000) for p in ('8-1.2','8-1.3','8-1.4')]
        if action in ('apply','keys','lan-prepare'):
            plan = fields['plan']
            self.assertEqual(plan['connection_profile'],'ethernet')
            self.assertEqual(plan['ethernet'], PORTS)
            self.assertNotIn('rndis', plan)
        if action=='apply':
            return dict(warnings=[])
        return {}

    def deploy(self):
        cli.deploy(cli.arguments(ARGS), 'test-pc', 'test-board', self.log)

    def test_cli_initial_install_reauthenticates_on_static_link(self):
        self.deploy()
        self.assertEqual([c.args[0] for c in self.board.call_args_list], [direct.HOST,'192.168.1.3'])
        self.assertEqual(self.board.call_args.kwargs['expected'], 'pinned')
        self.assertEqual([step for step in self.actions if step[1].startswith(('lan-', 'direct-'))], [
            ('arm','direct-up'),('cat','lan-inspect'),('arm','lan-inspect'),
            ('arm','lan-prepare'),('cat','lan-prepare'),('cat','lan-activate'),
            ('arm','lan-activate'),('arm','direct-down'),('cat','lan-inspect'),('arm','lan-inspect')])
        self.assertEqual(self.actions[-4:], [('cat','verify'),('arm','verify'),('cat','commit'),('arm','commit')])
        self.reserve.return_value.close.assert_called_once()

    def test_cli_reuse_skips_network_changes(self):
        self.installed = True
        self.deploy()
        self.reserve.assert_not_called()
        self.assertEqual(self.board.call_args.args[0], '192.168.1.3')
        self.assertEqual([step for step in self.actions if step[1].startswith(('lan-', 'direct-'))],
                         [('cat','lan-inspect'), ('arm','lan-inspect')])
        self.assertIn(('arm','apply'), self.actions)

    def test_cli_rejects_combined_transport_options(self):
        for extra in (['--host', '192.168.1.3'], ['--direct', DEV], ['--prepare-only']):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                cli.arguments(ARGS + extra)
        self.board.assert_not_called()

    def test_wrong_lease_cancels_before_takeover(self):
        self.lease = '02:ff:aa:bb:cc:dd'
        with self.assertRaisesRegex(RuntimeError, 'DHCP'):
            self.deploy()
        self.assertNotIn(('arm','lan-prepare'),self.actions)
        self.assertEqual(self.actions[-1],('arm','direct-down'))

    def test_post_switch_host_key_mismatch_never_resends_credentials(self):
        self.board.read_key.return_value = 'other'
        with self.assertRaisesRegex(RuntimeError, '指纹'):
            self.deploy()
        self.assertEqual(self.board.call_count, 1)
        self.assertNotIn(('arm','keys'), self.actions)
        self.assertNotIn(('arm','commit'), self.actions)

    def test_cancel_after_disconnected_handoff_reopens_only_original_peer(self):
        self.board.read_key.side_effect = ['wrong', 'pinned']
        with self.assertRaisesRegex(RuntimeError, '指纹'):
            self.deploy()
        self.assertEqual(self.board.call_args.kwargs['expected'], 'pinned')
        self.assertEqual(self.actions[-6:], [('arm','rollback'), ('arm','finish'),
                                           ('cat','rollback'), ('cat','finish'),
                                           ('cat','lan-restore'), ('arm','lan-restore')])

    def test_rebind_refuses_changed_peer(self):
        self.installed = True
        self.previous.update(connection_profile='ethernet',ethernet_interface=DEV,
                             ethernet_mac=PORTS['arm']['mac'],peer_ethernet_mac='02:aa:bb:cc:11:22')
        job = session.Session(dict(host='', connection_profile='ethernet', ethernet_interface=DEV,
                                   cat_user='cat', cat_password='fake', rebind=True), self.log, lambda *_:True)
        self.addCleanup(job.close)
        with self.assertRaisesRegex(RuntimeError, '原配对'):
            job.connect()
        self.assertNotIn(('arm','lan-prepare'), self.actions)


if __name__ == '__main__':
    unittest.main()
