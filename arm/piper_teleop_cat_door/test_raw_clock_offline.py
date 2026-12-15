"""Cross-check both ends with synthetic clocks and a mock transport. No devices."""
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import wired_client as client
import wired_common as common
from cat_side import wired_node as node
from remote_recorder import RemoteEpisode


class ControlClockTests(unittest.TestCase):
    def setUp(self):
        self.link = object.__new__(client.Link)
        self.link.clock = client.LinkClock()
        self.link.clock_recovery = None
        self.link.tx_lock = threading.Lock()
        self.link.sequence = 0
        self.link.client = self.link.operation = self.link.boot = 'test'
        self.link.key = b'offline'
        self.link.sock = self.link.peer = self.link.cfg = None
        self.link.actor = None
        self.sent = []
        def store(sock, packet, peer, cfg):
            self.sent.append(common.decode(packet, self.link.key))
        send = patch.object(client, 'udp_send', side_effect=store)
        send.start()
        self.addCleanup(send.stop)

    def ping(self, raw, mono):
        with patch.object(client, 'clock_pair', return_value=(mono, raw)):
            self.link.send('PING')
        request = self.sent.pop()
        # Both paths take 0.4 ms. The two machines have unrelated uptimes.
        remote = raw + 12.396 + .0004
        with (patch.object(node, 'raw_time', return_value=remote),
              patch.object(node, 'clock_pair', return_value=(remote + 7, remote)),
              patch.object(node, 'time', SimpleNamespace(monotonic=lambda: remote + 7))):
            pong = node.pong_fields(request)
        with patch.object(client, 'raw_time', return_value=raw+.0008):
            self.link.observe_clock_reply(pong, mono+.0008)

    def test_arm_slew_outlasts_sample_ttl_and_recording_stays_aligned(self):
        history = []
        for i in range(62):
            raw = 1415 + .05*i
            # About 3 ms over 108 ms, sustained for three TTL windows.
            mono = raw + 90 + .028*.05*i
            self.ping(raw, mono)
            if i < 2:
                continue
            with patch.object(client, 'clock_pair', return_value=(mono, raw)):
                history.append(dict(t=mono, _cat_mono_offset=self.link.clock.offset))
                self.assertAlmostEqual(self.link.clock.local(raw+12.396+7), mono, places=7)
            for kind in ('CLAIM', 'HB', 'CMD'):
                later = .045
                with patch.object(client, 'clock_pair', return_value=(mono+later*1.028, raw+later)):
                    self.link.send(kind)
                msg = self.sent.pop()
                self.assertEqual(msg['clock_domain'], common.RAW_CLOCK)
                self.assertAlmostEqual(msg['sent']+msg['offset'], raw+later+12.396+7)
                with patch.object(node, 'raw_time', return_value=raw+later+12.396+.001):
                    self.assertIsNone(common.age_rejection(*node.age_inputs(msg, 0)))
        # A new conversion after the slew would move the first pre-roll row.
        recorder = object.__new__(RemoteEpisode)
        for index, sample in enumerate(history, 2):
            row = recorder.mapped(sample, history[-1]['_cat_mono_offset'])
            self.assertAlmostEqual(row['t'], 1415+.05*index+12.396+7)
            self.assertNotIn('_cat_mono_offset', row)
        with patch.object(client, 'raw_time', return_value=raw+1.01):
            self.assertEqual(self.link.clock.uncertainty, float('inf'))

    def test_actual_delay_and_future_still_rejected_even_if_mono_looks_fresh(self):
        msg = dict(clock_domain=common.RAW_CLOCK, sent=1., offset=0., raw_sent=100.,
                   raw_offset=12., uncertainty=.0007)
        for age in (.030, -.00202):
            with patch.object(node, 'raw_time', return_value=112+age):
                self.assertIsNotNone(common.age_rejection(*node.age_inputs(msg, 1.)))
        del msg['raw_offset']
        with patch.object(node, 'raw_time', return_value=112):
            self.assertIsNotNone(common.age_rejection(*node.age_inputs(msg, 1.)))
        legacy = dict(sent=1., offset=0., uncertainty=.0007)
        self.assertIsNone(common.age_rejection(*node.age_inputs(legacy, 1.001)))
        self.assertNotIn('raw_t0', node.pong_fields(legacy))

    def test_raw_age_includes_lock_wait_and_logged_wait_is_monotonic(self):
        lock = threading.RLock()
        state = SimpleNamespace(lock=lock, armed=SimpleNamespace(value=True),
                                latched=SimpleNamespace(value=False))
        state.peer_until = state.control_until = state.ui_until = SimpleNamespace(value=5.1)
        cid, data = node.FOLLOW_MODE_FRAME
        msg = dict(clock_domain=common.RAW_CLOCK, operation='test', raw_sent=110., raw_offset=2.,
                   uncertainty=.0005, frames=[[cid, data.hex()]], follow=True)
        def delayed():
            self.assertTrue(lock._is_owned())
            return 112.03
        with (patch.object(node, 'time', SimpleNamespace(monotonic=Mock(side_effect=[5.,5.03]))),
              patch.object(node, 'raw_time', side_effect=delayed),
              patch.object(node, 'send_can') as send, self.assertRaises(node.RejectedCommandTime) as err):
            node.apply_command(None, state, node.FollowClockRecovery(), 'test', msg)
        send.assert_not_called()
        error = err.exception
        detail = node.timing_log_fields(msg, error.checked_at, 4.999, error.lock_started, error.age_at)
        self.assertEqual(detail['age_ms'], 30.)
        self.assertEqual(detail['lock_wait_ms'], 30.)

    def test_recovery_and_lease_use_separate_domains(self):
        with (patch.object(client, 'raw_time', return_value=1415.5),
              patch.object(client, 'time', SimpleNamespace(monotonic=lambda: 20.))):
            recovery = client.FollowClockRecovery('offline', 20.)
        self.assertAlmostEqual(recovery.deadline, 20.070)
        self.link.clock_recovery = recovery
        self.ping(1415.49, 19.99)
        self.assertFalse(recovery.clock.samples)
        for i in range(3):
            self.ping(1415.501+i*.008, 20.001+i*.008)
        with patch.object(client, 'raw_time', return_value=1415.525):
            self.assertLess(recovery.clock.uncertainty, common.MAX_CLOCK_UNCERTAINTY)
            self.assertEqual(self.link.clock.uncertainty, float('inf'))
        gate = node.FollowClockRecovery()
        self.assertTrue(gate.begin(5., 5.12))
        gate.finish()
        self.assertIsNone(gate.begin(5.108, 5.22))


if __name__ == '__main__':
    unittest.main()
