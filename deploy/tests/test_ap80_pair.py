"""Exercise the wizard through the pairing boundary without modifying system radios."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from deploy import ap80, devices, extra_links, host_ap80, layout, node, transaction, wifi
from deploy.tests.test_layout import lan_pair
from deploy.tests.test_wifi import ARM, CAT, SECRET, UPLINK

CAPS = ('Supported interface modes:\n * AP\n VHT Capabilities (x):\n' +
        ''.join(f' * {5000+ch*5}.0 MHz [{ch}] (20.0 dBm)\n' for ch in (149,153,157,161)))
WIDTH = 'channel 149 (5745 MHz), width: 80 MHz, center1: 5775 MHz'


class Pair80(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = self.root = Path(temp.name).resolve()
        for mod, key, value in [(devices,'NET',root/'net'), (devices,'NM',str(root/'nm')),
                                (wifi,'DISPATCHER',str(root/'dispatcher')),
                                (ap80,'UNIT',root/ap80.SERVICE), (ap80,'PROGRAM',root/'helper'),
                                (ap80,'NM_CONF',root/'conf'), (ap80,'OVERRIDE',root/'override'),
                                (host_ap80,'ROOT_UID',os.getuid()),
                                (host_ap80,'PROFILE',root/'nm/piper-wifi-arm.nmconnection')]:
            p = patch.object(mod,key,value)
            p.start()
            self.addCleanup(p.stop)
        (devices.NET/ARM['name']/'phy80211').mkdir(parents=True)
        (devices.NET/ARM['name']/'address').write_text(ARM['mac'])
        self.uid = wifi._uid('arm', ARM['mac'])
        self.options = dict(wifi.build(ARM,CAT,psk=SECRET), ap80=True)
        self.calls = []

    def command(self,*args,**kwargs):
        self.calls.append(args)
        if args[:2] == ('iw','phy'):
            return CAPS
        if args[:2] == ('iw','dev'):
            return 'type AP\n'+WIDTH
        if args[:3] == ('ip','-j','addr'):
            return '[{"addr_info":[]}]'
        if args[:4] == ('ip','-j','-4','route') and args[4]=='get':
            return '[{"dev":"wlxabcdef","prefsrc":"192.168.57.1"}]'
        if args[:2] == ('ip','-j'):
            return '[]'
        if args[0]=='systemctl':
            return 'active' if args[1]=='is-active' else ''
        if args[:2] in (('nmcli','connection'), ('nmcli','device'), ('ip','-4')):
            return ''
        raise AssertionError(args)

    def test_setup_runtime_files_rollback_and_repeated_deploy(self):
        journal = transaction.Journal('20260102-010203-1234abcd',self.root/'log',create=True)
        journal.meta['role']='arm'
        write=journal.write
        with patch.object(wifi,'scan',return_value=[ARM]), patch.object(node,'run',self.command), \
                patch.object(journal,'write',side_effect=lambda path,data,mode,owner:write(path,data,mode)):
            extra_links.setup(journal,'arm',dict(wifi=self.options), self.command)
        self.assertIn(('systemctl','enable',ap80.SERVICE),self.calls)
        self.assertIn(('systemctl','restart',ap80.SERVICE),self.calls)
        self.assertIn(ap80.SERVICE,journal.meta['services'])
        self.assertTrue(ap80.owned(ARM['name'],ARM['mac'],self.uid))
        self.assertIn('managed=0',ap80.NM_CONF.read_text())
        self.assertIn('autoconnect=false',host_ap80.PROFILE.read_text())
        self.assertEqual(host_ap80.profile(ARM['name'],ARM['mac'],self.uid)[1],self.options['psk'])
        self.assertIn(' prepare '+ARM['name']+' '+ARM['mac']+' '+self.uid, ap80.UNIT.read_text())
        self.assertIn('WantedBy=sys-subsystem-net-devices-',ap80.UNIT.read_text())
        self.assertEqual(ap80.PROGRAM.read_bytes(),Path(host_ap80.__file__).read_bytes())
        self.assertNotIn(self.options['psk'],str(self.calls)+str(journal.meta)+ap80.UNIT.read_text())
        ap80.preflight(ARM,self.uid,self.command)
        with patch.object(wifi,'_read',side_effect=lambda *args:
                'GENERAL.STATE:10 (unmanaged)' if args[0]=='nmcli' else ARM['mac']):
            (devices.NET/ARM['name']/'device').mkdir()
            (devices.NET/ARM['name']/'type').write_text('1')
            port,=wifi.scan('arm')
            self.assertTrue(port['host_ap80'])
            self.assertTrue(wifi.usable('arm',port,'ap'))
            self.assertFalse(wifi.usable('arm',port,'lan'))
        state=journal.meta['wifi']
        journal.restore()
        wifi.restore('arm',state,self.command)
        self.assertFalse(ap80.UNIT.exists() or host_ap80.PROFILE.exists() or ap80.NM_CONF.exists())
        self.assertIn(('nmcli','device','set',ARM['name'],'managed','yes'), self.calls)

    def test_reject_unavailable_channel_or_foreign_unit(self):
        for raw in (CAPS.replace('157]', '157] (no IR)'), CAPS.replace('161]', '161] (disabled)'),
                    CAPS.replace('VHT Capabilities',''), CAPS.replace('* AP','')):
            with self.assertRaises(RuntimeError):
                ap80.preflight(ARM,self.uid,lambda *args:raw)
        # Units written by the previous release are still ours and get upgraded in place.
        legacy = ap80._legacy_unit(ARM['name'],ARM['mac'],self.uid)
        self.assertIn('StartLimitBurst=4', legacy)
        ap80.UNIT.write_text(legacy)
        self.assertTrue(ap80.owned(ARM['name'],ARM['mac'],self.uid))
        current = ap80.unit(ARM['name'],ARM['mac'],self.uid)
        self.assertIn('StartLimitIntervalSec=0', current)
        self.assertIn('Restart=always', current)
        self.assertNotIn('StartLimitBurst', current)
        ap80.UNIT.write_text('unrelated')
        with self.assertRaises(RuntimeError):
            ap80.preflight(ARM,self.uid,self.command)
        self.assertEqual(ap80.UNIT.read_text(),'unrelated')

    def test_width_check_rejects_20_mhz_and_checks_cat(self):
        for kind,role,port in [('AP','arm',ARM),('managed','cat',CAT)]:
            read=lambda *args,**kwargs: 'active' if args[0]=='systemctl' else 'type '+kind+'\n'+width
            width=WIDTH
            self.assertTrue(ap80.verify(role,port,read))
            width=WIDTH.replace('149 (5745', '157 (5785')
            self.assertTrue(ap80.verify(role,port,read))
            width='channel 165 (5825 MHz), width: 20 MHz, center1: 5825 MHz'
            self.assertFalse(ap80.verify(role,port,read))
            width=WIDTH.replace('80 MHz','20 MHz')
            if role=='cat':
                self.assertFalse(ap80.verify(role,port,read))
            else:
                with self.assertRaises(RuntimeError):
                    ap80.verify(role,port,read)

    def test_only_verified_pair_is_eligible_for_5_mb_s(self):
        for wide,cat_ok in [(True,True),(False,True),(True,False)]:
            def step(role,action,**kw):
                if action=='wifi-scan':
                    return dict(ports=[CAT],adapter=False)
                if action=='wifi-check':
                    self.assertNotIn('psk',kw['plan']['wifi'])
                    return dict(verified_ap80=role=='arm' or cat_ok)
                self.assertEqual(action,'wifi-up')
            session=Mock(options=dict(wifi_mode='ap',wifi_password=SECRET,wifi_ap80=wide),
                         results=[],rebind=False,step=step)
            plan=lan_pair()
            with patch.object(wifi,'scan',return_value=[ARM]), \
                    patch.object(extra_links.transport.Board,'read_key',return_value=session.board.host_key):
                extra_links.configure(session,plan)
            self.assertNotIn('psk',plan['wifi'])
            result = ' '.join(session.results)
            self.assertEqual('5 MB/s' in result, wide and cat_ok)
            self.assertEqual('3 MB/s' in result, wide and not cat_ok)
            for role in ('arm','cat'):
                net=layout.configs(role,plan,{})[1]
                self.assertEqual(net.get('wifi_ap80',False),wide and cat_ok)
                self.assertNotIn(SECRET,str(net))
                old=dict(net,wifi_ap80=True)
                stale=dict(plan,wifi=dict(plan['wifi'],mode='lan',arm=UPLINK,verified_ap80=True))
                self.assertNotIn('wifi_ap80', devices.paired_network(role,stale,old))
        self.assertNotIn('wifi_ap80',devices.paired_network('arm',lan_pair(),dict(wifi_ap80=True)))

    def test_legacy_mode_leaves_hostapd_alone(self):
        for mode in (False,None):
            o=dict(self.options,ap80=mode)
            config,=wifi.files('arm',dict(wifi=o))
            self.assertIn('band=bg',config[1])
            self.assertNotIn('channel=149',config[1])
