"""Robot dog battery: display, warning and recording gate. No devices."""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import action_state
import base_feed_ui as ui
from battery import Battery


class BatteryTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.
        self.battery = Battery(clock=lambda: self.now)

    def feed(self, percent, seconds=1., age=0.):
        """Ten readings a second would be the same: only time counts."""
        heard = 0
        for _ in range(int(seconds)):
            self.now += 1
            heard += self.battery.update(dict(battery_pct=percent, battery_age_s=age))
        return heard

    def test_low_warns_refuses_and_recovers_above_the_margin(self):
        self.assertEqual(self.feed(15., 30), 0)
        self.assertIsNone(self.battery.reason())
        self.assertEqual(self.feed(14.9, 9), 0)             # must last
        self.assertIsNone(self.battery.reason())
        self.assertEqual(self.feed(14.9, 5), 1)
        self.assertIn('电量 14%', self.battery.reason())
        self.assertIn('禁止', self.battery.reason())
        self.assertIn('请充电', self.battery.text()[0])
        self.assertEqual(self.feed(14., 120), 2)            # reminded once a minute
        self.feed(17.5, 20)
        self.assertIsNotNone(self.battery.reason())
        self.feed(18., 1)
        self.assertIsNone(self.battery.reason())

    def test_one_wrong_value_is_ignored(self):
        self.feed(60., 5)
        self.assertEqual(self.feed(0., 1), 0)
        self.feed(60., 1)
        self.assertEqual(self.feed(0., 8), 0)
        self.assertIsNone(self.battery.reason())

    def test_unknown_only_says_so(self):
        for report in (None, {}, dict(battery_pct=None, battery_age_s=None), dict(battery_pct=float('nan'), battery_age_s=1),
                       dict(battery_pct=5, battery_age_s=61), dict(battery_pct='5', battery_age_s=0), dict(battery_pct=500, battery_age_s=0)):
            for _ in range(20):
                self.now += 1
                self.assertFalse(self.battery.update(report))
            self.assertIsNone(self.battery.reason())
            self.assertEqual(self.battery.text()[0], '机器狗电量未知')
        self.feed(10., 20)
        self.assertIsNotNone(self.battery.reason())
        for _ in range(59):                                 # a short gap changes nothing
            self.now += 1
            self.battery.update({})
        self.assertIsNotNone(self.battery.reason())
        self.now += 5
        self.battery.update({})
        self.assertIsNone(self.battery.reason())

    def test_limit_from_the_settings(self):
        self.assertEqual(Battery(dict(battery_low_percent=20)).limit, 20)
        self.assertEqual(Battery(dict(battery_low_percent='x')).limit, 15)
        off = self.battery = Battery(dict(battery_low_percent=0), clock=lambda: self.now)
        self.assertEqual(self.feed(1., 60), 0)
        self.assertIsNone(off.reason())


class WindowTests(unittest.TestCase):
    def app(self, **report):
        label = {'text': ''}
        app = NS(battery=Battery(), sound=Mock(), base_feed=None,
                 battery_label=Mock(__getitem__=lambda s, k: label[k], configure=lambda **kw: label.update(kw)))
        app.label = label
        return app

    def test_shown_heard_and_refused(self):
        app = self.app()
        clock = [50.]
        app.battery.clock = lambda: clock[0]
        with patch.object(ui, 'status', return_value=dict(battery_pct=12.7, battery_age_s=0)):
            for _ in range(12):
                clock[0] += 1
                ui.tick(app)
        app.sound.assert_called_once_with('battery')
        self.assertIn('12%', app.label['text'])
        self.assertIn('机器狗电量 12%', ui.record_block_reason(app))
        app.battery = None
        self.assertIsNone(ui.record_block_reason(app))

    def test_a_stopped_host_feed_becomes_unknown(self):
        app = self.app()
        with patch.object(ui, 'status', return_value=dict(battery_pct=9, battery_age_s=1,
                                                          updated_monotonic=ui.time.monotonic()-90)):
            ui.tick(app)
        self.assertEqual(app.label['text'], '机器狗电量未知')

    def test_a_fault_here_never_reaches_the_window(self):
        app = self.app()
        with patch.object(ui, 'status', side_effect=RuntimeError('x')), patch('builtins.print'):
            ui.tick(app)
        self.assertIsNone(app.battery)

    def test_low_battery_disables_only_recording(self):
        from test_action_state import ActionTests
        case = ActionTests('test_before_following_only_setup_and_motion')
        case.setUp()
        case.follow()
        case.app.battery = NS(low=True)
        self.assertFalse(action_state.available(case.app)['start'])
        case.record()
        self.assertTrue(action_state.available(case.app)['save'])       # the running one is finished
        case.app.battery.low = False
        case.app.episode = None
        self.assertTrue(action_state.available(case.app)['start'])


if __name__ == '__main__':
    unittest.main()
