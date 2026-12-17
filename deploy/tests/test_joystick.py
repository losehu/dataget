"""Offline Cat/ARM pairing. Only the private base_feed probe runs local processes."""
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy import joystick, layout, transaction
from deploy.tests.test_layout import public_key


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'operator'
        self.home.mkdir()
        self.owner = os.getuid(), os.getgid()
        self.journal = transaction.Journal('20261214-123456-0123abcd', self.root/'state', create=True)


class NetworkTests(Fixture):
    def setUp(self):
        super().setUp()
        self.profile = self.root/'profiles/piper-x1w-direct.nmconnection'
        self.ports = [dict(name='eth0', carrier=True), dict(name='eth1', carrier=False),
                      dict(name='usb0', carrier=True)]
        for item in (patch.object(joystick, 'LINK_FILE', str(self.profile)),
                     patch.object(joystick.devices, 'scan', return_value={'ethernet': self.ports})):
            item.start()
            self.addCleanup(item.stop)
        self.direct = dict(dev='eth0', prefsrc='192.168.99.238')
        self.capture = dict(dev='eth0', prefsrc='192.168.1.3')
        self.route = {}
        self.default = self.address = ''
        self.old = '11000000-aaaa-bbbb-cccc-111111111111'
        self.current = self.old
        self.calls = []

    def ip(self, *args, **kwargs):
        self.calls.append(args)
        if args[:5] == ('ip', '-j', '-4', 'route', 'get'):
            if args[-1] == '192.168.1.1':
                return json.dumps([self.capture])
            if args[-1] == '192.168.1.2':
                return json.dumps([dict(dev='eth0', prefsrc='192.168.1.3')])
            self.assertEqual(args[-1], joystick.DEFAULT_HOST)
            return json.dumps([self.route]) if self.route else '[]'
        if args[:5] == ('ip', '-4', 'route', 'show', 'default'):
            return self.default
        if args[:5] == ('ip', '-4', '-o', 'addr', 'show'):
            return self.address
        if args[:3] == ('nmcli', '-g', 'GENERAL.CON-UUID'):
            return self.current
        if args == ('nmcli', 'connection', 'reload'):
            return ''
        if args[:6] == ('nmcli', '-w', '15', 'connection', 'up', 'uuid'):
            self.current = args[6]
            self.route = self.direct
            return ''
        if args[:4] == ('nmcli', 'connection', 'down', 'uuid'):
            self.current = ''
            return ''
        self.fail('Unexpected network operation ' + str(args))

    def configure(self, management='', **options):
        return joystick.configure_network(self.journal, options, management, self.ip)

    def test_free_interface_has_no_gateway_and_can_be_restored(self):
        cfg = self.configure()
        self.assertEqual(cfg['ipc_interface'], 'eth0')
        text = self.profile.read_text()
        self.assertIn('interface-name=eth0\n', text)
        self.assertIn('address1=192.168.99.238/24\n', text)
        self.assertIn('never-default=true\n', text)
        self.assertNotIn('gateway=', text)
        self.assertEqual(stat.S_IMODE(self.profile.stat().st_mode), 0o600)
        chosen = self.current
        self.assertNotEqual(chosen, self.old)
        joystick.undo_network(self.journal, self.ip)
        self.assertIn(('nmcli', 'connection', 'down', 'uuid', chosen), self.calls)
        self.journal.restore()
        joystick.undo_network(self.journal, self.ip, restored=True)
        self.assertEqual(self.current, self.old)
        self.assertFalse(self.profile.exists())

    def test_already_direct_is_reused_without_writes(self):
        self.route = self.direct
        self.assertEqual(self.configure()['ipc_interface'], 'eth0')
        self.assertFalse(self.profile.exists())
        self.assertFalse(any(cmd[0] == 'nmcli' for cmd in self.calls))
        self.assertNotIn('ipc_network', self.journal.meta)

    def test_ethernet_keeps_capture_and_management_out_of_ipc_selection(self):
        self.route = self.direct
        for opts in [dict(management='192.168.1.2'),
                     dict(connection_profile='ethernet', management='192.168.1.1'),
                     dict(connection_profile='ethernet', ipc_interface='eth0')]:
            with self.subTest(opts=opts), self.assertRaises(RuntimeError):
                self.configure(**opts)
        self.ports[1]['carrier'] = True
        with self.assertRaises(RuntimeError):
            self.configure(connection_profile='ethernet', ipc_interface='eth1')
        with self.assertRaises(RuntimeError):
            self.configure(management='192.168.99.7', ipc_interface='eth1')
        self.capture['dev'] = 'eth1'
        with self.assertRaises(RuntimeError):
            self.configure(connection_profile='ethernet', management='192.168.1.2')
        self.assertFalse(self.journal.meta['files'])
        self.assertFalse(any(cmd[0] == 'nmcli' for cmd in self.calls))

    def test_ethernet_uses_other_port_and_keeps_profile_when_reused(self):
        self.ports[1]['carrier'] = True
        self.direct['dev'] = 'eth1'
        cfg = self.configure(connection_profile='ethernet', management='192.168.1.1')
        self.assertEqual(cfg['connection_profile'], 'ethernet')
        self.assertEqual(cfg['ipc_interface'], 'eth1')
        self.assertEqual(joystick.target(cfg), cfg)
        self.assertIn('interface-name=eth1\n', self.profile.read_text())
        self.calls.clear()
        self.assertEqual(self.configure(**cfg), cfg)
        self.assertFalse(any(cmd[0] == 'nmcli' for cmd in self.calls))

    def test_unknown_capture_route_does_not_modify_ipc_port(self):
        for route in ({}, dict(self.capture,gateway='192.168.1.2'),
                      dict(self.capture,prefsrc='192.168.1.7'), dict(self.capture, dev='usb0')):
            self.capture = route
            with self.subTest(route=route), self.assertRaisesRegex(RuntimeError, '采集网口'):
                self.configure(connection_profile='ethernet')
        self.assertFalse(self.journal.meta['files'])
        self.assertFalse(any(cmd[0] == 'nmcli' for cmd in self.calls))

    def test_ethernet_rejects_overlapping_subnets_and_unknown_profile(self):
        self.assertNotIn('connection_profile', joystick.target({}))
        self.assertEqual(joystick.target({}), joystick.target(dict(connection_profile='usb_rndis')))
        with self.assertRaises(ValueError):
            joystick.target(dict(connection_profile='wifi'))
        for host,cidr in [('192.168.1.80','192.168.1.81/24'), ('192.168.0.80','192.168.0.81/23'),
                          ('192.168.56.80','192.168.56.81/24')]:
            with self.subTest(cidr=cidr), self.assertRaises(ValueError):
                joystick.target(dict(ipc_host=host,ipc_cidr=cidr,connection_profile='ethernet'))

    def test_refuse_management_default_configured_down_or_ambiguous_ports(self):
        with self.assertRaises(RuntimeError):
            self.configure(management='192.168.1.2')
        self.default = 'default via 192.168.1.1 dev eth0'
        with self.assertRaises(RuntimeError):
            self.configure(ipc_interface='eth0')
        self.default = ''
        self.address = 'eth0 inet 10.0.2.4/24 scope global'
        with self.assertRaises(RuntimeError):
            self.configure()
        self.address = ''
        with self.assertRaises(RuntimeError):
            self.configure(ipc_interface='eth1')
        self.ports[1]['carrier'] = True
        with self.assertRaises(RuntimeError):
            self.configure()
        self.assertFalse(self.journal.meta['files'])
        self.assertFalse(any(cmd[0] == 'nmcli' for cmd in self.calls))
        self.assertEqual(self.configure(ipc_interface='eth0')['ipc_interface'], 'eth0')

    def test_reject_route_via_gateway_after_activation(self):
        self.direct['gateway'] = '192.168.99.1'
        with self.assertRaises(RuntimeError):
            self.configure()
        self.assertIn('ipc_network', self.journal.meta)
        foreign = '22000000-aaaa-bbbb-cccc-222222222222'
        self.current = foreign
        joystick.undo_network(self.journal, self.ip)
        self.journal.restore()
        joystick.undo_network(self.journal, self.ip, restored=True)
        self.assertEqual(self.current, foreign)
        self.assertFalse(any('down' in c for c in self.calls))

    def test_target_requires_dedicated_private_subnet_and_ordinary_user(self):
        for bad in [dict(ipc_interface=dev) for dev in ('lo','usb0','piperusb0','name\neth0')] + [
                dict(ipc_user='root'), dict(ipc_user='bad user'), dict(ipc_host='8.8.8.8'),
                dict(ipc_host='192.168.56.3', ipc_cidr='192.168.56.4/24'),
                dict(ipc_host='192.168.99.238'), dict(ipc_host='192.168.99.255'),
                dict(ipc_host='192.168.98.106'), dict(ipc_cidr='192.168.99.0/24')]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                joystick.target(bad)


