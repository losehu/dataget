"""Asynchronous WiFi targets, tested with fake clocks, CAN and transport."""
from contextlib import ExitStack
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import can_record_feed
import wired_node as node
from link_timing import WIFI_TIMING


GRIP = (0x159, struct.pack('>iHBB', 1000, 500, 1, 0).hex())
MODE = [(0x151, node.FOLLOW_MODE_FRAME[1].hex())]
JOINT = [(i, bytes(8).hex()) for i in (0x155, 0x156, 0x157)] + [GRIP]
MIT = [(i, '8000000000800800') for i in node.MIT_IDS] + [GRIP]
READ = [(0x4AF, '0100000000000000')]


def target(n, **fields):
    return dict(dict(type='TARGET', target_seq=n, request=f'{n:032x}', follow=True,
                     frames=JOINT), **fields)


class Endpoint:
    """Each batch ends with EAGAIN, even if it spans many fairness turns."""
    def __init__(self, batches, *, profile='wifi', raw=True, prime=True,
                 fail_can=False, lost_ack=None):
        self.state = node.GuardState(node.mp.get_context('spawn'))
        self.writes, self.messages, self.deadlines = [], [], []
        self.rows = []
        self.now = 100.
        self.number = 0
        self.queued = []
        key = b'test'
        route = dict(connection_profile=profile, interface='test', local_ip='local')
        peer = ('peer', 9999)
        ctx, net = Mock(), Mock()
        ctx.Process.return_value.is_alive.return_value = False
        init = [dict(type='HELLO'), dict(type='CLAIM')]
        if prime:
            init.append(dict(type='CMD', frames=MODE))
        batches = iter([(0., init)] + batches)

        def ready(*_):
            # This is the turn after exactly 64 packets with no datagrams left.
            if self.queued == [None]:
                return [], [], []
            if not self.queued:
                self.deadlines.append(self.state.target_until.value)
                item = next(batches, None)
                if item is None:
                    self.reason = self.state.stop_reason.value.decode()
                    self.done()
                    return [], [], []
                dt, batch = item
                self.now = 100. + dt
                self.queued.extend(batch)
                self.queued.append(None)
            return [net], [], []

        def recv(*_):
            fields = self.queued.pop(0)
            if fields is None:
                raise BlockingIOError
            self.number += 1
            msg = dict(client='c', boot='b'*32, seq=self.number, request='sync',
                       operation='op', sent=self.now, offset=0., uncertainty=.001,
                       control_age=0., ui_age=0.)
            if raw:
                msg.update(clock_domain=node.RAW_CLOCK, raw_sent=self.now, raw_offset=0.)
            msg.update(fields)
            return node.encode(msg, key), peer, route

        def write(bus, frames):
            if fail_can and len(frames) > 1:
                raise OSError('synthetic CAN error')
            self.writes.append([cid for cid, _ in frames])

        def emit(sock, packet, address, cfg):
            message = node.decode(packet, key)
            if lost_ack and message.get('target_seq') == lost_ack:
                raise OSError('synthetic ACK loss')
            self.messages.append(message)

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            def stub(name, **kw):
                return stack.enter_context(patch.object(node, name, **kw))
            stub('config', return_value=dict(can_channel='fake', lock_file=tmp+'/lock',
                                            local_events_socket=tmp+'/sock', control_port=123))
            stub('endpoint_profiles', return_value=[route])
            stub('configured_gripper_limit', return_value=500)
            stub('assert_wired')
            stub('interface_metadata', return_value={})
            stub('key_bytes', return_value=key)
            stub('GuardState', return_value=self.state)
            stub('mp').get_context.return_value = ctx
            stub('signal').signal.side_effect = lambda _, cb: setattr(self, 'done', cb)
            stub('socket')
            stub('os')
            stub('can_socket')
            stub('send_can', side_effect=write)
            self.stop = stub('damping_stop')
            stub('endpoint_socket', return_value=net)
            stub('select').select.side_effect = ready
            stub('receive_endpoint', side_effect=recv)
            stub('udp_send', side_effect=emit)
            stub('print')
            stub('uuid').uuid4.return_value.hex = 'b'*32
            stub('time', new=SimpleNamespace(monotonic=lambda: self.now))
            stub('raw_time', side_effect=lambda: self.now)
            tap = stack.enter_context(patch.object(can_record_feed, 'RecorderFeed')).return_value
            tap.batch, tap.next_accept = self.rows, float('inf')
            node.main()
        self.metadata = next(m['metadata'] for m in self.messages if m['type'] == 'HELLO')
        self.acks = [m for m in self.messages if m['type'] == 'ACK' and 'target_seq' in m]
        self.applied = [m['target_seq'] for m in self.acks if m['ok']]


