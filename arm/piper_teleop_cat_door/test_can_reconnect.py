"""Reader replacement without devices, firmware queries, or a network."""
import json
import threading
import unittest
from types import SimpleNamespace as NS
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

    def local_info(self, serial='leader', bitrate=1000000, up=True, state='ERROR-ACTIVE', counters=None):
        data = dict(bittiming=dict(bitrate=bitrate), state=state)
        if counters is not None:
            data['berr_counter'] = dict(zip(('tx', 'rx'), counters))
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


class StickyStateTests(unittest.TestCase):
    """gs_usb keeps the state of the last error frame, although the bus works again."""
    CFG = dict(leader='can0', adapter_serials={'can0': 'leader'})

    def bus(self, state, tx=None, rx=0):
        info = dict(state=state, bittiming=dict(bitrate=1000000))
        if tx is not None:
            info['berr_counter'] = dict(tx=tx, rx=rx)
        return info

    def test_live_counters_decide_only_for_warning_and_passive(self):
        for bus, usable in ((self.bus('ERROR-ACTIVE'), True), (self.bus('ERROR-WARNING', 95), True),
                            (self.bus('ERROR-PASSIVE', 0), True), (self.bus('ERROR-WARNING', 96), False),
                            (self.bus('ERROR-WARNING', 0, 127), False), (self.bus('ERROR-WARNING'), False),
                            (self.bus('BUS-OFF', 0), False), (self.bus('STOPPED', 0), False)):
            with self.subTest(bus=bus), patch.object(hw, '_leader_bus', return_value=bus):
                if usable:
                    hw._check_leader(self.CFG)
                else:
                    with self.assertRaisesRegex(RuntimeError, '异常状态'):
                        hw._check_leader(self.CFG)

    def settle(self, bus, answered=True, firmware=None, cancelled=lambda: False):
        """A simulated adapter: each acknowledged frame lowers its counter by one."""
        sent, device, clock = [], Mock(), [0.]
        def send(_, cid, data):
            sent.append((cid, bytes(data)))
            if answered:
                bus['berr_counter']['tx'] = max(0, bus['berr_counter']['tx'] - 1)
        def sleep(seconds):
            clock[0] += seconds
        device.__enter__ = Mock(return_value=device)
        device.__exit__ = Mock(return_value=False)
        with patch.object(hw, '_leader_bus', side_effect=lambda cfg: bus), \
                patch.object(hw, 'open_bus', return_value=device), patch.object(hw, 'transmit', side_effect=send), \
                patch.object(hw, 'query_firmware', side_effect=firmware), \
                patch.object(hw.time, 'sleep', side_effect=sleep), \
                patch.object(hw.time, 'monotonic', side_effect=lambda: clock[0]):
            result = hw.settle_leader_bus(self.CFG, cancelled)
        self.assertLessEqual(set(sent), {(0x4AF, b'\x01' + bytes(7))})      # a query, never motion
        return result, sent

    def test_past_fault_is_worked_off_with_firmware_queries(self):
        for state, count in (('ERROR-WARNING', 127), ('ERROR-PASSIVE', 135)):
            bus = self.bus(state, count)
            self.assertTrue(self.settle(bus)[0])
            self.assertLess(bus['berr_counter']['tx'], 96)
            with patch.object(hw, '_leader_bus', return_value=bus):
                hw._check_leader(self.CFG)

    def test_nothing_is_sent_when_healthy_or_off(self):
        for bus in (self.bus('ERROR-ACTIVE', 0), self.bus('ERROR-WARNING', 3), self.bus('BUS-OFF', 255)):
            self.assertEqual(self.settle(bus), (False, []))

    def test_broken_bus_stays_refused(self):
        bus = self.bus('ERROR-WARNING', 127)
        result, sent = self.settle(bus, answered=False)
        self.assertFalse(result)
        self.assertLess(len(sent), 600)
        with patch.object(hw, '_leader_bus', return_value=bus), self.assertRaises(RuntimeError):
            hw._check_leader(self.CFG)
        with self.assertRaisesRegex(RuntimeError, '未回复'):
            self.settle(bus, firmware=RuntimeError('can0 本体未回复固件查询'))
        self.assertEqual(self.settle(bus, cancelled=lambda: True), (False, []))


