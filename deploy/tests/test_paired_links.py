"""Offline integration of the wizard, deployed network profiles, mounts and restricted archive keys."""
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from deploy import devices, extra_links, layout, wifi, wifi_peer, timesync
from deploy.tests.test_layout import lan_pair, pair
from deploy.tests.test_wifi import ARM, CAT, UPLINK, SECRET


def profiles(folder):
    spec = importlib.util.spec_from_file_location('profiles',layout.ROOT / folder / 'transport_profiles.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PairedLinksTest(unittest.TestCase):
    def setUp(self):
        self.arm = profiles('arm/piper_teleop_cat_door')
        self.cat = profiles('cat/piper_wired_node')
        self.plan = dict(lan_pair(),add_usb=True,rndis=pair()['rndis'],
                         wifi=wifi.build(UPLINK,CAT,mode='lan',psk=SECRET))

    def test_three_choices_point_to_the_same_cat(self):
        plan = self.plan
        arm,cat = (layout.configs(role,plan,{})[1] for role in ('arm','cat'))
        self.assertEqual(arm['connection_profile'],'ethernet')
        self.assertEqual(arm['paired_profiles'],['ethernet','usb_rndis','wifi'])
        self.assertNotIn('listen_profiles',arm)
        for obj in (arm,cat):
            self.assertNotIn(plan['wifi']['psk'],json.dumps(obj))
            self.assertNotIn('ssid',json.dumps(obj))
        listeners = self.cat.endpoint_profiles(cat)
        self.assertEqual(len(listeners),3)
        original = dict(arm)
        for listener in listeners:
            name = listener['connection_profile']
            arm = self.arm.arm_network(arm,name)
            self.assertEqual(arm['local_ip'],listener['peer_ip'])
            self.assertEqual(arm['peer_ip'],listener['local_ip'])
            self.assertIn(arm['peer_ip'],self.arm.storage_source(name))
            self.assertEqual(arm['can_serial'],listener['can_serial'])
        self.assertEqual(self.arm.arm_network(arm,'ethernet'),original)
        rule = layout.storage_sudo(plan)
        self.assertEqual(len(rule.splitlines()),3)
        self.assertNotIn('*',rule)
        auth = layout.authorized('existing\n',plan)
        self.assertEqual(auth.count('from="192.168.1.1,192.168.56.100,192.168.57.1"'),2)
        self.assertEqual(layout.authorized(auth, plan),auth)
        reduced = layout.authorized(auth, lan_pair())
        self.assertNotIn('192.168.57.1',reduced)
        self.assertTrue(reduced.startswith('existing\n'))

    def test_legacy_wired_pair_and_conflicting_metadata_fail_closed(self):
        old = layout.configs('arm',lan_pair(),{})[1]
        with self.assertRaisesRegex(RuntimeError,'WiFi'):
            self.arm.arm_network(old,'wifi')
        cat = layout.configs('cat',self.plan,{})[1]
        for changes in (dict(wifi_interface='usb0'),dict(wifi_mac='ff:ff:ff:ff:ff:ff'),
                        dict(paired_profiles=['ethernet','wifi','wifi']),dict(rndis_serial=''),
                        dict(listen_profiles=[dict(peer_ip='192.168.1.4')])):
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                self.cat.endpoint_profiles(dict(cat,**changes))
        for role in ('arm','cat'):
            base = layout.configs(role,pair(),{})[1]
            self.assertNotIn('wifi_mac',base)
            self.assertNotIn('paired_profiles',base)
        plan = dict(pair(), wifi=wifi.build(ARM, CAT, mode='ap'))
        arm = layout.configs('arm',plan,{})[1]
        self.assertEqual(arm['paired_profiles'], ['usb_rndis','wifi'])
        with self.assertRaises(RuntimeError):
            self.arm.arm_network(arm, 'ethernet')

    def test_add_usb_keeps_wifi_without_reading_credentials(self):
        primary = dict(self.plan,add_usb=False)
        current = {role:layout.configs(role,primary,{})[1] for role in ('arm','cat')}
        bound = {role:dict(name=n['wifi_interface'],mac=n['wifi_mac']) for role,n in current.items()}
        add = dict(self.plan, extend_links=True, retained_wifi=bound)
        del add['wifi']
        for role in ('arm','cat'):
            net=devices.paired_network(role,add,current[role])
            self.assertEqual(net['paired_profiles'],['ethernet','usb_rndis','wifi'])
            self.assertEqual(net['wifi_mac'],bound[role]['mac'])
            with self.assertRaises(RuntimeError):
                devices.paired_network(role,add,dict(current[role],wifi_mac='changed'))

    def test_wireless_address_helper_uses_only_the_paired_interface(self):
        for role in ('arm','cat'):
            item = wifi_peer.identity(role,self.plan)
            script = wifi_peer.dispatcher(item)
            compile(script,'dispatcher','exec')
            self.assertNotIn(self.plan['wifi']['psk'],script)
            self.assertIn('CONNECTION_UUID',script)
            self.assertNotIn('default via',script)
            self.assertIn(item['remote'],script)
            with TemporaryDirectory() as d, patch.object(wifi_peer,'SCRIPT',str(Path(d)/'hook')):
                j=Mock(meta={})
                run=Mock(return_value='[]')
                wifi_peer.install(j,role,self.plan,run)
                self.assertEqual(run.call_args.args[-1],item['dev'])
                run.return_value=json.dumps([dict(lladdr='00:11:22:33:44:55')])
                with self.assertRaises(RuntimeError):
                    wifi_peer.install(j,role,self.plan,run)

    def test_additional_route_authenticated_before_commit(self):
        s=Mock(rebind=False,options={'wifi_mode':'lan','wifi_password':SECRET},results=[])
        s.step.return_value={'ports':[CAT],'adapter':False}
        with patch.object(wifi,'scan',return_value=[UPLINK]), \
                patch.object(extra_links.transport.Board,'read_key',return_value='unrelated'):
            with self.assertRaisesRegex(RuntimeError,'Cat'):
                extra_links.configure(s,lan_pair())
        self.assertNotIn('apply',[c.args[1] for c in s.step.call_args_list])
        self.assertNotIn(SECRET,str(s.log.mock_calls))
