"""Offline discovery, rendering and conflict handling with synthetic sysfs and command mocks."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import call, patch

from deploy import devices


def load_module(filename):
    spec = importlib.util.spec_from_file_location('subject', filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def plan():
    return dict(arm_user='operator', arm_home='/home/operator', cat_home='/home/board', cat_user='board',
                arm_can=dict(name='can3', serial='LEAD-3', id_serial='Candle_LEAD-3'),
                cat_can=dict(name='can2', serial='FOLLOW', id_serial='Candle_FOLLOW'),
                rndis=dict(name='enx012', serial='NEW_BOARD', speed_mbps=5000))


def lan_plan():
    result = plan()
    result.pop('rndis')
    result.update(connection_profile='ethernet', ethernet={
        'arm': dict(name='enp3s0', mac='02:11:22:33:44:AB', carrier=True, speed_mbps=1000),
        'cat': dict(name='eth0', mac='02:11:22:33:44:CD', carrier=True, speed_mbps=1000)})
    return result


class DeviceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.net = Path(tmp.name) / 'net'
        self.net.mkdir()
        net = patch.object(devices, 'NET', self.net)
        net.start()
        self.addCleanup(net.stop)
        self.helper = load_module(devices.ROOT / 'cat/system-config' / devices.CAN_HELPER.lstrip('/'))
        self.helper.NET = self.net

    def interface(self, name, kind='280', driver='gs_usb', serial=''):
        net = self.net / name
        net.mkdir()
        (net / 'type').write_text(kind)
        (net / 'flags').write_text('0x81')
        parent = self.net.parent / ('usb-' + name)
        dev = parent / 'function'
        dev.mkdir(parents=True)
        (net / 'device').symlink_to(dev)
        (dev / 'driver').symlink_to(self.net.parent / driver)
        if serial:
            for key, value in dict(idVendor='2207', idProduct='0019', serial=serial, speed='5000').items():
                (parent / key).write_text(value)
        return net

    def test_read_only_scan(self):
        self.interface('can0')
        self.interface('can3', serial='LEAD-3')
        self.interface('piper_can', serial='FOLLOW')
        self.interface('usb0', '1', 'rndis_host', 'NEW_BOARD')
        self.interface('phone', '1', 'rndis_host', 'OTHER')
        (self.net / 'phone/device/../idVendor').write_text('1234')
        self.interface('eth0', '1', 'igc')
        self.interface('piperusb0', '1', 'gadget')
        (self.interface('wlan0', '1', 'iwlwifi') / 'wireless').mkdir()
        def properties(args, **kwargs):
            self.assertEqual(args[:5], ['udevadm', 'info', '-q', 'property', '-p'])
            serial = 'LEAD-3' if args[-1].endswith('can3') else 'FOLLOW'
            return devices.subprocess.CompletedProcess(args, 0, 'ID_SERIAL_SHORT=' + serial +
                                                       '\nID_SERIAL=Candle_' + serial + '\n')
        with patch.object(devices.subprocess, 'run', side_effect=properties):
            data = devices.scan()
        self.assertEqual([d['name'] for d in data['can']], ['can3', 'piper_can'])
        self.assertTrue(data['can'][0]['up'])
        self.assertEqual([d['name'] for d in data['ethernet']], ['eth0'])
        self.assertEqual(data['rndis'], [dict(name='usb0', serial='NEW_BOARD', speed_mbps=5000)])

    def test_render_and_bind(self):
        p = plan()
        original = dict(listen_profiles=[{'interface': 'old'}], data_interface='old', control_port=45440)
        for role in ('cat', 'arm'):
            cfg, net = devices.build_configs(role, p, {'cameras': [1]}, original)
            files = devices.system_files(role, p)
            self.assertEqual(cfg['leader'], 'piper_leader')
            self.assertEqual(cfg['adapter_serials'], {'piper_leader': 'Candle_LEAD-3', 'netcan0': 'Candle_FOLLOW'})
            self.assertEqual(cfg['cameras'], [1])
            self.assertEqual(net['can_serial'], cfg['remote_adapter_serial'])
            self.assertEqual(net['lock_file'], '/home/board/piper_wired_node/.can.lock')
            self.assertNotIn('listen_profiles', net)
            self.assertNotIn('data_interface', net)
            self.assertEqual(net['rndis_serial'], 'NEW_BOARD')
            self.assertEqual(net['control_port'], 45440)
            self.assertEqual(net['interface'], 'usb0' if role == 'cat' else 'piperusb0')
            binding = json.loads(files['/etc/piper/can.json'][0])
            self.assertEqual(binding['channel'], 'piper_can' if role == 'cat' else cfg['leader'])
            self.assertEqual(binding['serial'], p[role + '_can']['serial'])
            self.assertEqual(files[devices.CAN_HELPER][1], 0o755)
            for target, (text, mode) in files.items():
                self.assertTrue(target.startswith('/'))
                if target.endswith('.nmconnection'):
                    self.assertEqual(mode, 0o600)
                    self.assertIn(net['local_ip'] + '/24', text)
                if target.endswith('90-piper-follower-can.rules'):
                    self.assertFalse(any(line and not line.startswith('#') for line in text.splitlines()))
                elif target.endswith('.rules'):
                    self.assertIn('NEW_BOARD' if 'rndis' in target else 'LEAD-3', text)
        self.assertEqual(original['data_interface'], 'old')
        self.assertEqual(devices.gadget_files()['/etc/init.d/.usb_config'][0].strip(), 'usb_rndis_en')
        for name in ('can0', 'can4'):
            p['arm_can'].update(name=name, up=True)
            self.assertEqual(devices.build_configs('arm', p, {}, {})[0]['leader'], name)

    def test_reject_mismatch(self):
        p = plan()
        for serial in ('', 'a"bad', '*', 'unsafe\nline', '../sys'):
            with self.assertRaises(ValueError):
                devices.arm_usb_files(dict(p['rndis'], serial=serial))
        p['rndis']['speed_mbps'] = 480
        with self.assertRaises(ValueError):
            devices.build_configs('arm', p, {}, {})
        with patch.object(devices, 'scan', return_value={'rndis': [p['rndis']]}), \
                patch.object(devices.subprocess, 'run') as run:
            with self.assertRaises(ValueError):
                devices.bind_rndis('NEW_BOARD')
            run.assert_not_called()

    def test_runtime_checks_real_usb_identity(self):
        profiles = load_module(devices.ROOT / 'arm/piper_teleop_cat_door/transport_profiles.py')
        self.interface('piperusb0', '1', 'rndis_host', 'NEW_BOARD')
        network = devices.build_configs('arm', plan(), {}, {})[1]
        with patch.object(profiles, 'Path', return_value=self.net):
            profiles.validate_arm_device(network)
            with self.assertRaises(RuntimeError):
                profiles.validate_arm_device(dict(network, rndis_serial='WRONG'))

    def test_ethernet_binding_is_explicit_on_both_ends(self):
        p = lan_plan()
        old = dict(rndis_serial='OLD', data_local_ip='old', data_peer_ip='old', data_interface='old',
                   interface='eth1', listen_profiles=[dict(interface='usb0')], ethernet_mac='old')
        for role, peer in [('arm','cat'),('cat','arm')]:
            cfg, net = devices.build_configs(role, p, {}, old)
            self.assertEqual(cfg['connection_profile'], 'ethernet')
            self.assertEqual(net['connection_profile'], 'ethernet')
            self.assertEqual(net['interface'], p['ethernet'][role]['name'])
            self.assertEqual(net['ethernet_interface'], net['interface'])
            self.assertEqual(net['ethernet_mac'], p['ethernet'][role]['mac'].lower())
            self.assertEqual(net['peer_ethernet_mac'], p['ethernet'][peer]['mac'].lower())
            self.assertEqual((net['local_ip'], net['peer_ip']), (devices.LAN_IP[role], devices.LAN_IP[peer]))
            self.assertFalse({'rndis_serial','data_interface','data_local_ip','data_peer_ip','listen_profiles'} & net.keys())
            self.assertFalse(any('rndis' in k or 'usb_config' in k or k.endswith('.nmconnection')
                                 for k in devices.system_files(role, p)))
            usb = devices.build_configs(role, plan(), {}, net)[1]
            self.assertNotIn('peer_ethernet_mac', usb)
            self.assertNotIn('ethernet_mac', usb)
            self.assertNotIn('ethernet_interface', usb)
            self.assertEqual(usb['rndis_serial'], 'NEW_BOARD')
        self.assertEqual(old['interface'], 'eth1')
        self.assertEqual(p['ethernet']['cat']['mac'], '02:11:22:33:44:CD')

    def test_invalid_lan_plan_never_falls_back(self):
        for role in ('arm','cat'):
            for change in [dict(name=name) for name in ('lo','piperusb0','usb0','bad/name','x\nfoo','z'*16)] + [
                    dict(mac=''), dict(mac='00:00:00:00:00:00'), dict(mac='01:00:00:00:00:01'),
                    dict(mac='ff:ff:ff:ff:ff:ff'), dict(carrier=False), dict(carrier=1),
                    dict(speed_mbps=100), dict(speed_mbps='1000'), dict(speed_mbps=0)]:
                p = lan_plan()
                p['ethernet'][role].update(change)
                with self.subTest(role=role, change=change), self.assertRaises(ValueError):
                    devices.build_configs('arm', p, {}, {})
        p = lan_plan()
        p['ethernet']['cat']['mac'] = p['ethernet']['arm']['mac'].lower()
        with self.assertRaisesRegex(ValueError, '重复'):
            devices.build_configs('cat', p, {}, {})
        with self.assertRaises(ValueError):
            devices.build_configs('arm', dict(plan(), connection_profile='ethernet'), {}, {})
        with self.assertRaises(ValueError):
            devices.system_files('arm', dict(plan(), connection_profile='ethernet\nother'))

    def test_runtime_checks_ethernet_identity_speed_and_fixed_endpoints(self):
        p = lan_plan()
        for port in p['ethernet'].values():
            path = self.interface(port['name'], '1', 'igc')
            (path/'address').write_text(port['mac'])
            (path/'speed').write_text('1000\n')
        for role, source in [('arm','arm/piper_teleop_cat_door'), ('cat','cat/piper_wired_node'),
                             ('cat','arm/piper_teleop_cat_door/cat_side')]:
            profiles = load_module(devices.ROOT / source / 'transport_profiles.py')
            net = devices.build_configs(role, p, {}, {})[1]
            path = self.net / net['interface']
            with self.subTest(source=source), patch.object(profiles,'Path',return_value=self.net):
                self.assertEqual(profiles.endpoint_profiles(net), [net])
                profiles.validate_arm_device(net)
                with self.assertRaises(RuntimeError):
                    profiles.endpoint_profiles(dict(net, listen_profiles=[dict(interface='usb0')]))
                if role == 'arm':
                    self.assertEqual(profiles.arm_network(net,'ethernet'), net)
                    with self.assertRaises(RuntimeError):
                        profiles.arm_network(net,'usb_rndis')
                for changes in [dict(ethernet_mac='02:00:11:22:33:44'), dict(ethernet_interface='eth1'),
                                dict(interface='eth1'), dict(peer_ip='192.168.56.1'), dict(local_ip='10.0.0.1')]:
                    with self.assertRaises(RuntimeError):
                        profiles.validate_arm_device(dict(net, **changes))
                (path/'speed').write_text('100')
                with self.assertRaisesRegex(RuntimeError, '1000 Mbps'):
                    profiles.validate_arm_device(net)
                (path/'speed').write_text('1000')
                (path/'phy80211').mkdir()
                with self.assertRaisesRegex(RuntimeError, '身份'):
                    profiles.validate_arm_device(net)
                (path/'phy80211').rmdir()

    def test_legacy_udev_and_no_implicit_ethernet(self):
        profiles = load_module(devices.ROOT / 'arm/piper_teleop_cat_door/transport_profiles.py')
        rule = self.net / 'legacy.rules'
        line = 'ACTION=="add", ATTRS{serial}=="NEW-USB", NAME="piperusb0"\n'
        rule.write_text(line)
        with patch.object(profiles, 'Path', return_value=rule):
            self.assertEqual(profiles._rndis_serial({}), 'NEW-USB')
            self.assertEqual(profiles._rndis_serial({'rndis_serial': 'OTHER'}), 'OTHER')
            rule.write_text(line + line.replace('NEW-USB', 'OTHER'))
            self.assertIsNone(profiles._rndis_serial({}))
        net = devices.build_configs('arm', plan(), {}, {'ethernet_mac': 'old'})[1]
        with self.assertRaises(RuntimeError):
            profiles.arm_network(net, 'ethernet')
        endpoint = profiles.arm_network(dict(net, ethernet_interface='eth7',
                                             ethernet_mac='22:33:44:55:66:77'), 'ethernet')
        self.assertEqual(endpoint['interface'], 'eth7')

    def test_helper_requires_full_udev_identity(self):
        self.interface('can3', serial='LEAD-3')
        binding = devices._binding('arm', plan())
        with patch.object(self.helper.subprocess, 'check_output') as read:
            read.return_value = 'ID_SERIAL_SHORT=LEAD-3\nID_SERIAL=wrong\n'
            with self.assertRaisesRegex(RuntimeError, 'identity mismatch'):
                self.helper.locate(binding)
            read.return_value = 'ID_SERIAL_SHORT=LEAD-3\nID_SERIAL=Candle_LEAD-3\n'
            self.assertEqual(self.helper.locate(binding), 'can3')

    def test_usb_rename_scoped_to_selected_device(self):
        p = plan()
        with patch.object(devices, 'scan', return_value={'rndis': [p['rndis']]}), \
                patch.object(devices.subprocess, 'run') as run:
            devices.bind_rndis('NEW_BOARD')
            self.assertEqual(run.call_args_list, [
                call(['ip', 'link', 'set', 'dev', 'enx012', 'down'], check=True),
                call(['ip', 'link', 'set', 'dev', 'enx012', 'name', 'piperusb0'], check=True),
                call(['ip', 'link', 'set', 'dev', 'piperusb0', 'up'], check=True)])
            run.reset_mock()
            (self.net / 'piperusb0').mkdir()
            with self.assertRaises(RuntimeError):
                devices.bind_rndis('NEW_BOARD')
            run.assert_not_called()

    def test_duplicate_or_occupied_can_refused(self):
        self.interface('can0', serial='LEAD-3')
        self.interface('can3', serial='LEAD-3')
        binding = devices._binding('arm', plan())
        with patch.object(self.helper.subprocess, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'Duplicate'):
                self.helper.ensure(binding)
            (self.net / binding['channel']).mkdir()
            with patch.object(self.helper, 'locate', return_value='can3'):
                with self.assertRaisesRegex(RuntimeError, 'occupied'):
                    self.helper.ensure(binding)
            run.assert_not_called()

    def test_active_can_never_reset(self):
        p = plan()
        p['arm_can'].update(name='can0', up=True)
        binding = devices._binding('arm', p)
        with patch.object(self.helper, 'locate', return_value='can0'), \
                patch.object(self.helper, 'status', return_value=(True, {'bittiming': {'bitrate': 1000000}})) as status, \
                patch.object(self.helper.subprocess, 'run') as run:
            self.helper.ensure(binding)
            status.return_value = True, {'bittiming': {'bitrate': 500000}}
            with self.assertRaises(RuntimeError):
                self.helper.ensure(binding)
            run.assert_not_called()

    def test_can_up_only_touches_chosen_follower(self):
        self.interface('can0')
        binding = devices._binding('cat', plan())
        current = ['can2']
        def change(args, check):
            self.assertEqual(args[:5], ['ip', 'link', 'set', 'dev', current[0]])
            if args[5] == 'name':
                current[0] = args[6]
        with patch.object(self.helper, 'locate', side_effect=lambda b: current[0]), \
                patch.object(self.helper, 'status', side_effect=[(False, {}), (True, {'bittiming': {'bitrate': 1000000}})]), \
                patch.object(self.helper.subprocess, 'run', side_effect=change) as run:
            self.helper.ensure(binding)
            self.assertEqual(current, ['piper_can'])
            self.assertEqual(run.call_count, 4)


if __name__ == '__main__':
    unittest.main()