class PairingTests(Fixture):
    def setUp(self):
        super().setUp()
        self.request = dict(cat_user='labcat', ipc_user='operator', cat_key=public_key(5),
                            ipc_key=public_key(6), pair_id='1234567890abcdef',
                            ipc_host='10.42.0.50', ipc_cidr='10.42.0.60/24')
        self.generated = 0
        for mock in (patch.object(joystick.os, 'access', return_value=True),
                     patch.object(joystick.os, 'fchown'), patch.object(joystick.os, 'chown')):
            mock.start()
            self.addCleanup(mock.stop)

    def directory(self, path, owner):
        self.assertEqual(owner, self.owner)
        self.assertTrue(path.is_relative_to(self.home))
        path.mkdir(mode=0o700, parents=True, exist_ok=True)

    def keygen(self, *args, **kwargs):
        # Synthetic private placeholders and public key blobs. No ssh-keygen process.
        self.assertEqual(args[0], 'ssh-keygen')
        key = Path(args[-1])
        if args[1] == '-q':
            self.assertTrue(key.is_relative_to(self.journal.folder))
            self.generated += 1
            key.write_bytes(b'placeholder-' + bytes([self.generated]))
            return ''
        self.assertEqual(args[1], '-y')
        self.assertTrue(key.is_relative_to(self.home))
        return public_key(key.read_bytes()[-1]) + ' local-comment'

    def install(self):
        return joystick.arm_install(self.journal, self.home, self.owner, self.request,
                                    self.keygen, self.directory)

    def authorize(self, **request):
        joystick.relay_authorization(self.journal, self.home, self.owner,
                                     dict(self.request, **request), self.directory)

    def test_separate_private_keys_host_pinning_and_reinstall(self):
        personal = self.home / '.ssh/config'
        personal.parent.mkdir()
        personal.write_text('Host prior-host\n    User original\n')
        pub = self.install()
        self.assertEqual(pub, dict(relay=public_key(1), feed=public_key(2)))
        self.assertEqual(self.install(), pub)
        self.assertEqual(self.generated, 2)
        root = self.home / joystick.MANAGED
        for name in ('relay','feed','hosts','ssh_config','connection.json'):
            self.assertEqual(stat.S_IMODE((root/name).stat().st_mode), 0o600)
        hosts = (root/'hosts').read_text().splitlines()
        self.assertEqual(hosts, ['192.168.56.1 ' + self.request['cat_key'], '10.42.0.50 ' + self.request['ipc_key']])
        ssh = (root/'ssh_config').read_text()
        for line in ('User labcat', 'User operator', 'BindAddress 192.168.56.100',
                     'StrictHostKeyChecking yes', 'ForwardAgent no', 'IdentitiesOnly yes',
                     'BatchMode yes', 'ClearAllForwardings yes', 'RequestTTY no',
                     f'IdentityFile {root}/relay', f'IdentityFile {root}/feed',
                     f'ProxyCommand /usr/bin/ssh -F {root}/ssh_config -T x1w-cat-jump'):
            self.assertIn(line, ssh)
        self.assertNotIn('placeholder-', ssh)
        self.assertEqual(personal.read_text(), 'Host prior-host\n    User original\n')
        (root/'feed').chmod(0o644)
        with self.assertRaises(RuntimeError):
            self.install()

    def test_invalid_host_pin_and_private_key_symlink(self):
        original = self.request['ipc_key']
        self.request['ipc_key'] = original + '\n' + original
        with self.assertRaises(ValueError):
            self.install()
        self.assertFalse(self.generated)
        self.request['ipc_key'] = original
        root = self.home / joystick.MANAGED
        root.mkdir(parents=True, exist_ok=True)
        victim = self.home / 'other'
        victim.write_text('untouched')
        (root/'relay').symlink_to(victim)
        with self.assertRaises(RuntimeError):
            self.install()
        self.assertEqual(victim.read_text(), 'untouched')
        self.assertFalse(self.generated)

    def test_ethernet_switch_updates_jump_host_and_retires_old_relay_restriction(self):
        root = self.home / joystick.MANAGED
        auth = self.home / '.ssh/authorized_keys'
        auth.parent.mkdir(mode=0o700)
        first = public_key(7) + ' independent operator\n'
        auth.write_text(first)
        for profile, local, remote in [('usb_rndis','192.168.56.100','192.168.56.1'),
                                       ('ethernet','192.168.1.1','192.168.1.3'),
                                       ('usb_rndis','192.168.56.100','192.168.56.1')]:
            self.request.update(connection_profile=profile)
            pubs = self.install()
            self.authorize(relay=pubs['relay'])
            self.assertEqual((root/'hosts').read_text().splitlines(),
                             [remote + ' ' + self.request['cat_key'], '10.42.0.50 ' + self.request['ipc_key']])
            ssh = (root/'ssh_config').read_text()
            self.assertIn(f'Host x1w-cat-jump\n    HostName {remote}\n', ssh)
            self.assertIn(f'    BindAddress {local}\n', ssh)
            self.assertEqual(json.loads((root/'connection.json').read_text()), joystick.target(self.request))
            self.assertEqual(auth.read_text(), first + f'restrict,from="{local}",command="/usr/bin/nc '
                             '-4 -s 10.42.0.60 -w 20 10.42.0.50 22" ' + pubs['relay'] +
                             ' piper-install-x1w-' + self.request['pair_id'] + '\n')
        self.assertEqual(self.generated, 2)

    def test_relay_follows_only_paired_and_pinned_profiles(self):
        from deploy.joystick_relay import relay_args
        root = self.home / joystick.MANAGED
        auth = self.home / '.ssh/authorized_keys'
        profiles = ['ethernet', 'wifi']
        self.request.update(connection_profile='ethernet', relay_profiles=profiles)
        pubs = self.install()
        self.authorize(relay=pubs['relay'])
        self.assertIn('restrict,from="192.168.1.1,192.168.57.1",command=', auth.read_text())
        ssh = (root / 'ssh_config').read_text()
        self.assertIn(f'ProxyCommand /usr/bin/python3 -I -B {root}/relay.py', ssh)
        self.assertTrue((root / 'relay.py').is_file())
        for name, ip in [('ethernet','192.168.1.3'), ('wifi','192.168.57.2')]:
            args = relay_args(root, dict(connection_profile=name, paired_profiles=profiles))
            self.assertEqual(args, ['/usr/bin/ssh','-F',str(root/'ssh_config'),'-T','x1w-cat-'+name])
            self.assertIn(f'Host x1w-cat-{name}\n    HostName {ip}\n', ssh)
            self.assertIn(ip+' '+self.request['cat_key'], (root/'hosts').read_text().splitlines())
        for name, paired in [('wifi', ['ethernet']), ('wifi', 'wifi'),
                             ('usb_rndis', ['usb_rndis']), ('unknown', profiles)]:
            with self.assertRaises(ValueError):
                relay_args(root, dict(connection_profile=name, paired_profiles=paired))
        self.request.pop('relay_profiles')
        self.authorize(relay=pubs['relay'])
        self.assertEqual(auth.read_text().count(pubs['relay']), 1)
        self.assertNotIn('192.168.57.1', auth.read_text())

    def test_cat_relay_only_accepts_arm_and_fixed_destination(self):
        auth = self.home/'.ssh/authorized_keys'
        auth.parent.mkdir(mode=0o700)
        first = public_key(7) + ' independent operator\n'
        auth.write_text(first)
        self.authorize(relay=public_key(1))
        self.authorize(relay=public_key(1))
        self.assertEqual(len(auth.read_text().splitlines()), 2)
        self.authorize(relay=public_key(3))
        lines = auth.read_text().splitlines()
        self.assertEqual(lines[0], first.strip())
        self.assertEqual(lines[1], 'restrict,from="192.168.56.100",command="/usr/bin/nc -4 -s 10.42.0.60 '
                         '-w 20 10.42.0.50 22" ' + public_key(3) + ' piper-install-x1w-' + self.request['pair_id'])
        with self.assertRaises(ValueError):
            self.authorize(relay=public_key(1) + '\n' + public_key(2))
        with self.assertRaises(ValueError):
            self.authorize(relay=public_key(1), pair_id='bad\nlabel')
        self.journal.restore()
        self.assertEqual(auth.read_text(), first)

    def test_relay_preserves_unrelated_comment_and_refuses_unsafe_directory(self):
        auth = self.home/'.ssh/authorized_keys'
        auth.parent.mkdir(mode=0o700)
        before = public_key(9) + ' piper-install-x1w-' + self.request['pair_id'] + '\n'
        auth.write_text(before)
        auth.parent.chmod(0o770)
        with self.assertRaisesRegex(RuntimeError, '权限'):
            self.authorize(relay=public_key(1))
        auth.parent.chmod(0o700)
        self.authorize(relay=public_key(1))
        self.assertTrue(auth.read_text().startswith(before))

    def test_refuse_existing_unrestricted_authorization_and_shared_key(self):
        auth = self.home/'.ssh/authorized_keys'
        auth.parent.mkdir(mode=0o700)
        before = public_key(1) + ' unrestricted\n'
        auth.write_text(before)
        with self.assertRaises(RuntimeError):
            self.authorize(relay=public_key(1))
        self.assertEqual(auth.read_text(), before)
        self.install()
        keys = self.home / joystick.MANAGED
        (keys/'feed').write_bytes((keys/'relay').read_bytes())
        with self.assertRaises(RuntimeError):
            self.install()

    def test_preserve_previous_configuration_unless_pairing_selected(self):
        cfg = dict(enabled=True, source_command=['previous'], source={'key':'old'}, max_age_s=.15,
                   expected_hz=20, _链路='old', custom=[123])
        plan = dict(base=False, pair_joystick=False, arm_home='/home/operator')
        self.assertEqual(joystick.configure_base(cfg, plan), dict(cfg, enabled=False))
        plan.update(base=True)
        self.assertEqual(joystick.configure_base(cfg, plan), dict(cfg, require_for_record=True))
        plan.update(pair_joystick=True)
        out = joystick.configure_base(cfg, plan)
        self.assertEqual(out['source_command'], ['/usr/bin/ssh', '-F', '/home/operator/.config/piper-x1w/ssh_config',
                                                 '-T', 'x1w-ipc-feed'])
        self.assertEqual((out['source'], out['expected_hz'], out['heartbeat_s']), ({},50,2.0))
        self.assertEqual((out['max_age_s'], out['custom']), (.15,[123]))
        self.assertNotIn('_链路', out)
        self.assertEqual(cfg['source_command'], ['previous'])


