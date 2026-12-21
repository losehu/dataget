"""No real AP, mounts, robot or network access."""
import unittest
from contextlib import nullcontext
from unittest.mock import patch
import startup_connection as sc
import hardware


class Startup(unittest.TestCase):
    def check_order(self, saved, selected, fail=False):
        events=[]
        old={'connection_profile':saved}
        def scan():
            events.append('scan')
            if fail:
                raise RuntimeError('failed')
        with patch.object(sc,'config',return_value=old), \
             patch.object(sc,'arm_network',return_value={'connection_profile':selected, 'test':True}), \
             patch.object(hardware,'arm_locks',return_value=nullcontext()), \
             patch.object(sc,'select_wifi_channel',scan), \
             patch.object(sc,'assert_wired',lambda cfg:events.append('check')), \
             patch.object(sc,'atomic_network',lambda cfg:events.append(cfg['connection_profile'])), \
             patch.object(sc,'mount_profile',lambda name,cfg:events.append('mount')):
            if fail:
                with self.assertRaises(RuntimeError):
                    sc.prepare({},selected,lambda _:None)
                self.assertEqual(events,['scan'])
            else:
                sc.prepare({},selected,lambda _:None)
                expected=['scan'] if selected=='wifi' else []
                self.assertEqual(events,expected+['check',selected,'mount'])

    def test_wifi(self):
        self.check_order('ethernet','wifi')
        self.check_order('wifi','wifi')

    def test_cable(self):
        self.check_order('wifi','ethernet')
        self.check_order('ethernet','ethernet')

    def test_error(self):
        self.check_order('ethernet','wifi',True)
