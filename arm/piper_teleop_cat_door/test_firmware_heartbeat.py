"""Exercise the dedicated leader probe with simulated SocketCAN queues."""
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import threading
import hardware


class HeartbeatTests(unittest.TestCase):
    def run_probe(self, age=None, **overrides):
        hb = object.__new__(hardware.FirmwareHeartbeat)
        hb.channel, hb.stop, hb.error, hb.last_response = 'can0', threading.Event(), None, 0.
        now = [10.]
        def read(timeout):
            now[0] += timeout
            hb.stop.set()
            if age is None:
                return None
            data = dict(is_rx=True, is_error_frame=False, is_extended_id=False,
                        is_remote_frame=False, arbitration_id=0x4AF, data=b'v', timestamp=100.-age)
            data.update(overrides)
            return SimpleNamespace(**data)
        with patch.object(hardware,'open_bus') as opened, patch.object(hardware,'time') as clock:
            clock.time.side_effect = lambda: now[0]+90.
            clock.monotonic.side_effect = lambda: now[0]
            bus = opened.return_value.__enter__.return_value
            bus.recv.side_effect = read
            hb.run()
            self.assertIsNone(hb.error)
            opened.assert_called_once_with(channel='can0', interface='socketcan',
                can_filters=[dict(can_id=0x4AF, can_mask=0x7FF, extended=False)])
            self.assertEqual(bus.send.call_count, 1)
            self.assertEqual(bus.send.call_args.args[0].arbitration_id, 0x4AF)
        return hb

    def test_fresh_reply_and_deadline(self):
        hb = self.run_probe(-.01)
        self.assertAlmostEqual(hb.last_response, 10.01)
        with patch.object(hardware, 'time') as clock:
            clock.monotonic.return_value = 10.50
            hb.check()
            clock.monotonic.return_value = 10.52
            with self.assertRaisesRegex(RuntimeError, '500 ms'):
                hb.check()

    def test_silence_and_old_or_unrelated_frames(self):
        for args in [dict(), dict(age=.001), dict(age=0, is_rx=False), dict(age=0, is_error_frame=True),
                     dict(age=0, is_extended_id=True), dict(age=0, is_remote_frame=True),
                     dict(age=0, arbitration_id=0x261), dict(age=0, data=b'')]:
            with self.subTest(args=args):
                self.assertEqual(self.run_probe(**args).last_response, 0.)