class FeedTests(Fixture):
    def setUp(self):
        super().setUp()
        # The macOS system Python 3.9 measures time.monotonic from *process*
        # start. Give both processes a shared CLOCK_MONOTONIC epoch as on Linux.
        if sys.platform == 'darwin':
            (self.root/'sitecustomize.py').write_text(
                'import time\ntime.monotonic=lambda: time.clock_gettime(time.CLOCK_MONOTONIC)\n')
            clock = SimpleNamespace(monotonic=lambda: time.clock_gettime(time.CLOCK_MONOTONIC),
                                    sleep=time.sleep)
            for item in (patch.dict(os.environ, PYTHONPATH=str(self.root)),
                         patch.object(joystick, 'time', clock)):
                item.start()
                self.addCleanup(item.stop)
        app = self.home / layout.DOOR
        app.mkdir()
        shutil.copyfile(layout.ROOT / 'arm' / layout.DOOR / 'base_feed.py', app/'base_feed.py')
        self.settings = app/'base_velocity.json'
        self.original = app/'original'
        self.original.write_text('do not alter')
        self.fake = app/'simulated_source.py'
        self.fake.write_text("""
import sys, time
mode = sys.argv[1]
if mode == 'quiet':
    time.sleep(5)
    raise SystemExit
start = time.monotonic()
for n in range(300):
    t = start + n / (10 if mode == 'slow' else 50)
    time.sleep(max(0., t - time.monotonic()))
    stamp = (start + .0001 * n if mode == 'stale' else t) + 12345.
    print(f'{stamp:.6f},0.1,-0.2,0.4', flush=True)
    if mode == 'invalid':
        print(f'{stamp:.6f},nan,-0.2,0.4', flush=True)
""")

    def feed(self, mode, timeout=1.5):
        cfg = dict(enabled=mode != 'disabled', source_command=[sys.executable, '-u', str(self.fake), mode],
                   status_path=str(self.original), shm_path=str(self.original), expected_hz=50)
        self.settings.write_text(json.dumps(cfg))
        try:
            return joystick.probe(self.home, timeout=timeout, duration=.35)
        finally:
            self.assertEqual(self.original.read_text(), 'do not alter')
            self.assertEqual(json.loads(self.settings.read_text()), cfg)

    def test_cat_local_probes_only_paired_board(self):
        self.settings.write_text(json.dumps(dict(enabled=True, source_mode='cat_local')))
        def query(*args, **kwargs):
            self.assertEqual(args[0], '-c')
            self.assertIn('probe_local_ring',args[1])
            return '{"hz":50,"lines":800}'
        with patch('subprocess.Popen', side_effect=AssertionError('unexpected host feed')):
            self.assertEqual(joystick.probe(self.home, board=SimpleNamespace(py=query))['hz'], 50)
            with self.assertRaisesRegex(RuntimeError, 'RK3588'):
                joystick.probe(self.home)

    def test_real_base_feed_private_probe(self):
        result = self.feed('valid', timeout=4)
        self.assertTrue(40 <= result['hz'] <= 60)
        self.assertGreaterEqual(result['lines'], 11)

    def test_regular_arrivals_do_not_hide_stale_command_timestamps(self):
        # Packets arrive at 50 Hz, while their time only advances by 0.1 ms.
        # Reader.fresh() will reject them after the default 300 ms age limit.
        with self.assertRaises(RuntimeError):
            self.feed('stale', timeout=1.4)

    def test_nonfinite_values_bad_rate_timeout_or_disabled_rejected(self):
        for mode, timeout in [('invalid', 1.4), ('slow', 1.4), ('quiet', .6), ('disabled', .2)]:
            with self.subTest(mode=mode), self.assertRaises(RuntimeError):
                self.feed(mode, timeout)


if __name__ == '__main__':
    unittest.main()