class LatestTests(unittest.TestCase):
    def test_only_wifi_with_raw_clock_and_active_lease(self):
        for kwargs in (dict(profile='usb_rndis'), dict(profile='ethernet'), dict(raw=False)):
            e = Endpoint([(.01, [target(1)])], **kwargs)
            self.assertFalse(e.metadata.get('async_follow_v1'))
            self.assertEqual(e.writes, [[0x151]])
            self.assertEqual(e.acks, [])
        e = Endpoint([(.01, [target(1)])], prime=False)
        self.assertTrue(e.metadata['async_follow_v1'])
        self.assertFalse(e.acks[0]['ok'])
        self.assertEqual(e.writes, [])

    def test_burst_over_multiple_drain_limits_applies_once(self):
        for size in (1, 64, 127, 128, 201):
            with self.subTest(size=size):
                batch = [target(i) for i in range(1, size+1)]
                e = Endpoint([(.01, batch), (.02, [target(size), target(size+1, operation='old'),
                                                 target(size+2, boot='previous')])])
                self.assertEqual(e.writes, [[0x151], [0x155, 0x156, 0x157, 0x159]])
                self.assertEqual(e.applied, [size])
                self.assertEqual(e.acks[0]['operation'], 'op')
                self.assertEqual(e.acks[0]['request'], target(size)['request'])
                self.assertEqual(e.acks[0]['applied'], [[size, e.acks[0]['sent']]])
                self.assertEqual(e.rows, [(e.acks[0]['sent'], None, [list(p) for p in JOINT])])

    def test_stop_outranks_pending_even_in_later_chunk(self):
        for stop in (dict(type='STOP'), dict(type='HB', stop=True)):
            e = Endpoint([(.01, [target(i) for i in range(1, 65)] + [stop])])
            self.assertEqual(e.writes, [[0x151]])
            self.assertEqual(e.acks, [])
            self.assertTrue(e.stop.called)
            self.assertEqual(e.reason, 'ARM 请求停止')

    def test_new_claim_has_no_old_slot_or_receipts(self):
        e = Endpoint([(.01, [target(1)]),
                      (.02, [target(2), dict(type='STOP'),
                             dict(type='CLAIM', operation='new'),
                             dict(type='CMD', operation='new', frames=MODE),
                             target(3), target(1, operation='new')])])
        self.assertEqual(e.applied, [1, 1])
        self.assertEqual(e.acks[-1]['applied'], [[1, 100.02]])
        self.assertEqual(e.acks[-1]['operation'], 'new')

    def test_previous_ack_loss_does_not_duplicate_can_or_recorder(self):
        e = Endpoint([(i/120, [target(i), target(i-1)]) if i > 1 else (i/120, [target(i)])
                      for i in range(1, 36)], lost_ack=32)
        self.assertEqual(len(e.rows), 35)
        self.assertEqual(len(e.applied), 34)
        self.assertNotIn(32, e.applied)
        self.assertEqual(e.acks[-1]['applied'], [[i, 100.+i/120] for i in range(4, 36)])
        worst = dict(e.acks[-1], operation='0'*32, seq=2**40,
                     target_seq=2**31-1, sent=1234567.8901234567,
                     applied=[[2**31-1, 1234567.8901234567]] * node.TARGET_HISTORY)
        self.assertLessEqual(len(node.encode(worst, b'test'))+28, 1500)

    def test_ack_through_only_accepts_real_monotone_receipts_for_this_claim(self):
        batches = [(.01, [target(1)]),
                   (.02, [target(2), target(3, ack_through=1)]),
                   (.03, [target(4, ack_through=2)]),
                   (.04, [target(5, ack_through=3)])]
        # #2 was coalesced away. A stale, malformed or impossible hint may
        # not conceal past writes, clear history or affect motion itself.
        for n, hint in enumerate((1, True, 4., '4', -1, 11, 9999), 6):
            batches.append((n/100, [target(n, ack_through=hint)]))
        batches.append((.13, [target(13, ack_through=12)]))
        e = Endpoint(batches)
        self.assertEqual(e.applied, [1, *range(3, 14)])
        self.assertEqual([r[0] for r in e.acks[1]['applied']], [3])
        self.assertEqual([r[0] for r in e.acks[2]['applied']], [1, 3, 4])
        self.assertEqual([r[0] for r in e.acks[3]['applied']], [4, 5])
        for ack in e.acks[4:-1]:
            self.assertEqual([r[0] for r in ack['applied']], [1, *range(3, ack['target_seq']+1)])
        self.assertEqual(e.acks[-1]['applied'], [[13, e.acks[-1]['sent']]])
        self.assertEqual(len(e.rows), 12)
        self.assertFalse(e.reason)

    def test_stale_latest_never_replays_predecessor_or_extends_deadline(self):
        e = Endpoint([(.01, [target(1)]),
                      (.12, [target(2), target(3, raw_sent=100.)]),
                      (.24, [dict(type='HB')]), (.261, [target(4)])])
        self.assertEqual(e.applied, [1])
        self.assertEqual(e.acks[1]['retry'], 'stale_skip')
        self.assertEqual(len(e.rows), 1)
        self.assertEqual(e.deadlines[-3:], [100.26]*3)
        self.assertIn('跟随目标', e.reason)
        self.assertFalse(e.acks[-1]['ok'])

    def test_guard_deadline_independent_of_heartbeats(self):
        st = node.GuardState(node.mp.get_context('spawn'))
        st.armed.value = True
        st.progress.value = 100.24
        st.target_until.value = 100.25
        node.renew_lease(st, node.FollowClockRecovery(WIFI_TIMING), 100.24,
                         dict(control_age=0, ui_age=0), WIFI_TIMING)
        self.assertIsNone(node.guard_reason(st, 100.249))
        self.assertIn('跟随目标', node.guard_reason(st, 100.25))

    def test_targets_cannot_substitute_for_heartbeats(self):
        # In both streams send a new, fresh target on every 120 Hz tick.
        # The endpoint still needs a live control/UI heartbeat.
        def stream(heartbeats):
            for i in range(1, 121):
                batch = [dict(type='HB')] if heartbeats and i % 3 == 0 else []
                yield i/120, batch + [target(i)]
        good = Endpoint(list(stream(True)))
        self.assertEqual(good.applied, list(range(1, 121)))
        self.assertEqual(len(good.rows), 120)
        missing = Endpoint(list(stream(False)))
        self.assertEqual(missing.applied, list(range(1, 37)))
        self.assertEqual(len(missing.rows), 36)
        self.assertEqual(missing.reason, 'Transport peer heartbeat expired')
        self.assertTrue(missing.stop.called)

    def test_clock_recovery_ignores_inflight_and_accepts_fresh_targets_once(self):
        e = Endpoint([(.01, [target(1)]), (.02, [target(2, raw_sent=100.0225)]),
                      (.03, [target(3), target(4, resume_token='wrong')]),
                      (.04, [target(5, resume_token='b'*32)]),
                      (.05, [target(5, resume_token='b'*32), target(6, resume_token='b'*32)])])
        self.assertEqual(e.acks[1]['retry'], 'clock_resync')
        self.assertEqual(e.applied, [1, 5, 6])
        self.assertEqual(len(e.rows), 3)
        self.assertEqual(e.reason, '')

    def test_mit_mode_refresh_and_nonmotion_query(self):
        e = Endpoint([(.01, [target(1, frames=MIT, refresh_follow_mode='mit'),
                             target(2, frames=MIT, refresh_follow_mode='mit'),
                             dict(type='CMD', frames=READ)]),
                      (.02, [target(3, frames=MIT), dict(type='CMD', frames=JOINT)])])
        self.assertEqual(e.applied, [2])
        self.assertEqual(e.writes, [[0x151], [0x4AF], [0x151, *node.MIT_IDS, 0x159]])
        self.assertEqual(e.rows[0][2], [list(p) for p in MIT])
        self.assertIn('禁止混用', e.reason)

    def test_no_mode_change_or_unprimed_mit_after_coalescing(self):
        e = Endpoint([(.01, [target(1, frames=MIT, refresh_follow_mode='mit'),
                             target(2, frames=MIT)])])
        self.assertIn('首次 MIT', e.reason)
        self.assertEqual(e.applied, [])
        for first, second in ((JOINT, MIT), (MIT, JOINT)):
            e = Endpoint([(.01, [target(1, frames=first, refresh_follow_mode=(
                             'mit' if first is MIT else True))]), (.02, [target(2, frames=second)])])
            self.assertEqual(e.applied, [1])
            self.assertIn('运动模式', e.reason)

    def test_invalid_frame_latches_and_no_receipt_on_failed_can(self):
        invalid = [target(2, frames=JOINT[:-1]), target(2, frames=[GRIP]),
                   target(2, follow=False), target(2, refresh_follow_mode='mit'),
                   target(2, uncertainty=.009), target(True),
                   target(2, frames=JOINT[:-1]+[(0x159, struct.pack('>iHBB', 0, 501, 1, 0).hex())])]
        for bad in invalid:
            with self.subTest(bad=bad):
                e = Endpoint([(.01, [target(1), bad])])
                self.assertTrue(e.reason)
                self.assertEqual(e.writes, [[0x151]])
                self.assertEqual(e.applied, [])
                self.assertEqual(e.rows, [])
        e = Endpoint([(.01, [target(1)])], fail_can=True)
        self.assertFalse(e.acks[0]['ok'])
        self.assertEqual(e.reason, 'synthetic CAN error')
        self.assertNotIn('applied', e.acks[0])
        self.assertEqual(e.rows, [])


if __name__ == '__main__':
    unittest.main()
