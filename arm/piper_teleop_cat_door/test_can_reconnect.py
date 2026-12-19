"""Reader replacement without devices, firmware queries, or a network."""
import json
import threading
import unittest
from unittest.mock import Mock, patch

import hardware as hw
import wired_client


class ReaderRecovery(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(leader='can0', follower='netcan0', adapter_serials={'can0': 'leader'},
                        remote_adapter_serial='follower', gripper_effort=5000)
        self.index = self.patch(hw.socket, 'if_nametoindex', return_value=5)
        self.lookup = self.patch(hw.subprocess, 'check_output')
        self.local_info()
        self.buses = []
        self.patch(hw, 'open_bus', side_effect=self.open_bus)
        self.link = Mock(timing={'follower_feedback_stale': .30},
                         lock=threading.Lock(), receivers=set())
        self.meta = dict(serial='follower', bitrate=1000000, gripper_limit=5000)
        self.link.require_ready.return_value = self.meta
        self.patch(hw, 'get_link', return_value=self.link)
        self.patch(wired_client, 'get_link', return_value=self.link)

    def patch(self, obj, name, **kwargs):
        p = patch.object(obj, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def local_info(self, serial='leader', bitrate=1000000, up=True, state='ERROR-ACTIVE'):
        data = dict(bittiming=dict(bitrate=bitrate), state=state)
        info = dict(flags=['UP'] if up else [], linkinfo=dict(info_data=data))
        self.lookup.side_effect = ['ID_SERIAL=' + serial, json.dumps([info])]

    def open_bus(self, *, channel, interface):
        if channel == 'netcan0':
            return hw.RemoteBus()
        bus = Mock()
        bus.recv.side_effect = lambda timeout: threading.Event().wait(.005) or None
        self.buses.append(bus)
        return bus

    def reader(self, old=None, channel='can0'):
        reader = hw.CanReader(channel) if old is None else hw.reopen_reader(self.cfg, old)
        self.addCleanup(reader.close)
        return reader

    def tearDown(self):
        for bus in self.buses:
            bus.send.assert_not_called()
        self.link.rpc.assert_not_called()

    def test_clock_jump_rejects_stale_measurements_but_not_emergency_stop(self):
        with patch.object(threading.Thread, 'start'):
            reader = hw.CanReader('can0')
        def msg(cid):
            return Mock(is_error_frame=False, is_remote_frame=False, is_extended_id=False,
                        arbitration_id=cid, data=bytes([1])+bytes(7), timestamp=1.)
        def finish(_):
            reader.closed.set()
            return msg(0x150)
        with patch.object(hw.time, 'time', return_value=200.), patch.object(hw.time, 'monotonic', return_value=10.):
            messages = iter([msg(0x2a5)])
            reader.bus.recv.side_effect = lambda timeout: next(messages, None) or finish(timeout)
            reader.run()
        self.assertIsNone(reader.error)
        self.assertNotIn(0x2a5, reader.frames)
        self.assertTrue(reader.emergency_since(9.))

    def test_replug_same_name_replaces_reader_only_after_identity_check(self):
        old = self.reader()
        self.assertFalse(hw.reader_needs_reopen(old))
        old.frames[1] = (bytes(8), 0)
        self.index.side_effect = OSError('not found')
        self.assertTrue(hw.reader_needs_reopen(old))
        with self.assertRaises(OSError):
            self.reader(old)
        self.index.side_effect = None
        self.index.return_value = 8
        self.assertTrue(hw.reader_needs_reopen(old))
        for failure in [dict(serial='other'), dict(bitrate=500000), dict(up=False), dict(state='BUS-OFF')]:
            self.local_info(**failure)
            with self.subTest(failure=failure), self.assertRaises(RuntimeError):
                self.reader(old)
        self.assertEqual(len(self.buses), 1)
        self.local_info()
        new = self.reader(old)
        self.assertEqual(new.ifindex, 8)
        self.assertFalse(hw.reader_needs_reopen(new))
        self.assertEqual(new.frames, {})
        old.bus.shutdown.assert_not_called()
        self.link.require_ready.assert_not_called()

    def test_hotplug_during_bind_discards_candidate_only(self):
        old = self.reader()
        self.index.side_effect = [6, 6, 7]
        with self.assertRaisesRegex(RuntimeError, '重连时设备发生变化'):
            self.reader(old)
        self.buses[1].shutdown.assert_called_once()
        old.bus.shutdown.assert_not_called()

    def test_dead_local_reader_on_unchanged_interface(self):
        old = self.reader()
        old.bus.recv.side_effect = OSError()
        old.thread.join(1)
        self.assertTrue(hw.reader_needs_reopen(old))
        self.assertEqual(old.error, 'OSError')
        new = self.reader(old)
        self.assertEqual(new.ifindex, old.ifindex)
        self.assertIsNone(new.error)
        self.assertFalse(hw.reader_needs_reopen(new))

    def test_latched_error_on_same_interface_survives_receive_thread_exit(self):
        old = self.reader()
        with patch.object(hw, 'Path'):
            old.handle_error_frame(0x20, bytes(8))
        self.assertFalse(hw.reader_needs_reopen(old))
        with self.assertRaisesRegex(RuntimeError, '无需重开'):
            self.reader(old)
        old.bus.recv.side_effect = OSError('receive failed')
        old.thread.join(1)
        self.assertTrue(hw.reader_needs_reopen(old))
        new = self.reader(old)
        self.assertEqual(new.fault_sequence, 1)
        self.assertEqual(new.last_fault_at, old.last_fault_at)
        with self.assertRaisesRegex(RuntimeError, 'ACK'):
            new.status()

    def test_dead_remote_only_uses_paired_link_and_no_local_ifindex(self):
        with patch.object(hw.RemoteBus, 'recv', side_effect=OSError('receiver stopped')):
            old = self.reader(channel='netcan0')
            old.thread.join(1)
        self.assertTrue(hw.reader_needs_reopen(old))
        for failure in [dict(serial='other'), dict(bitrate=500000), dict(gripper_limit=500)]:
            self.link.require_ready.return_value = dict(self.meta, **failure)
            with self.subTest(failure=failure), self.assertRaises(RuntimeError):
                self.reader(old)
        self.link.require_ready.return_value = self.meta
        new = self.reader(old)
        self.assertIsInstance(new.bus, hw.RemoteBus)
        self.assertIsNone(new.error)
        self.assertEqual(new.max_age, .30)
        self.assertFalse(hw.reader_needs_reopen(new))
        self.index.assert_not_called()
        self.lookup.assert_not_called()

    def test_normal_shutdown_is_not_an_unexpected_exit(self):
        reader = hw.CanReader('can0')
        reader.close()
        self.assertFalse(hw.reader_needs_reopen(reader))
        with self.assertRaisesRegex(RuntimeError, '无需重开'):
            self.reader(reader)


if __name__ == '__main__':
    unittest.main()
