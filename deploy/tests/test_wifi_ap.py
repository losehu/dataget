"""A fake NetworkManager, iw PHY and sysfs. No live radios or elevated operations."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deploy import devices, transaction, wifi, wifi_ap


STA = dict(name='wlan0', mac='00:11:22:33:44:88', managed=True, connected=True, ap=True, phy='phy0',
           uuid='12345678-aaaa-4abc-8460-0123456789ab', ssid='example', bssid='02:11:22:33:44:55')
CAT = dict(name='wlan1', mac='02:11:22:33:44:66', managed=True, connected=False, ap=False, uuid='')
INFO = """Wiphy phy0
 Frequencies:
   * 2437 MHz [6] (20.0 dBm)
   * 5220 MHz [44] (23.0 dBm)
   * 5260 MHz [52] (23.0 dBm) (radar detection)
   * 5300 MHz [60] (23.0 dBm) (no IR)
 valid interface combinations:
    * #{ managed } <= 1, #{ AP } <= 1,
      total <= 2, #channels <= 3
"""
LINK = 'Connected\n\tfreq: 5220\n'
DEV = 'phy#0\n\tInterface wlan0\n\t\ttype managed\n'


class Concurrent(unittest.TestCase):
    def test_iw_6_7_decimal_frequency(self):
        self.assertEqual(wifi_ap.channel(INFO.replace('5220 MHz','5220.0 MHz'),
                                         LINK.replace('5220','5220.0'),['managed']),44)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.net = self.root/'net'
        for obj,name,val in ((devices,'NET',self.net), (devices,'NM',str(self.root/'nm')),
                             (wifi,'DISPATCHER',str(self.root/'dispatcher')),
                             (wifi,'scan',lambda role:[STA]),(wifi_ap,'NET',self.net),
                             (wifi_ap,'MARKER',self.root/'marker'),
                             (wifi_ap,'DISPATCHER',str(self.root/'ap-dispatcher')),
                             (wifi_ap,'PROGRAM',str(self.root/'start-ap.py'))):
            p=patch.object(obj,name,val)
            p.start()
            self.addCleanup(p.stop)
        self.plan = dict(wifi=wifi.build(STA,CAT,mode='concurrent'))
        self.vif = wifi.binding(self.plan,'arm')
        self.uid = wifi._uid('arm',self.vif['mac'])
        self.parent = self.net/STA['name']
        self.parent.mkdir(parents=True)
        (self.parent/'address').write_text(STA['mac'])
        (self.parent/'phy80211').symlink_to(self.net/'phy0')
        self.new = self.net/wifi_ap.AP
        self.current = ''
        self.calls = []
        self.fail = False
        self.changed = False
        self.info = INFO
        self.channel = '44'
        self.alias = False

    def run_fake(self,*args,**kw):
        self.calls.append(args)
        if args[:3] == ('nmcli','-g','GENERAL.CON-UUID'):
            return STA['uuid'] if args[-1]==STA['name'] else self.current
        if args[:3] == ('nmcli','-g','GENERAL.STATE'):
            return '30 (disconnected)'
        if args[:2] == ('nmcli','connection'):
            return ''
        if args[:2] == ('nmcli','-w'):
            if args[4]=='up':
                if self.fail:
                    raise RuntimeError(self.plan['wifi']['psk'])
                self.current=args[6]
            else:
                self.current=''
            return ''
        if args[:3] == ('ip','-4','address'):
            self.assertEqual(args[4:],('192.168.57.1/24','dev',STA['name']))
            self.alias = args[3]=='add'
            return ''
        if args[:3] == ('ip','-j','addr') or args[:4] == ('ip','-j','-4','address'):
            addresses=[dict(family='inet',local='192.0.2.35',prefixlen=24)]
            if self.alias:
                addresses.append(dict(family='inet',local='192.168.57.1',prefixlen=24))
            return json.dumps([dict(addr_info=addresses)])
        if args[:2] == ('ip','-j'):
            if 'get' in args:
                return json.dumps([dict(dev=wifi_ap.AP,prefsrc=wifi.IP['arm'])])
            dev = 'other' if self.current and self.changed else STA['name']
            routes = [dict(dst='default',dev=dev)]
            if self.alias and 'table' in args and '-4' in args:
                routes.append(dict(dst='192.168.57.0/24',dev=STA['name']))
            return json.dumps(routes)
        if args == ('iw','dev'):
            return DEV
        if args == ('iw','phy','phy0','info'):
            return self.info
        if args == ('iw','dev',STA['name'],'link'):
            return LINK
        if args[:5] == ('iw','dev',STA['name'],'interface','add'):
            self.new.mkdir()
            (self.new/'phy80211').symlink_to(self.net/'phy0')
            (self.new/'address').write_text(args[-1])
            (self.new/'ifindex').write_text('44')
            return ''
        if args == ('iw','dev',wifi_ap.AP,'info'):
            return 'type AP\nchannel '+self.channel+' (5220 MHz)'
        if args == ('iw','dev',wifi_ap.AP,'del'):
            self.new.rename(self.root/'removed')
            return ''
        raise AssertionError(args)

    def test_explicit_only_virtual_not_original_radio(self):
        self.assertFalse(wifi.usable('arm',STA,'ap'))
        self.assertTrue(wifi.usable('arm',STA,'concurrent'))
        self.assertFalse(wifi.usable('arm',dict(STA,ap=False),'concurrent'))
        self.assertFalse(wifi.usable('arm',dict(STA,connected=False),'concurrent'))
        self.assertEqual(self.vif['name'],'piperap0')
        self.assertNotEqual(self.vif['mac'],STA['mac'])
        self.assertEqual(self.plan['wifi']['bssid'],self.vif['mac'])
        self.assertIn('bssid='+self.vif['mac'],next(wifi.files('cat',self.plan))[1])

    def test_strict_combinations_and_legal_channel(self):
        self.assertEqual(wifi_ap.channel(INFO,LINK,['managed']),44)
        self.assertEqual(wifi_ap.channel(INFO,'freq: 2437',['managed']),6)
        for test in ('freq: 5300','freq: 5260','freq: 2000',''):
            with self.subTest(test=test),self.assertRaises(RuntimeError):
                wifi_ap.channel(INFO,test,['managed'])
        for info in (INFO.replace('total <= 2','total <= 1'),
                     INFO.replace('#{ managed } <= 1, #{ AP }','#{ managed, AP }'),
                     INFO.replace('AP','AP/VLAN'),INFO.replace('5220 MHz','5180 MHz'),
                     INFO.replace('#channels <= 3','#channels <= 0')):
            with self.assertRaises(RuntimeError):
                wifi_ap.channel(info,LINK,['managed'])
        with self.assertRaises(RuntimeError):
            wifi_ap.channel(INFO,LINK,['managed','P2P-device'])

    def test_missing_iw_or_occupied_name_stops_before_creation(self):
        def missing(*args,**kw):
            if args[0]=='iw':
                raise FileNotFoundError
            return self.run_fake(*args,**kw)
        with self.assertRaisesRegex(RuntimeError,'iw'):
            wifi.preflight('arm',self.plan,missing)
        self.new.mkdir()
        with self.assertRaisesRegex(RuntimeError,'占用'):
            wifi.preflight('arm',self.plan,self.run_fake)
        self.assertFalse(any('add' in args for args in self.calls))

    def prepare(self):
        j=transaction.Journal('20261216-120000-abcdef12',self.root/'journal',create=True)
        j.meta['wifi'] = wifi.preflight('arm',self.plan,self.run_fake)
        j.save()
        for path,text,mode in wifi.files('arm',self.plan):
            j.write(path,text,mode)
        return j

    def test_activation_boot_files_route_and_verify_after_secret_removal(self):
        j=self.prepare()
        script=Path(wifi_ap.DISPATCHER).read_text()
        self.assertIn(STA['uuid'],script)
        self.assertIn(wifi_ap.PROGRAM,script)
        compile(Path(wifi_ap.PROGRAM).read_text(),'boot-helper','exec')
        ap=wifi._path('arm').read_text()
        self.assertIn('autoconnect=false',ap)
        self.assertIn('band=a\nchannel=44',ap)
        self.assertIn('interface-name=piperap0',ap)
        wifi.activate('arm',self.plan,self.run_fake,journal=j)
        key=self.plan['wifi'].pop('psk')
        self.plan['wifi'].pop('_channel')
        self.assertNotIn(key,str(j.meta)+str(self.calls)+script)
        self.assertEqual(wifi.verify('arm',self.plan,self.run_fake),self.vif)
        wifi.deactivate('arm',j.meta,self.run_fake)
        self.assertFalse(self.new.exists())
        self.assertFalse(any(c[0]=='ip' and 'address' in c and '-j' not in c for c in self.calls))
        self.assertFalse(any(c[0]=='nmcli' and c[1]=='-w' and STA['name'] in c for c in self.calls))

    def test_failure_retires_only_the_created_virtual_device(self):
        for reason in ('changed','fail','channel'):
            self.changed = reason == 'changed'
            self.fail = reason == 'fail'
            self.channel = '36' if reason=='channel' else '44'
            with self.subTest(reason=reason),self.assertRaises(RuntimeError) as failure:
                wifi_ap.start(STA,self.uid,44,self.run_fake)
            self.assertNotIn(self.plan['wifi']['psk'], str(failure.exception))
            self.assertFalse(self.new.exists())
            self.assertTrue(self.parent.exists())
            (self.root/'removed').rename(self.root/reason)

    def test_replaced_virtual_device_is_never_deleted(self):
        wifi_ap.start(STA,self.uid,44,self.run_fake)
        (self.new/'ifindex').write_text('56')
        with self.assertRaisesRegex(RuntimeError,'身份'):
            wifi_ap.stop(STA,self.uid,self.run_fake)
        self.assertTrue(self.new.exists())

    def test_old_managed_lan_migration_rollback(self):
        Path(wifi.DISPATCHER).write_text(wifi._dispatcher(STA))
        self.alias = True
        j=self.prepare()
        wifi.activate('arm',self.plan,self.run_fake,journal=j)
        self.assertFalse(self.alias)
        wifi.deactivate('arm',j.meta,self.run_fake)
        with patch.object(transaction.os,'fchown'):
            j.restore()
        wifi.restore('arm',j.meta['wifi'],self.run_fake)
        self.assertTrue(self.alias)
        self.assertTrue(self.parent.exists())


if __name__=='__main__':
    unittest.main()
