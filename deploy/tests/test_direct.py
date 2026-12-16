"""Simulate NetworkManager, IPv6 neighbors and one DHCP lease. No network access."""
import contextlib
import errno
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from deploy import direct


TAG = '20261215-113000-aabbccdd'
DEV = 'enp128s31f6'
MAC = '72:a6:b6:38:96:42'
OLD = '39622881-817f-40b1-b03e-94a30ebefb32'
OTHER = 'd4689a1f-925a-46ec-9e1d-6c08dc51818e'
GENERATED = 'abb5b1ae-daa2-484b-baf6-f91ad9e52cd5'
UUID_READONLY = "nmcli connection 失败 Error: failed to modify connection.uuid: the property can't be changed."
NEXT = TAG[:-1]+'e'


class OwnerTests(unittest.TestCase):
    def test_only_an_in_use_socket_proves_ownership(self):
        with patch.object(direct.socket, 'socket') as create:
            guard = create.return_value
            self.assertFalse(direct._leased(TAG))
            guard.bind.assert_called_once_with('\0piper-direct-' + TAG)
            guard.bind.side_effect = OSError(errno.EADDRINUSE, 'busy')
            self.assertTrue(direct._leased(TAG))
            guard.bind.side_effect = PermissionError()
            with self.assertRaises(PermissionError):
                direct._leased(TAG)
            self.assertEqual(guard.close.call_count, 3)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux abstract Unix sockets')
    def test_owner_lock_released_on_close(self):
        with direct.reserve(TAG):
            self.assertTrue(direct._leased(TAG))
            self.assertFalse(direct._leased(NEXT))
        self.assertFalse(direct._leased(TAG))


class DirectTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.state = Path(root.name) / 'run'
        self.port = dict(name=DEV, mac='f4:f1:9e:4d:1f:1a', carrier=True)
        self.link = dict(addr_info=[dict(family='inet6', scope='link', local='fe80::1')])
        self.routes = {'-4': [dict(dev='wlan0', dst='default')], '-6': []}
        self.replies = ['fe80::1', 'fe80::2']
        self.neighbors = [dict(dst='fe80::2', lladdr=MAC, state=['REACHABLE'])]
        self.route = dict(dev=DEV, prefsrc=direct.LOCAL)
        self.arp = MAC
        self.lease_mac = MAC
        self.calls = []
        self.ids = {OLD}
        self.current = OLD
        self.running = False
        self.failure = None
        self.add_error = None
        self.owners = {TAG, NEXT}
        patches = [patch.object(direct, 'STATE', self.state),
                   patch.object(direct, '_leased', side_effect=self.owners.__contains__),
                   patch.object(direct.devices, 'scan', return_value={'ethernet': [self.port]}),
                   patch.object(direct.shutil, 'which', return_value='/usr/bin/tool'),
                   patch.object(direct.time, 'sleep'),
                   patch.object(direct, '_run', side_effect=self.run_cmd),
                   patch.object(direct.socket, 'create_connection', return_value=contextlib.nullcontext())]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def run_cmd(self, *cmd, **kwargs):
        self.calls.append(cmd)
        if cmd[0] == 'ip':
            if cmd[3] == 'route':
                if cmd[4] == 'get':
                    return json.dumps([self.route])
                return json.dumps(self.routes[cmd[2]])
            if cmd[3] == 'neigh':
                return json.dumps(self.neighbors if cmd[2] == '-6' else [dict(lladdr=self.arp)])
            return json.dumps([self.link])
        if cmd[0] == 'ping':
            self.assertEqual(cmd[cmd.index('-I')+1], DEV)
            return f'PING ff02::1 (ff02::1) from :: {DEV}: 56 data bytes\n' + '\n'.join(f'64 bytes from {ip}%{DEV}: icmp_seq=1 ttl=64 time=0.3 ms'
                             for ip in self.replies)
        if cmd[0] == 'ethtool':
            self.assertEqual(cmd, ('ethtool', '-r', DEV))
            return ''
        if cmd[0] == 'systemd-run':
            leases = next(x.split('=', 1)[1] for x in cmd if x.startswith('--dhcp-leasefile='))
            Path(leases).write_text('1783199018 ' + self.lease_mac + ' ' + direct.HOST + ' board *\n')
            self.running = self.failure != 'start'
            return ''
        if cmd[0] == 'systemctl':
            if cmd[1] == 'stop':
                self.running = False
            return 'active' if self.running else 'inactive'
        if cmd[:3] == ('nmcli', '-g', 'GENERAL.CON-UUID'):
            return self.current
        if cmd[:3] == ('nmcli', '-g', 'UUID'):
            return '\n'.join(self.ids)
        if cmd[:3] == ('nmcli', 'connection', 'add'):
            if 'connection.uuid' in cmd:
                if self.add_error:
                    raise RuntimeError(self.add_error)
                self.uid = cmd[cmd.index('connection.uuid')+1]
            else:
                self.uid = GENERATED
            name = cmd[cmd.index('con-name')+1]
            self.ids.add(self.uid)
            return f"Connection '{name}' ({self.uid}) successfully added."
        if cmd[:3] == ('nmcli', 'connection', 'modify'):
            self.assertIn('--temporary', cmd)
            self.assertIn(self.uid, cmd)
            return ''
        if cmd[:2] == ('nmcli', '-w'):
            uid = cmd[cmd.index('uuid')+1]
            self.assertIn(uid, self.ids)
            if 'delete' in cmd:
                if self.failure == 'delete':
                    raise RuntimeError('delete failed')
                self.ids.remove(uid)
                if self.current == uid:
                    self.current = ''
            elif 'up' in cmd:
                self.assertEqual(cmd[-1], DEV)
                self.current = uid
                if self.failure == 'NM' and uid != OLD:
                    raise RuntimeError('activation failed')
            return ''
        self.fail('Unexpected network access ' + repr(cmd))

    def test_restricted_lease_and_reversible_profile(self):
        self.assertEqual(direct.up(TAG, DEV), dict(host=direct.HOST, interface=DEV, mac=MAC))
        self.assertEqual(self.current, self.uid)
        add, = [c for c in self.calls if c[:3] == ('nmcli', 'connection', 'add')]
        self.assertEqual(add[add.index('save')+1], 'no')
        self.assertEqual(add[add.index('autoconnect')+1], 'no')
        self.assertEqual(add[add.index('ipv6.never-default')+1], 'yes')
        mod, = [c for c in self.calls if c[:3] == ('nmcli', 'connection', 'modify')]
        self.assertEqual(mod[mod.index('ipv4.never-default')+1], 'yes')
        self.assertIn('192.168.246.1/24', mod)
        dhcp, = [c for c in self.calls if c[0] == 'systemd-run']
        for arg in ('--interface='+DEV, '--bind-interfaces', '--port=0', '--no-resolv',
                    '--conf-file=/dev/null', '--dhcp-ignore=tag:!known', '--dhcp-option=3',
                    '--dhcp-option=6', '--dhcp-host='+MAC+',192.168.246.2',
                    '--dhcp-range=192.168.246.0,static,255.255.255.0,4h'):
            self.assertIn(arg, dhcp)
        direct.socket.create_connection.assert_called_once_with(
            (direct.HOST, 22), timeout=1, source_address=(direct.LOCAL, 0))
        direct.down(TAG[:-1]+'e')
        self.assertTrue(self.running)
        with self.assertRaises(RuntimeError):
            direct.up(TAG[:-1]+'e', DEV)
        direct.down(TAG)
        direct.down(TAG)
        self.assertFalse(self.running)
        self.assertEqual(self.current, OLD)
        self.assertEqual(self.ids, {OLD})
        self.assertEqual(list(self.state.iterdir()), [])

    def test_nm_136_tracks_generated_uuid_through_cleanup(self):
        self.add_error = UUID_READONLY
        direct.up(TAG, DEV)
        first, retry = [c for c in self.calls if c[:3] == ('nmcli', 'connection', 'add')]
        i = first.index('connection.uuid')
        self.assertEqual(retry, first[:i] + first[i+2:])
        self.assertEqual(self.current, GENERATED)
        self.assertEqual(json.loads((self.state/'active.json').read_bytes())['uuid'], GENERATED)
        self.assertTrue((self.state/(GENERATED + '.leases')).is_file())
        direct.down(TAG)
        self.assertIn(('systemctl', 'stop', 'piper-cat-direct-' + GENERATED), self.calls)
        self.assertEqual(self.current, OLD)
        self.assertEqual(self.ids, {OLD})
        self.assertFalse(list(self.state.iterdir()))

    def test_nm_136_activation_failure_removes_generated_profile(self):
        self.add_error = UUID_READONLY
        self.failure = 'NM'
        with self.assertRaisesRegex(RuntimeError, 'activation failed'):
            direct.up(TAG, DEV)
        self.assertEqual(self.current, OLD)
        self.assertEqual(self.ids, {OLD})
        self.assertFalse(list(self.state.iterdir()))

    def test_other_connection_add_errors_are_not_retried(self):
        self.add_error = 'nmcli connection 失败 Error: failed to modify connection.uuid: invalid UUID'
        with self.assertRaisesRegex(RuntimeError, 'invalid UUID'):
            direct.up(TAG, DEV)
        self.assertEqual(sum(c[:3] == ('nmcli', 'connection', 'add') for c in self.calls), 1)
        self.assertEqual(self.current, OLD)
        self.assertEqual(self.ids, {OLD})
        self.assertFalse(list(self.state.iterdir()))

    def assert_untouched(self, dev=DEV):
        self.calls.clear()
        with self.assertRaises((RuntimeError, ValueError)):
            direct.up(TAG, dev)
        self.assertFalse(any(c[0] not in ('nmcli','ip') or
                             (c[0]=='nmcli' and c[1]!='-g') for c in self.calls))

    def test_interface_must_be_explicit_free_and_wired(self):
        for bad in ('', 'wlan0', 'usb0', 'lo', 'piperusb0', '--help', 'en0\nfoo', 'x'*16):
            self.assert_untouched(bad)
        self.port['carrier'] = False
        self.assert_untouched()
        self.port['carrier'] = True
        self.link['master'] = 'br0'
        self.assert_untouched()
        del self.link['master']
        for family,scope in [('inet','link'), ('inet','global'), ('inet6','global')]:
            self.link['addr_info'] = [dict(family=family,scope=scope)]
            self.assert_untouched()

    def test_default_route_or_subnet_conflict_blocks_setup(self):
        for family in ('-4','-6'):
            self.routes[family].append(dict(dev=DEV, dst='default'))
            self.assert_untouched()
            self.routes[family].pop()
        for dst in ('192.168.246.2','192.168.246.0/24','192.168.0.0/16'):
            self.routes['-4'].append(dict(dev='wg0',dst=dst))
            self.assert_untouched()
            self.routes['-4'].pop()

    def test_multiple_or_absent_peers_never_start_dhcp(self):
        for self.replies in (['fe80::1'], ['fe80::1','fe80::2','fe80::3'], ['2001:db8::1']):
            with self.assertRaises(RuntimeError):
                direct.up(TAG,DEV)
            self.assertEqual(self.current, OLD)
        self.replies = ['fe80::2']
        self.neighbors.append(dict(dst='fe80::3',lladdr='72:a6:b6:38:96:43'))
        with self.assertRaises(RuntimeError):
            direct.up(TAG,DEV)
        self.assertFalse(any(c[0] == 'systemd-run' for c in self.calls))
        self.assertEqual(self.ids, {OLD})

    def test_mismatch_or_activation_failure_cleans_up(self):
        for field, value in [('failure','NM'),('failure','start'), ('lease_mac','00:11:22:33:44:55'),
                             ('arp','00:11:22:33:44:55'), ('route',dict(self.route,gateway=direct.LOCAL)),
                             ('route',dict(self.route,dev='wlan0'))]:
            original = getattr(self,field)
            setattr(self,field,value)
            with self.subTest(field=field,value=value), self.assertRaises(RuntimeError):
                direct.up(TAG,DEV)
            self.assertFalse(self.running)
            self.assertEqual(self.current,OLD)
            self.assertEqual(list(self.state.iterdir()), [])
            setattr(self,field,original)

    def test_cleanup_does_not_switch_back_if_operator_changed_connection(self):
        direct.up(TAG,DEV)
        self.current = OTHER
        self.ids.add(OTHER)
        direct.down(TAG)
        self.assertEqual(self.current,OTHER)
        self.assertEqual(self.ids,{OLD,OTHER})
        self.assertFalse(self.running)

    def test_next_session_recovers_abandoned_profile_even_if_dhcp_still_runs(self):
        direct.up(TAG, DEV)
        old_uid = self.uid
        self.owners.remove(TAG)
        direct.up(NEXT, DEV)
        self.assertEqual(self.ids, {OLD, self.uid})
        self.assertNotEqual(self.uid, old_uid)
        self.assertIn(('systemctl','stop','piper-cat-direct-'+old_uid), self.calls)
        direct.down(TAG)
        self.assertTrue(self.running)
        self.assertEqual(self.current, self.uid)
        direct.down(NEXT)
        self.assertEqual(self.current, OLD)
        self.assertFalse(list(self.state.iterdir()))

    def test_failed_cleanup_can_be_retried_when_service_already_exited(self):
        direct.up(TAG, DEV)
        self.failure = 'delete'
        with self.assertRaisesRegex(RuntimeError,'delete failed'):
            direct.down(TAG)
        self.assertFalse(self.running)
        self.assertTrue((self.state/'active.json').exists())
        self.owners.remove(TAG)
        self.failure = None
        direct.up(NEXT, DEV)
        direct.down(NEXT)
        self.assertEqual(self.ids, {OLD})
        self.assertFalse(list(self.state.iterdir()))

    def test_no_takeover_without_matching_hardware_and_proven_owner_exit(self):
        self.owners.remove(NEXT)
        self.assert_untouched_as_next(DEV)
        direct.up(TAG, DEV)
        self.owners.add(NEXT)
        self.assert_untouched_as_next(DEV)
        self.owners.remove(TAG)
        self.assert_untouched_as_next('eth0')
        old = self.port['mac']
        self.port['mac'] = '72:a6:b6:38:96:43'
        self.assert_untouched_as_next(DEV)
        self.port['mac'] = old
        path = self.state/'active.json'
        legacy = json.loads(path.read_bytes())
        del legacy['guarded']
        path.write_text(json.dumps(legacy))
        self.assert_untouched_as_next(DEV)
        self.assertTrue(self.running)
        self.assertEqual(self.current, self.uid)

    def assert_untouched_as_next(self, dev):
        self.calls.clear()
        with self.assertRaises(RuntimeError):
            direct.up(NEXT, dev)
        self.assertFalse(self.calls)

    def test_invalid_tag_and_unready_ssh(self):
        for tag in ('', '../../not-a-tag', '20261215-113000-aabbccdd/'):
            with self.assertRaises(ValueError):
                direct.up(tag, DEV)
        self.assertFalse(self.calls)
        direct.socket.create_connection.side_effect = ConnectionRefusedError()
        with self.assertRaisesRegex(RuntimeError, 'SSH'):
            direct.up(TAG, DEV)
        self.assertFalse(self.running)
        self.assertEqual(self.current, OLD)

    def test_retries_a_link_local_peer_without_leaving_active_profile(self):
        self.current = ''
        with patch.object(direct, '_probe', side_effect=[None, MAC]):
            direct.up(TAG, DEV)
        self.assertEqual(self.calls.count(('ethtool', '-r', DEV)), 2)
        direct.down(TAG)
        self.assertEqual(self.current, '')
        self.assertEqual(list(self.state.iterdir()), [])
