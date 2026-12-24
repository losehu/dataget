"""Render both installations from shipped templates into a temporary staging tree only."""
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deploy import layout
from deploy.tests.test_devices import lan_plan


def public_key(byte):
    # Synthetic public-key blobs. No key generator, files or SSH connections.
    wire = b'\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20' + bytes([byte]) * 32
    return 'ssh-ed25519 ' + base64.b64encode(wire).decode()


def pair():
    cameras = layout.json_at(layout.ROOT / 'cat' / layout.NODE / 'config.json')['cameras']
    assignments = {}
    for i, cam in enumerate(cameras):
        cam.update(serial=str(100000000000 + i), factory_serial=str(900000000000 + i),
                   usb_path=f'3-1.{i+1}', usb_speed_mbps=5000)
        assignments[cam['name']] = dict(factory_serial=cam['factory_serial'])
    return dict(arm_user='arm-team', arm_home='/home/arm-team', arm_uid=1102, arm_gid=1203,
                cat_user='cat-lab', cat_home='/home/cat-lab',
                arm_can=dict(name='can2', serial='NEW-A', id_serial='candle_NEW-A'),
                cat_can=dict(name='can1', serial='NEW-C', id_serial='candle_NEW-C'),
                rndis=dict(name='enx01', serial='NEW-USB', speed_mbps=5000),
                cameras=cameras, assignments=assignments, base=False, pair_id='1a2b3c4d5e6f7a8b',
                storage_pub=public_key(1), archive_pub=public_key(2))


def lan_pair():
    p = pair()
    p.pop('rndis')
    p.update(connection_profile='ethernet', ethernet=lan_plan()['ethernet'])
    return p