class NoCounterTests(unittest.TestCase):
    """arm's adapter reports no error counters, so complete answers have to prove the bus."""
    CFG = StickyStateTests.CFG

    def setUp(self):
        self.info = dict(state='ERROR-WARNING', bittiming=dict(bitrate=1000000))
        self.faults = dict(error_warning=30, error_passive=1, bus_off=0)
        self.ifindex, self.tec, self.sent, self.clock, self.queue = 8, 127, [], 0., []
        self.answer = lambda n: 11              # frames answered to query n
        for patcher in (patch.object(hw, '_proven', None), patch.object(hw, 'open_bus', side_effect=self.open),
                        patch.object(hw, 'query_firmware'), patch.object(hw, 'transmit', side_effect=self.send),
                        patch.object(hw.time, 'monotonic', side_effect=lambda: self.clock),
                        patch.object(hw.subprocess, 'check_output', side_effect=self.lookup)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def lookup(self, command, text=None):
        if command[0] == 'udevadm':
            return 'ID_SERIAL=leader\n'
        self.assertIn('-s', command)
        return json.dumps([dict(ifindex=self.ifindex, flags=['UP'],
                                linkinfo=dict(info_data=self.info, info_xstats=self.faults))])

    def open(self, **kwargs):
        bus = Mock()
        bus.__enter__ = Mock(return_value=bus)
        bus.__exit__ = Mock(return_value=False)
        bus.recv.side_effect = self.recv
        return bus

    def send(self, bus, cid, data):
        self.sent.append((cid, bytes(data)))
        frames = self.answer(len(self.sent))
        self.tec -= bool(frames)
        self.queue += [NS(is_error_frame=False, is_rx=False, arbitration_id=0x4AF)]
        self.queue += [NS(is_error_frame=frames < 0, is_rx=True, arbitration_id=0x4AF)] * abs(frames)

    def recv(self, timeout):
        self.clock += .002 if self.queue else timeout
        return self.queue.pop(0) if self.queue else None

    def refused(self):
        with self.assertRaisesRegex(RuntimeError, '异常状态'):
            hw._check_leader(self.CFG)

    def test_enough_complete_answers_prove_the_bus(self):
        for state, tec in (('ERROR-WARNING', 127), ('ERROR-PASSIVE', 255)):
            with self.subTest(state=state):
                self.info['state'], self.tec, self.sent = state, tec, []
                hw._proven = None
                self.refused()
                self.assertTrue(hw.settle_leader_bus(self.CFG))
                self.assertLess(self.tec, 96)
                self.assertEqual(set(self.sent), {(0x4AF, b'\x01' + bytes(7))})
                hw._check_leader(self.CFG)
                self.assertLess(self.clock, 6)
                count = len(self.sent)
                self.assertFalse(hw.settle_leader_bus(self.CFG))        # proven: nothing more to send
                self.assertEqual(len(self.sent), count)

    def test_proof_ends_with_a_new_fault_or_a_replug(self):
        self.assertTrue(hw.settle_leader_bus(self.CFG))
        self.faults['error_warning'] += 1
        self.refused()
        self.assertTrue(hw.settle_leader_bus(self.CFG))
        self.ifindex += 1
        self.refused()
        self.info['state'] = 'BUS-OFF'
        self.assertFalse(hw.settle_leader_bus(self.CFG))
        self.refused()

    def test_missing_answers_faults_and_cancel_are_no_proof(self):
        def new_fault(n):
            self.faults['error_passive'] += n == 20
            return 11
        for name, answer in (('silent', lambda n: 0), ('stops', lambda n: 11 * (n < 20)), ('lossy', lambda n: 11 - (n == 30)),
                             ('short first answer', lambda n: 8 if n == 1 else 11), ('error frame', lambda n: -1 if n == 5 else 11),
                             ('counted fault', new_fault)):
            with self.subTest(name):
                self.answer, self.sent, self.queue = answer, [], []
                self.assertFalse(hw.settle_leader_bus(self.CFG))
                self.refused()
        self.answer, self.sent = (lambda n: 11), []
        self.assertFalse(hw.settle_leader_bus(self.CFG, lambda: len(self.sent) >= 3))
        self.assertEqual(len(self.sent), 3)
        self.refused()

    def test_kernel_without_fault_counts_is_refused(self):
        self.faults = None
        self.assertFalse(hw.settle_leader_bus(self.CFG))
        self.assertEqual(self.sent, [])
        self.refused()


if __name__ == '__main__':
    unittest.main()
