"""ARM Link ↔ Cat dispatch ↔ recorder using signed packets and two virtual clocks.

Run from the door client with python3 -B -m unittest test_async_follow_integration.
No sockets, CAN, UI, hardware, child processes, real-time waits or real credentials.
"""
from collections import deque
from contextlib import ExitStack
import struct
import sys
import tempfile
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from cat_side import can_record_feed as feed, wired_node as cat
import wired_client as arm


def target(n, mit):
    if mit:
        frames = [(cid, bytes.fromhex('8000000000800800')) for cid in cat.MIT_IDS]
    else:
        frames = [(cid, struct.pack('>ii', n, -n)) for cid in range(0x155, 0x158)]
    return frames + [(0x159, struct.pack('>iHBB', 1000 + n, 500, 1, 0))]


class FollowIntegration(unittest.TestCase):
    def exercise(self, scenario):
        # One yield gives the board a complete dispatch cycle. Its next select
        # resumes the sender, so the test can delay delivery without sleeping.
        self.now, self.offset = 100., 20.
        self.tx, self.rx = deque(), deque()
        self.writes, self.records = [], []
        route = dict(connection_profile='wifi', interface='test', local_ip='192.0.2.2')
        config = dict(connection_profile='wifi', peer_ip=route['local_ip'], control_port=12345)
        key, sock = bytes(32), Mock()
        state = cat.GuardState(cat.mp.get_context('spawn'))
        signals, processes = Mock(), Mock()
        processes.get_context.return_value.Process.return_value.is_alive.return_value = False

        def arm_read(*args):
            if not self.rx:
                raise BlockingIOError
            return self.rx.popleft(), self.link.peer

        def arm_select(*args):
            self.link.closed.set()  # Stop Link.run after draining this batch.
            return ([self.link.sock] if self.rx else []), [], []

        def cat_read(*args):
            if not self.tx:
                raise BlockingIOError
            return self.tx.popleft(), ('192.0.2.1', 4321), route

        self.can_rx = deque()
        self.state = state
        self.damping = Mock()
        bus = Mock()
        def receive_can(*args):
            if not self.can_rx:
                raise BlockingIOError
            cid, data = self.can_rx.popleft()
            return cat.CAN_FRAME.pack(cid, len(data), data), [], 0, None
        bus.recvmsg.side_effect = receive_can

        def cat_select(*args):
            try:
                next(script)
            except StopIteration:
                signals.signal.call_args.args[1]()  # endpoint's own terminate()
                return [], [], []
            return ([sock] if self.tx else []) + ([bus] if self.can_rx else []), [], []

        def record(packet):
            self.records.append(feed.decode_packet(packet))
            return len(packet)

        # Exercise the production serialization and batch filtering in flush().
        tap = object.__new__(feed.RecorderFeed)
        tap.peer, tap.batch = NS(send=record, close=lambda: None), []
        tap.listener, tap.next_accept = None, float('inf')
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            cfg = dict(lock_file=tmp+'/lock', local_events_socket=tmp+'/events',
                       can_channel='test', control_port=config['control_port'])
            stack.enter_context(patch.dict(sys.modules, can_record_feed=NS(RecorderFeed=lambda path: tap)))
            stack.enter_context(patch.multiple(cat,
                config=lambda: cfg, configured_gripper_limit=lambda: 500,
                endpoint_profiles=lambda cfg: [route], assert_wired=Mock(), interface_metadata=lambda cfg: {},
                key_bytes=lambda cfg: key, GuardState=lambda ctx: state, mp=processes,
                os=Mock(), socket=Mock(), signal=signals, can_socket=lambda ch: bus, damping_stop=self.damping,
                time=NS(monotonic=lambda: self.now+self.offset),
                raw_time=lambda: self.now+self.offset, clock_pair=lambda: (self.now+self.offset,)*2,
                endpoint_socket=lambda port: sock, select=NS(select=cat_select), receive_endpoint=cat_read,
                send_can=lambda bus, frames: self.writes.append(frames),
                udp_send=lambda sock, data, *args: self.rx.append(data)))
            stack.enter_context(patch.multiple(arm,
                config=lambda: config, assert_wired=Mock(), udp_socket=Mock(), request_realtime=Mock(),
                time=NS(monotonic=lambda: self.now, time=lambda: self.now), raw_time=lambda: self.now,
                clock_pair=lambda: (self.now,)*2, key_bytes=lambda cfg: key,
                select=NS(select=arm_select), udp_receive=arm_read,
                udp_send=lambda sock, data, *args: self.tx.append(data)))
            with patch.object(threading.Thread, 'start'):
                self.link = arm.Link()
            # Packet-only scenarios model a legacy host with no CAN simulator.
            if not getattr(self, 'with_guard', False):
                transmit = arm.udp_send
                def legacy(sock, data, *args):
                    packet = arm.decode(data, key)
                    if packet.pop('driver_guard_v1', None):
                        data = arm.encode(packet, key)
                    transmit(sock, data, *args)
                stack.enter_context(patch.object(arm, 'udp_send', legacy))
            script = scenario()
            stack.enter_context(patch('builtins.print'))
            cat.main()

    def pump(self, expected_error=None):
        self.link.route_checked = self.now
        if self.link.actor:
            self.link.actor[0].value = self.link.actor[1].value = self.now
        self.link.run()
        self.link.closed.clear()
        if expected_error is None:
            self.assertIsNone(self.link.error)
        else:
            self.assertIn(expected_error, self.link.error)

    def connect(self):
        self.pump()  # HELLO, then enough PING/PONG exchanges for the RAW clock fit.
        for _ in range(6):
            self.now += .0005
            yield
            self.now += .0005
            self.pump()
        self.assertTrue(self.link.healthy())
        self.stop = threading.Event()
        self.link.actor = (NS(value=self.now), NS(value=self.now), threading.Event(), self.stop)
        self.link.operation = '1'*32
        self.link.send('CLAIM', request='2'*32)
        cid, data = cat.FOLLOW_MODE_FRAME
        self.link.send('CMD', request='3'*32, frames=[[cid, data.hex()]])
        yield
        self.pump()
        self.assertEqual(self.writes, [[cat.FOLLOW_MODE_FRAME]])
        self.writes.clear()
        self.assertTrue(self.link.start_async_follow())

    def guarded_follow(self):
        yield from self.connect()
        self.assertTrue(self.link.metadata['driver_guard_v1'])
        self.can_rx.extend([(0x2A1, bytes([1,0,1,0,0,0,0,0])), (0x2A8, bytes(8))])
        self.can_rx.extend((cid, bytes.fromhex('0000000000400000')) for cid in cat.DRIVERS)
        self.now += .023
        self.link.submit_target(target(1, True), 'mit')
        yield
        self.pump()
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.link.driver_snapshot[2], (64,)*6)
        self.assertFalse(self.stop.is_set())

    def test_fault_in_one_can_batch_latches_before_next_target(self):
        self.with_guard = True
        def scenario():
            yield from self.guarded_follow()
            self.now += .025
            self.can_rx.extend([(0x262, bytes.fromhex('0000000000a40000')),
                                (0x262, bytes.fromhex('0000000000400000'))])
            self.link.submit_target(target(2, True), False)
            yield
            self.pump(expected_error='J2 驱动故障或失能 flags=0xa4')
            self.assertTrue(self.state.latched.value)
            self.assertIn(b'J2', self.state.stop_reason.value)
            self.assertTrue(self.damping.called)
            self.assertEqual(len(self.writes), 1)
            self.assertTrue(self.stop.is_set())
        self.exercise(scenario)

    def test_lost_status_recovers_with_original_driver_times(self):
        self.with_guard = True
        def scenario():
            yield from self.guarded_follow()
            previous = self.link.driver_snapshot
            self.now += .025
            self.can_rx.append((0x261, bytes.fromhex('0000000000400000')))
            yield
            self.rx.clear()  # lose an entire heartbeat
            self.now += .025
            yield
            statuses = [arm.decode(p, self.link.key) for p in self.rx]
            self.assertTrue(any('drivers' in m for m in statuses))
            self.pump()
            self.assertEqual(previous, self.link.driver_snapshot)
            self.assertFalse(self.stop.is_set())
        self.exercise(scenario)

    def test_summary_timeout_even_with_fresh_raw_frames(self):
        import hardware
        reader = object.__new__(hardware.CanReader)
        reader.channel, reader.max_age = 'netcan0', .30
        reader.get = Mock(return_value=[(bytes(8), 10.)]*2)
        reader.status_frames = Mock(side_effect=AssertionError('raw fallback'))
        link = NS(operation='current', driver_snapshot=('current', 9.8, (64,)*6))
        with patch.object(hardware, 'get_link', return_value=link), patch.object(hardware, 'time') as clock:
            clock.monotonic.return_value = 10.
            self.assertEqual(reader.status(require_enabled=True)[1], [True]*6)
            clock.monotonic.return_value = 10.11
            with self.assertRaises(hardware.FramesUnavailable):
                reader.status(require_enabled=True)

    def test_missing_one_driver_blocks_first_follow(self):
        self.with_guard = True
        def scenario():
            yield from self.connect()
            self.can_rx.extend([(0x2A1, bytes([1,0,1,0,0,0,0,0])), (0x2A8, bytes(8))])
            self.can_rx.extend((cid, bytes.fromhex('0000000000400000')) for cid in cat.DRIVERS[:-1])
            self.link.submit_target(target(1, True), 'mit')
            yield
            self.assertIn(b'0x266', self.state.stop_reason.value)
            self.assertTrue(self.state.latched.value)
            self.assertFalse(self.writes)
        self.exercise(scenario)

    def test_snapshot_roundtrip_and_legacy(self):
        client = object.__new__(arm.Link)
        client.metadata = {'driver_guard_v1': True}
        items = [[cid, '0102030405060708', 100.001] for cid in sorted(cat.SENSORS)]
        items += [[0x261, '0000000000400000', 100.002], [0x4af, '0100000000000000', 100.002]]
        items.append([0x2A5, '1234567890abcdef', 100.003])
        legacy = list(cat.feedback_batches(items, False))
        self.assertEqual(sum([m['frames'] for m in legacy], []), items)
        compact, = cat.feedback_batches(items, True)
        self.assertLess(len(arm.encode(compact, bytes(32))), sum(len(arm.encode(m,bytes(32))) for m in legacy))
        client.expand_snapshot(compact)
        self.assertEqual(len(compact['frames']), 11)
        self.assertEqual([r for r in compact['frames'] if r[0] == 0x2A5], [items[-1]])
        self.assertIn(items[-2], compact['frames'])
        self.assertNotIn(items[-3], compact['frames'])
        for data in ('AAAA', '!', '', 'A'*244):
            with self.assertRaises(ValueError):
                client.expand_snapshot(dict(snapshot=data, frames=[]))

    def test_single_driver_times_out_while_other_feedback_keeps_arriving(self):
        self.with_guard = True
        def scenario():
            yield from self.guarded_follow()
            for n in range(2, 39):
                self.now += 1/120
                self.can_rx.extend([(0x2A1, bytes([1,0,1,0,0,0,0,0])), (0x2A8, bytes(8))])
                self.can_rx.extend((cid, bytes.fromhex('0000000000400000')) for cid in cat.DRIVERS[1:])
                self.link.submit_target(target(n, True), False)
                yield
                if self.state.latched.value:
                    break
                self.pump()
                self.link.drain_targets()
            self.assertTrue(self.damping.called)
            self.assertIn(b'0x261', self.state.stop_reason.value)
            self.assertGreaterEqual(n, 37)
        self.exercise(scenario)

    def test_summary_from_another_operation_cannot_refresh_status(self):
        self.with_guard = True
        def scenario():
            yield from self.guarded_follow()
            link = self.link
            before = link.driver_snapshot
            other = dict(link.last_status, operation='previous')
            other['drivers'] = dict(flags=[64]*6, oldest=other['remote_time']+1)
            link.accept_drivers(other, self.now)
            self.assertIs(link.driver_snapshot, before)
            other['operation'] = link.operation
            with self.assertRaises(ValueError):
                link.accept_drivers(other, self.now)
            other['drivers']['flags'][5] = 0
            with self.assertRaisesRegex(ValueError, '失能'):
                link.accept_drivers(other, self.now)
        self.exercise(scenario)

    def test_local_timeout_without_new_udp_input(self):
        self.with_guard = True
        def scenario():
            yield from self.guarded_follow()
            self.now += .301
            yield
            self.assertTrue(self.state.latched.value)
            self.assertTrue(self.damping.called)
            self.assertIn(b'0x2a1', self.state.stop_reason.value)
        self.exercise(scenario)

    def test_wifi_sync_ack_after_newer_feedback_is_valid_once(self):
        def scenario():
            yield from self.connect()
            link = self.link
            self.assertTrue(link.metadata['wifi_order_v1'])
            link.stream = None
            request = 'a'*32
            done, reply = threading.Event(), {}
            link.pending[request] = (done, reply, None, self.now, link.operation)
            cid, data = cat.FOLLOW_MODE_FRAME
            link.send('CMD', request=request, frames=[[cid, data.hex()]])
            yield
            ack, = [p for p in self.rx if arm.decode(p, link.key).get('request') == request]
            self.rx.remove(ack)
            self.now += .025
            yield
            self.pump()
            self.assertGreater(link.remote_sequence, arm.decode(ack, link.key)['seq'])
            last = link.peer_seen.value
            self.now += .026  # 51 ms from submission and behind a newer status
            self.rx.extend([ack, ack])
            self.pump()
            self.assertTrue(done.is_set())
            self.assertTrue(reply['ok'])
            self.assertEqual(last, link.peer_seen.value)
            self.assertEqual(len(self.writes), 1)
            self.assertFalse(self.stop.is_set())
        self.exercise(scenario)

    def test_wifi_stale_or_unmatched_confirmation_never_renews_peer(self):
        def scenario():
            yield from self.connect()
            link = self.link
            request = 'b'*32
            done = threading.Event()
            link.pending[request] = (done, {}, None, self.now, link.operation)
            ack = dict(type='ACK', operation=link.operation, request=request, ok=True,
                       seq=link.remote_sequence+1, boot=link.boot, tx_raw=self.now+self.offset)
            before = link.peer_seen.value
            for overrides in (dict(operation='wrong'), dict(request='wrong'), dict(boot='wrong'),
                              dict(tx_raw=None), dict(tx_raw=ack['tx_raw']+.1),
                              dict(tx_raw=ack['tx_raw']-.1)):
                self.rx.append(arm.encode(dict(ack, **overrides), link.key))
            self.pump()
            self.assertFalse(done.is_set())
            self.now += .076
            self.rx.append(arm.encode(dict(ack, tx_raw=self.now+self.offset), link.key))
            self.pump()
            self.assertFalse(done.is_set())
            self.assertEqual(before, link.peer_seen.value)
        self.exercise(scenario)

    def test_continuous_targets_cannot_starve_heartbeats_or_clock_probes(self):
        def scenario():
            yield from self.connect()
            start = self.now
            self.tx.clear()
            pongs = 0
            for n in range(1, 157):
                self.now = start + n/120
                if n % 3 == 0:
                    self.link.send('HB', control_age=0., ui_age=0., stop=False)
                if n % 6 == 0:
                    self.link.send('PING')
                self.link.submit_target(target(n, False))
                # Deliver the newer motion first, then PING, then HB.
                self.tx.reverse()
                self.now += .0005
                yield
                pongs += sum(arm.decode(p, self.link.key)['type'] == 'PONG' for p in self.rx)
                self.now += .0005
                self.pump()
                self.tx.clear()  # use the schedule above instead of pump's periodic probes
                self.assertEqual([r.seq for r in self.link.drain_targets()], [n])
            self.assertEqual(pongs, 26)
            self.assertEqual(len(self.writes), 156)
            self.assertFalse(self.stop.is_set())
        self.exercise(scenario)

    def test_hb_and_ping_duplicates_and_stale_session_do_not_renew(self):
        def scenario():
            yield from self.connect()
            link = self.link
            self.tx.clear()
            with patch.object(cat, 'renew_lease', wraps=cat.renew_lease) as renew:
                for _ in range(2):
                    link.send('HB', control_age=0., ui_age=0., stop=False)
                    link.send('PING')
                    self.now += .001
                newest = list(self.tx)[-2:]
                self.tx.reverse()
                self.tx.extend(newest)
                yield
                self.assertEqual(renew.call_count, 1)
                self.assertEqual(sum(arm.decode(p, link.key)['type'] == 'PONG' for p in self.rx), 1)
                other = dict(arm.decode(newest[0], link.key), seq=99999, operation='previous')
                self.tx.append(arm.encode(other, link.key))
                link.send('HB', control_age=0., ui_age=0., stop=False)
                yield
                self.assertEqual(renew.call_count, 2)
        self.exercise(scenario)

    def test_valid_stop_heartbeat_overtaken_by_target_cancels_pending_motion(self):
        def scenario():
            yield from self.connect()
            self.tx.clear()
            self.link.send('HB', control_age=0., ui_age=0., stop=True)
            self.link.submit_target(target(1, False))
            self.tx.reverse()
            yield
            self.assertEqual(self.writes, [])
            self.assertEqual(self.records, [])
            self.now += .025
            yield
            self.pump()
            self.assertTrue(self.stop.is_set())
        self.exercise(scenario)

    def test_wifi_only_matches_live_clock_requests_once_before_peer_progress(self):
        def scenario():
            yield from self.connect()
            l = self.link
            self.tx.clear()
            self.now += .001
            l.send('PING')
            self.now += .001
            yield
            pong, = [m for m in (arm.decode(p, l.key) for p in self.rx) if m['type']=='PONG']
            self.rx.clear()
            before = l.peer_seen.value
            self.now += .001
            for override in (dict(t0=pong['t0']-.01), dict(raw_t0=pong['raw_t0']-.01),
                             dict(raw_t1=pong['raw_t2']+.01), dict(clock_domain='wrong')):
                self.rx.append(arm.encode(dict(pong, **override), l.key))
            self.pump()
            self.assertEqual(l.peer_seen.value, before)
            self.rx.append(arm.encode(pong, l.key))
            self.pump()
            self.assertEqual(l.peer_seen.value, self.now)
            self.now += .002
            self.rx.append(arm.encode(dict(pong, seq=pong['seq']+1), l.key))
            self.pump()
            self.assertLess(l.peer_seen.value, self.now)
        self.exercise(scenario)

    def test_superseded_probe_and_pre_resync_probe_never_count_as_progress(self):
        def scenario():
            yield from self.connect()
            link = self.link
            self.tx.clear()
            for _ in range(2):
                self.now += .001
                link.send('PING')
            yield
            old, new = [m for m in (arm.decode(p, link.key) for p in self.rx) if m['type']=='PONG']
            self.rx.clear()
            self.assertTrue(link._accept_reply(new, self.now))
            self.assertFalse(link._accept_reply(dict(old, seq=new['seq']+1), self.now))
            self.now += .001
            link.send('PING')
            yield
            probe, = [m for m in (arm.decode(p, link.key) for p in self.rx) if m['type']=='PONG']
            self.now += .001
            link.clock_recovery = arm.FollowClockRecovery('test', self.now, link.timing)
            self.assertFalse(link._accept_reply(probe, self.now))
        self.exercise(scenario)

    def test_wifi_late_or_previous_operation_pong_never_renews_watchdog(self):
        def scenario():
            yield from self.connect()
            link = self.link
            self.tx.clear()
            self.now += .001
            link.send('PING')
            self.now += .0005
            yield
            packet, = [p for p in self.rx if arm.decode(p, link.key)['type']=='PONG']
            self.rx.clear()
            before = (link.peer_seen.value, link.remote_sequence, link.clock._sample, len(link.rtts))
            op = link.operation
            link.operation = 'next'
            # Check the receive gate directly during the synthetic handover.
            self.assertFalse(link._accept_reply(arm.decode(packet, link.key), self.now))
            link.operation = op
            self.now += .16
            self.rx.append(packet)
            self.pump()
            self.assertEqual((link.peer_seen.value, link.remote_sequence, link.clock._sample,
                              len(link.rtts)), before)
        self.exercise(scenario)

    def test_wifi_probe_overtakes_command_but_older_motion_never_replays(self):
        def scenario():
            yield from self.connect()
            self.link.submit_target(target(1, False))
            command = self.tx.pop()
            self.link.send('PING')
            self.tx.extend([command, command])
            yield
            self.pump()
            self.assertEqual(self.writes, [target(1, False)])
            self.now += 1/120
            self.link.submit_target(target(2, False))
            old = self.tx.pop()
            self.now += 1/120
            self.link.submit_target(target(3, False))
            self.tx.extend([old, command])
            yield
            self.pump()
            self.assertEqual(self.writes, [target(1, False), target(3, False)])
            self.assertFalse(self.stop.is_set())
        self.exercise(scenario)

    def test_wifi_delayed_motion_after_ping_still_requires_fresh_timestamp(self):
        def scenario():
            yield from self.connect()
            self.link.submit_target(target(1, False))
            packet = self.tx.pop()
            self.now += .063
            self.link.send('PING')
            self.tx.append(packet)
            yield
            self.assertEqual(self.writes, [])
            self.assertEqual(self.records, [])
        self.exercise(scenario)

    def test_fatal_receiver_error_is_not_cleared_by_route_check(self):
        link = object.__new__(arm.Link)
        link.stop_actor = Mock()
        link.run = Mock(side_effect=ArithmeticError('bad rx'))
        with self.assertRaises(ArithmeticError):
            link._receive_loop()
        link.route_error = None
        self.assertFalse(link.healthy())
        self.assertIn('ArithmeticError', link.rx_failure)
        link.stop_actor.assert_called_once_with(link.rx_failure)

    def test_feedback_fifo_drained_between_full_and_eviction(self):
        class Drained(arm.queue.Queue):
            def put_nowait(self, value):
                try:
                    super().put_nowait(value)
                except arm.queue.Full:
                    self.get_nowait()  # concurrent consumer completes
                    raise

        def scenario():
            yield from self.connect()
            link = self.link
            now = self.now + self.offset
            inbox = Drained(maxsize=1)
            inbox.put_nowait(None)
            link.receivers.add(inbox)
            msg = dict(type='FRAMES', seq=link.remote_sequence+1, boot=link.boot,
                       tx_raw=now, frames=[[0x261, '11'*8, now]])
            self.rx.append(arm.encode(msg, link.key))
            self.pump()
            self.assertEqual(inbox.get_nowait().arbitration_id, 0x261)
            self.assertFalse(self.stop.is_set())
        self.exercise(scenario)

    def test_joint_reordering_never_replaces_newer_data_or_renews_watchdog(self):
        def scenario():
            yield from self.connect()
            link = self.link
            now = self.now + self.offset
            before = link.remote_sequence
            def packet(seq, frames):
                return arm.encode(dict(type='FRAMES', seq=before+seq, boot=link.boot,
                                       tx_raw=now, frames=frames), link.key)
            inbox = arm.queue.Queue()
            link.receivers.add(inbox)
            self.rx.append(packet(2, [[0x261, '11'*8, now]]))
            self.pump()
            self.now += .01
            last = link.peer_seen.value
            delayed = packet(1, [[0x261, '22'*8, now-.01], [0x263, '33'*8, now-.01]])
            self.rx.extend([delayed, delayed])
            self.pump()
            one, two = inbox.get_nowait(), inbox.get_nowait()
            self.assertEqual([one.arbitration_id, two.arbitration_id], [0x261, 0x263])
            self.assertTrue(inbox.empty())
            self.assertEqual(last, link.peer_seen.value)
            self.assertEqual(link.remote_sequence, before+2)
        self.exercise(scenario)

    def test_per_kind_feedback_progress_and_legacy_fallback(self):
        def scenario():
            yield from self.connect()
            link = self.link
            packet = dict(type='FRAMES', seq=link.remote_sequence+1, tx_raw=self.now+self.offset,
                          frames=[[0x261, '00'*8, self.now+self.offset]])
            link.remote_sequence += 3
            self.assertTrue(link._accept_reply(packet, self.now))
            self.assertFalse(link._accept_reply(packet, self.now))
            link.metadata.pop('wifi_order_v1')
            packet['seq'] += 1
            self.assertFalse(link._accept_reply(packet, self.now))
            link.metadata['wifi_order_v1'] = True
            for profile in ('usb_rndis','ethernet'):
                link.cfg['connection_profile'] = profile
                self.assertFalse(link._accept_reply(packet, self.now))
        self.exercise(scenario)

    def test_lost_ack_and_coalesced_burst(self):
        def scenario():
            yield from self.connect()
            first, old, latest = (target(i, mit) for i in range(1, 4))
            self.assertEqual(self.link.submit_target(first, 'mit' if mit else False), 1)
            yield
            initial = [cat.MIT_MODE_FRAME] + first if mit else first
            self.assertEqual(self.writes, [initial])
            delayed = list(self.rx)
            self.rx.clear()
            self.assertFalse(self.link.drain_targets())

            self.now += 1/120
            old_sent = self.now
            self.assertEqual(self.link.submit_target(old), 2)
            duplicate = self.tx[-1]
            self.now += 1/120
            self.assertEqual(self.link.submit_target(latest, 'mit' if mit else True), 3)
            self.tx.append(duplicate)
            yield
            refresh = cat.MIT_MODE_FRAME if mit else cat.FOLLOW_MODE_FRAME
            self.assertEqual(self.writes, [initial, [refresh] + latest])
            self.now += .002
            self.pump()
            confirmed = self.link.drain_targets()
            # The superseded command was not written, so has no receipt.
            self.assertEqual([c.seq for c in confirmed], [1, 3])
            self.assertFalse(any(c.recovered for c in confirmed))
            self.assertEqual(len(self.records), 2)
            for ack, (stamp, kind, payload), frames in zip(confirmed, self.records, (first, latest)):
                self.assertEqual(ack.sent, stamp)
                self.assertAlmostEqual(ack.local, stamp-self.offset)
                self.assertEqual(kind, frames[0][0])
                self.assertEqual(payload, b''.join(data for _, data in frames))
            self.rx.extend(delayed)  # Late ACK for #1 must not double-count.
            self.pump()
            self.assertFalse(self.link.drain_targets())
            self.assertFalse(self.stop.is_set())

        for mit in (False, True):
            with self.subTest(mit=mit):
                self.exercise(scenario)

    def test_120_virtual_ticks_with_only_every_twelfth_ack_delivered(self):
        def scenario():
            yield from self.connect()
            start = self.now
            accepted = []
            for n in range(1, 121):
                self.now = start + n/120
                self.assertEqual(self.link.submit_target(target(n, True), 'mit' if n % 12 == 1 else False), n)
                self.now += .0005
                yield
                self.now += .0005
                # Each intervening lost ACK adds one precise timestamp to
                # the next receipt. Delivery of #12 resets the returned tail.
                replies = (arm.decode(p, self.link.key) for p in self.rx)
                reply, = (msg for msg in replies if msg.get('target_seq') == n)
                self.assertEqual([pair[0] for pair in reply['applied']],
                                 list(range(n - (n - 1) % 12, n + 1)))
                if n % 12:
                    self.rx = deque(p for p in self.rx if arm.decode(p, self.link.key)['type'] != 'ACK')
                self.pump()
                accepted.extend(self.link.drain_targets())
                self.assertEqual(len(accepted), n//12*12)
            self.assertFalse(self.stop.is_set())
            self.assertEqual(len(self.writes), 120)
            self.assertEqual([c.seq for c in accepted], list(range(1, 121)))
            self.assertEqual([c.sent for c in accepted], [r[0] for r in self.records])
            self.assertGreater(max(c.rtt_ms for c in accepted), 75)

        self.exercise(scenario)

    def test_ack_tail_negotiation_and_wire_size(self):
        def scenario():
            yield from self.connect()
            self.assertIs(self.link.metadata.get('target_ack_tail_v1'), True)
            start = self.now
            sizes = {}
            for n in range(1, 35):
                self.now = start + n/120
                # Emulate an old board that advertises asynchronous follow
                # but has no support for receipt watermarks.
                if n == 34:
                    self.link.metadata.pop('target_ack_tail_v1')
                self.assertEqual(self.link.submit_target(target(n, False)), n)
                packet = self.tx[-1]
                request = arm.decode(packet, self.link.key)
                if n in (1, 34):
                    self.assertNotIn('ack_through', request)
                else:
                    self.assertEqual(request['ack_through'], n-1)
                self.now += .0005
                yield
                reply_packet, = (p for p in self.rx
                                 if arm.decode(p, self.link.key).get('target_seq') == n)
                reply = arm.decode(reply_packet, self.link.key)
                self.assertEqual(len(reply['applied']), 32 if n == 34 else 1)
                sizes[n] = len(packet) + len(reply_packet)
                self.now += .0005
                self.pump()
                self.assertEqual([r.seq for r in self.link.drain_targets()], [n])
            # Include the extra TARGET field when checking total wire savings.
            self.assertLess(sizes[33] + 300, sizes[34])
            self.assertEqual(len(self.writes), 34)
            self.assertEqual(len(self.records), 34)
            self.assertFalse(self.stop.is_set())

        self.exercise(scenario)

    def test_lost_targets_are_not_carried_or_replayed(self):
        def scenario():
            yield from self.connect()
            sent, frames = {}, {}

            def submit(n, lose=False):
                self.now += 1/120
                sent[n], frames[n] = self.now, target(n, True)
                self.assertEqual(self.link.submit_target(frames[n], 'mit' if n == 1 else False), n)
                request = arm.decode(self.tx[-1], self.link.key)
                if lose:
                    self.tx.pop()  # The WiFi drops it; nothing ever arrives.
                return request

            def deliver():
                self.now += .0005
                yield
                self.now += .0005
                self.pump()
                return self.link.drain_targets()

            submit(1)
            self.assertEqual([c.seq for c in (yield from deliver())], [1])
            for lost, delivered in [([2],3), ([4,5],6), ([7,8,9,10],11)]:
                for n in lost:
                    submit(n, lose=True)
                request = submit(delivered)
                self.assertNotIn('history', request)
                self.assertLess(len(self.tx[-1]), 1000)
                got = yield from deliver()
                self.assertEqual([(c.seq,c.recovered) for c in got],[(delivered,False)])

            # Only packets that arrived were ever written to CAN.
            initial = [cat.MIT_MODE_FRAME] + frames[1]
            self.assertEqual(self.writes, [initial, frames[3], frames[6], frames[11]])
            recorded = [3, 6, 11]
            self.assertEqual(len(self.records), 1 + len(recorded))
            stamps = [stamp for stamp, _, _ in self.records]
            self.assertEqual(stamps, sorted(set(stamps)))  # strictly increasing
            for n, (stamp, kind, payload) in zip(recorded, self.records[1:]):
                self.assertEqual(payload, b''.join(data for _, data in frames[n]))
                self.assertAlmostEqual(stamp, sent[n] + self.offset + .0005, places=6)
            self.assertFalse(self.stop.is_set())

        self.exercise(scenario)

    def test_peers_without_target_history_keep_the_gap(self):
        def scenario():
            yield from self.connect()
            self.assertIs(self.link.metadata.get('target_history_v1'), True)
            self.link.metadata.pop('target_history_v1')  # Emulate an older Cat.
            for n in (1, 2, 3):
                self.now += 1/120
                self.link.submit_target(target(n, False))
                self.assertNotIn('history', arm.decode(self.tx[-1], self.link.key))
                if n == 2:
                    self.tx.pop()
                self.now += .0005
                yield
                self.now += .0005
                self.pump()
            self.assertEqual([(c.seq, c.recovered) for c in self.link.drain_targets()],
                             [(1, False), (3, False)])
            self.assertEqual(len(self.records), 2)
            self.assertFalse(self.stop.is_set())

        self.exercise(scenario)

    def test_trace_does_not_repeat_latch_or_change_receipts(self):
        logs = {'cat': Mock(), 'host': Mock()}

        def scenario():
            yield from self.connect()
            self.link.submit_target(target(1, False))
            yield
            self.pump()
            self.assertEqual([r.seq for r in self.link.drain_targets()], [1])
            self.stop.set()
            for _ in range(4):
                self.now += .025
                self.pump()
                yield
            self.assertEqual(len(self.records), 1)
            self.assertEqual(len(self.writes), 1)

        with patch.object(arm.wifi_trace, 'attach', side_effect=lambda sock, role, enabled: logs[role]):
            self.exercise(scenario)
        self.assertEqual(logs['cat'].pair.call_args, logs['host'].pair.call_args)
        self.assertTrue(logs['cat'].pair.called)
        self.assertEqual(sum(call.args == (2, 'TRIP') for call in logs['cat'].write.call_args_list), 1)
        self.assertTrue(any(call.args == (2, 'CONTROL_END') for call in logs['host'].write.call_args_list))

    def test_clock_resync_ignores_inflight_target_and_recovers_lost_resume_ack(self):
        def scenario():
            yield from self.connect()
            self.link.submit_target(target(1, False))
            yield
            self.pump()
            self.assertEqual([c.seq for c in self.link.drain_targets()], [1])

            # Make the second target look 0.5 ms beyond the normal age gate.
            self.now += 1/120
            clock = self.link.clock
            t, rtt, offset = clock._sample
            clock._sample = t, rtt, offset + clock.uncertainty + .0015
            self.link.submit_target(target(2, False))
            yield
            self.now += 1/120
            self.link.submit_target(target(3, False))  # Retry token not yet received.
            self.pump()
            self.assertIsNotNone(self.link.clock_recovery)
            self.assertIsNone(self.link.submit_target(target(4, False)))
            for _ in range(4):
                self.now += .0005
                yield
                self.now += .0005
                self.pump()
            self.assertEqual(self.writes, [target(1, False)])
            self.assertEqual(self.link.submit_target(target(5, False)), 4)
            yield
            self.rx.clear()
            self.now += 1/120
            self.assertEqual(self.link.submit_target(target(6, False)), 5)
            yield
            self.pump()
            self.assertIsNone(self.link.clock_recovery)
            self.assertFalse(self.stop.is_set())
            self.assertEqual(self.writes, [target(n, False) for n in (1, 5, 6)])
            self.assertEqual([c.seq for c in self.link.drain_targets()], [4, 5])

        self.exercise(scenario)

    def test_expired_target_and_stop_in_same_batch_as_new_target(self):
        def scenario():
            yield from self.connect()
            first = target(1, False)
            self.link.submit_target(first)
            yield
            self.pump()
            self.assertEqual([c.seq for c in self.link.drain_targets()], [1])
            self.link.submit_target(target(2, False))
            self.now += .070  # Outside the WiFi command age, inside the loss budget.
            yield
            self.pump()
            self.assertFalse(self.link.drain_targets())
            self.assertFalse(self.stop.is_set())
            self.now += .025
            self.link.submit_target(target(3, False))
            self.link.send('STOP', request='4'*32)
            yield
            self.pump()
            self.assertTrue(self.stop.is_set())
            self.assertEqual(self.writes, [first])
            self.assertEqual(len(self.records), 1)

        self.exercise(scenario)


if __name__ == '__main__':
    unittest.main()