class LayoutTests(unittest.TestCase):
    def test_rollback_keeps_runner_without_copying_keys(self):
        installed = self.work / 'installed'
        snapshot = self.work / 'session'
        (installed / 'deploy').mkdir(parents=True)
        runner = installed / 'deploy/runner.py'
        runner.write_text('# installed version')
        (installed / 'deploy/link.key').write_bytes(b'private')
        (installed / 'install.sh').write_text('#!/bin/bash')
        with patch.object(layout, 'ROOT', installed):
            layout.snapshot_assistant(snapshot)
        runner.unlink()
        self.assertEqual((snapshot / 'deploy/runner.py').read_text(), '# installed version')
        self.assertFalse((snapshot / 'deploy/link.key').exists())

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.plan = pair()

    def render(self, role):
        stage = self.work / role / 'source'
        home = self.work / role / 'home'
        layout.stage_sources(role, stage)
        output = {}
        for path, content, mode in layout.application(role, self.plan, home, stage):
            rel = str(path.relative_to(home))
            self.assertNotIn(rel, output)
            output[rel] = content, mode
        return output

    def test_swing_model_is_shipped_and_installed(self):
        from deploy import transport
        model = Path('arm/piper_teleop_cat_door/bag_sway.onnx')
        self.assertTrue(layout.runtime_source(Path(model.name)))
        self.assertIn(model, set(transport.deploy_files()))

    def test_legacy_mount_files_are_not_installed(self):
        stage = self.work / 'stage'
        door = stage / layout.DOOR
        door.mkdir(parents=True)
        for name in ('leader_mount.json', 'leader_mount.pending.json'):
            self.assertFalse(layout.runtime_source(Path(name)))
            (door / name).write_text('{"position": "left", "adapter_serial": "old"}')
        out = list(layout.application('arm', self.plan, self.work / 'home', stage))
        self.assertFalse(any(p.match('leader_mount*.json') for p, _, _ in out))

    def test_both_endpoints_use_selected_hardware(self):
        arm, cat = self.render('arm'), self.render('cat')
        a, c = arm[layout.DOOR + '/config.json'], cat[layout.NODE + '/config.json']
        self.assertEqual((a[1], c[1]), (0o600, 0o600))
        self.assertEqual((a[0]['gripper_effort'], c[0]['gripper_effort']), (5000, 5000))
        self.assertEqual(a[0]['leader_gripper_closed_raw'], 0)
        self.assertEqual(a[0]['data_root'], '/mnt/piper_cat')
        self.assertEqual(c[0]['data_root'], '/home/cat-lab/' + layout.DATA)
        self.assertEqual(c[0]['data_root'], a[0]['remote_data_root'])
        for key in ('leader', 'follower', 'adapter_serials', 'remote_adapter_serial',
                    'cameras', 'width', 'height', 'fps', 'connection_profile'):
            self.assertEqual(a[0][key], c[0][key], key)
        self.assertEqual(a[0]['adapter_serials'][a[0]['leader']], 'candle_NEW-A')
        self.assertEqual([cam['serial'] for cam in c[0]['cameras']],
                         [cam['serial'] for cam in self.plan['cameras']])
        arm_net, cat_net = arm[layout.SHARED + '/network.json'], cat[layout.NODE + '/network.json']
        self.assertEqual((arm_net[1], cat_net[1]), (0o600, 0o600))
        self.assertEqual(arm_net[0]['peer_ip'], cat_net[0]['local_ip'])
        self.assertEqual(cat_net[0]['peer_ip'], arm_net[0]['local_ip'])
        for net, interface in ((arm_net[0], 'piperusb0'), (cat_net[0], 'usb0')):
            self.assertEqual(net['connection_profile'], 'usb_rndis')
            self.assertEqual(net['interface'], interface)
            self.assertEqual(net['can_serial'], a[0]['remote_adapter_serial'])
            self.assertEqual(net['rndis_serial'], 'NEW-USB')
            self.assertEqual(net['key_file'], 'link.key')
            self.assertFalse(net.get('listen_profiles'))
        for key in ('control_port', 'video_port', 'can_channel', 'lock_file'):
            self.assertEqual(arm_net[0][key], cat_net[0][key], key)
        self.assertIn('/home/cat-lab/', cat_net[0]['lock_file'])
        self.assertIn('cat-lab@', arm['piper_live_archive/live_archive.py'][0])
        self.assertIn('/home/cat-lab/', cat['piper_archive/archive_serve.py'][0])

    def test_full_install_upgrades_only_the_previous_gripper_default(self):
        for role in ('arm', 'cat'):
            original = {'gripper_effort': 500}
            cfg, _ = layout.configs(role, self.plan, original)
            self.assertEqual(cfg['gripper_effort'], 5000)
            self.assertEqual(original['gripper_effort'], 500)
            for flag in ('rebind', 'supplement'):
                cfg, _ = layout.configs(role, {**self.plan, flag: True}, original)
                self.assertEqual(cfg['gripper_effort'], 500)
            for custom in (0, 320, 1250, 5000):
                cfg, _ = layout.configs(role, self.plan, {'gripper_effort': custom})
                self.assertEqual(cfg['gripper_effort'], custom)

    def test_update_keeps_tuning_and_replaces_stale_bindings(self):
        door = self.work / 'arm/home' / layout.DOOR
        door.mkdir(parents=True)
        original = dict(follow_preset='standard', leader='old', leader_gripper_closed_raw=-8123,
                        default_task='Keep this', mit_assist={'custom': 5}, home_plan={'enabled': True})
        (door / 'config.json').write_text(json.dumps(original))
        for name in ('mit_assist_filtered.json', 'mit_assist.json', 'live_archive.json'):
            (door / name).write_text('{"custom": 7}')
        (door / 'home_plan.json').write_text('{"enabled": true}')
        (door / 'base_velocity.json').write_text('{"source_command": ["my-feed"]}')
        self.plan.update(base=True, mode=[640, 480, 30])
        out = self.render('arm')
        cfg = out[layout.DOOR + '/config.json'][0]
        for key in ('leader_gripper_closed_raw', 'default_task', 'mit_assist', 'follow_preset'):
            self.assertEqual(cfg[key], original[key])
        self.assertNotEqual(cfg['leader'], original['leader'])
        self.assertNotIn('home_plan', cfg)
        self.assertEqual([cfg[k] for k in ('width', 'height', 'fps')], self.plan['mode'])
        self.assertEqual(out[layout.DOOR + '/home_plan.json'][0], {'enabled': False})
        for name in ('mit_assist_filtered.json', 'mit_assist.json', 'live_archive.json'):
            self.assertNotIn(layout.DOOR + '/' + name, out)
        base = out[layout.DOOR + '/base_velocity.json'][0]
        self.assertTrue(base['enabled'] and base['require_for_record'])
        self.assertEqual(base['source_command'], ['my-feed'])

    def test_clean_install_launchers_and_source_allowlist(self):
        out = self.render('arm')
        for module in ('video_archive.py', 'video_episode.py'):
            self.assertIn('piper_live_archive/' + module, out)
        self.assertIn(layout.DOOR + '/episode_video.py', out)
        self.assertTrue(json.loads(out[layout.DOOR + '/live_archive.json'][0])['compress_hevc'])
        launcher = out['Desktop/Piper-LubanCat-开门版.desktop']
        self.assertEqual(launcher[1], 0o755)
        self.assertIn('Exec=/home/arm-team/piper_teleop_cat_door/start.sh', launcher[0])
        self.assertEqual(out[layout.DOOR + '/start.sh'][1], 0o755)
        self.assertIn('/home/arm-team/piper_teleop_cat/', out[layout.DOOR + '/start.sh'][0])
        self.assertEqual(out[layout.DOOR + '/home_plan.json'][0], {'enabled': False})
        self.assertFalse(out[layout.DOOR + '/base_velocity.json'][0]['enabled'])
        self.assertIn('/home/arm-team/.ssh/config-x1w-base',
                      out[layout.DOOR + '/base_velocity.json'][0]['source_command'])
        self.assertNotIn(layout.SHARED + '/network.arm.json', out)
        for path in ('home_planner.py', 'robot_model/arm.py', '.ssh/config', 'link.key',
                     'test_mit_offline.py', 'cat_side/wired_node.py', 'logs/session.json', 'raw/1.hdf5'):
            self.assertFalse(layout.runtime_source(Path(path)), path)
        self.assertFalse(any(p.endswith(('home_planner.py', 'link.key')) for p in out))

    def test_offline_package_with_no_home_plan_still_overrides_old_plan(self):
        home = self.work / 'home'
        plan = home / layout.DOOR / 'home_plan.json'
        plan.parent.mkdir(parents=True)
        plan.write_text('{"enabled":true}')
        rendered = {p: value for p, value, mode in
                    layout.application('arm', self.plan, home, self.work / 'empty-package')}
        self.assertEqual(rendered[plan], {'enabled': False})

    def test_system_templates_use_bound_names_and_rndis_only(self):
        for role in ('arm', 'cat'):
            output = {}
            for path, text, mode in layout.system(role, self.plan):
                self.assertNotIn(path, output)
                output[path] = text, mode
            profiles = [item for path, item in output.items() if path.endswith('.nmconnection')]
            self.assertEqual(len(profiles), 1)
            self.assertEqual(profiles[0][1], 0o600)
            self.assertIn('192.168.56.', profiles[0][0])
            self.assertIn('never-default=true', profiles[0][0])
            self.assertNotIn('piper-follower-can-up', layout.SERVICES[role])
            binding = json.loads(output['/etc/piper/can.json'][0])
            self.assertEqual(binding['id_serial'], self.plan[role + '_can']['id_serial'])
            self.assertEqual(output['/usr/local/sbin/piper-wired-can-up.py'][1], 0o755)
            if role == 'arm':
                self.assertEqual(output['/etc/piper-cat/storage_transport'][0], 'usb_rndis\n')
                sudoers, mode = output['/etc/sudoers.d/piper-storage']
                self.assertEqual(mode, 0o440)
                self.assertIn('arm-team ALL=', sudoers)
                self.assertNotIn('ethernet', sudoers)
                mount = output['/usr/local/sbin/piper-cat-storage-launch'][0]
                self.assertIn('uid=1102,gid=1203,', mount)
                self.assertIn('cat-lab@', mount)
                self.assertIn('/home/cat-lab/', mount)
            else:
                for name in ('piper-cat-node', 'piper-cat-video'):
                    unit = output['/etc/systemd/system/' + name + '.service'][0]
                    self.assertIn('User=cat-lab\n', unit)
                    self.assertIn('WorkingDirectory=/home/cat-lab/' + layout.NODE, unit)

    def test_authorization_rotation_and_restrictions(self):
        unrelated = public_key(3) + ' independent-operator\n'
        first = layout.authorized(unrelated, self.plan)
        self.assertEqual(layout.authorized(first, self.plan), first)
        self.assertTrue(first.startswith(unrelated))
        self.assertEqual(first.count('restrict,from="192.168.56.100",command='), 2)
        self.assertIn('command="internal-sftp" ' + self.plan['storage_pub'], first)
        self.assertIn('/home/cat-lab/piper_archive/archive_serve.py" ' + self.plan['archive_pub'], first)
        rotated = layout.authorized(first, dict(self.plan, storage_pub=public_key(4)))
        self.assertNotIn(self.plan['storage_pub'], rotated)
        self.assertEqual(rotated.count(self.plan['archive_pub']), 1)
        with self.assertRaises(ValueError):
            layout.authorized(first, dict(self.plan, archive_pub=public_key(4) + '\nother'))

    def test_ethernet_does_not_enable_usb_or_reuse_an_old_port(self):
        self.plan = lan_pair()
        for role, endpoint, peer, iface, folder in (
                ('arm','192.168.1.1','192.168.1.3','enp3s0',layout.SHARED),
                ('cat','192.168.1.3','192.168.1.1','eth0',layout.NODE)):
            out = self.render(role)
            cfg = out[layout.APP[role]+'/config.json'][0]
            self.assertEqual(cfg['connection_profile'], 'ethernet')
            self.assertEqual(cfg['gripper_effort'], 5000)
            net = out[folder+'/network.json'][0]
            self.assertEqual((net['local_ip'], net['peer_ip'], net['interface']), (endpoint,peer,iface))
            self.assertNotIn('listen_profiles', net)
            self.assertNotIn('rndis_serial', net)
            self.assertNotIn('eth1', json.dumps(net))
            system = {path:(text,mode) for path,text,mode in layout.system(role, self.plan)}
            self.assertNotIn('/etc/init.d/.usb_config', system)
            self.assertFalse(any(path.endswith('.nmconnection') or 'rndis' in path for path in system))
            if role == 'arm':
                self.assertEqual(system['/etc/piper-cat/storage_transport'], ('ethernet\n',0o600))
                sudoers = 'arm-team ALL=(root) NOPASSWD: /usr/local/sbin/piper-cat-storage-transport ethernet\n'
                self.assertEqual(system['/etc/sudoers.d/piper-storage'], (sudoers,0o440))
                self.assertIn("'ethernet': ('192.168.1.1', '192.168.1.3')",
                              system['/usr/local/sbin/piper-cat-storage-launch'][0])

    def test_switching_profiles_restricts_archive_and_storage_to_one_source(self):
        other = layout.authorized('', dict(self.plan, pair_id='0102030405060708',
                                           storage_pub=public_key(5), archive_pub=public_key(6)))
        current = layout.authorized(other, self.plan)
        eth = layout.authorized(current, lan_pair())
        self.assertTrue(eth.startswith(other))
        self.assertEqual(eth[len(other):].count('restrict,from="192.168.1.1",command='), 2)
        self.assertNotIn('192.168.56.100', eth[len(other):])
        self.assertEqual(layout.authorized(eth, lan_pair()), eth)
        self.assertEqual(layout.authorized(eth, self.plan), current)

    def test_invalid_installation_targets(self):
        for user, home in [('root', '/home/root'), ('arm', '/tmp/arm'), ('bad user', '/home/bad user')]:
            with self.assertRaises(ValueError):
                layout.account(user, home)
        for desktop in ('/etc', '/home/arm-team', '/home/arm-team/../cat'):
            with self.assertRaises(ValueError):
                layout.desktop(Path(self.plan['arm_home']), dict(self.plan, desktop=desktop))
        with self.assertRaises(ValueError):
            layout.configs('arm', dict(self.plan, mode=[1920, 1080, 90]), {})


if __name__ == '__main__':
    unittest.main()
