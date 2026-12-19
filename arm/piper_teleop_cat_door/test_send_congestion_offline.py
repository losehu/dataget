"""Brief vs sustained UDP send congestion vs a real link failure. No sockets."""
import errno
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import wired_client as client
from link_timing import WIFI_TIMING, WIRED_TIMING


def refused(code):
    return OSError(code, 'refused')


class FakeClock:
    def __init__(self):
        self.now = 0.
        self.waits = []

    def __call__(self):
        return self.now

    def sleep(self, step):
        self.waits.append(step)
        self.now += step


class TransmitTests(unittest.TestCase):
    def run_transmit(self, outcomes, budget=.002, sock=None):
        clock = FakeClock()
        calls = []

        def send():
            calls.append(clock.now)
            outcome = outcomes.pop(0) if outcomes else None
            if outcome is not None:
                raise outcome
        with patch.object(client.select, 'select',
                          side_effect=lambda r, w, x, step: clock.sleep(step) or ([], w, [])):
            try:
                return client.transmit(send, sock, budget, clock, clock.sleep), calls, clock
            except OSError as exc:
                exc.calls, exc.clock = calls, clock
                raise

    def test_brief_congestion_is_retried_within_budget(self):
        for code in (errno.EAGAIN, errno.ENOBUFS):
            retries, calls, clock = self.run_transmit([refused(code)] * 3, sock=object())
            self.assertEqual(retries, 3)
            self.assertEqual(len(calls), 4)
            self.assertLessEqual(clock.now, .002)

    def test_sustained_congestion_gives_up_at_budget(self):
        with self.assertRaises(client.SendCongested) as caught:
            self.run_transmit([refused(errno.ENOBUFS)] * 1000, budget=.002)
        self.assertEqual(caught.exception.errno, errno.ENOBUFS)
        self.assertIsInstance(caught.exception, OSError)  # unhandled callers still fail closed
        self.assertAlmostEqual(caught.exception.clock.now, .002)
        self.assertLessEqual(max(caught.exception.clock.waits), client.TX_RETRY_STEP)

    def test_zero_budget_tries_exactly_once(self):
        with self.assertRaises(client.SendCongested) as caught:
            self.run_transmit([refused(errno.EAGAIN)], budget=0)
        self.assertEqual(len(caught.exception.calls), 1)

    def test_real_link_failure_is_never_retried(self):
        for code in (errno.ENETUNREACH, errno.ENETDOWN, errno.EHOSTUNREACH, errno.ENODEV, errno.EMSGSIZE):
            with self.assertRaises(OSError) as caught:
                self.run_transmit([refused(code)])
            self.assertNotIsInstance(caught.exception, client.SendCongested)
            self.assertEqual(caught.exception.errno, code)
            self.assertEqual(len(caught.exception.calls), 1)

    def test_socket_buffer_waits_on_select_device_queue_sleeps(self):
        clock = FakeClock()
        selected = []
        outcomes = [refused(errno.EAGAIN), refused(errno.ENOBUFS)]

        def send():
            if outcomes:
                raise outcomes.pop(0)
        with patch.object(client.select, 'select',
                          side_effect=lambda r, w, x, step: selected.append(w) or ([], w, [])):
            client.transmit(send, 'sock', .002, clock, clock.sleep)
        self.assertEqual(selected, [['sock']])
        self.assertEqual(len(clock.waits), 1)


def bare_link(timing):
    link = object.__new__(client.Link)
    link.cfg = dict(connection_profile='wifi' if timing is WIFI_TIMING else 'ethernet',
                    interface='lo', local_ip='127.0.0.1')
    link.key = bytes(32)
    link.sock = object()
    link.peer = ('127.0.0.2', 1)
    link.client, link.boot, link.operation = 'c', 'b', 'op'
    link.sequence = 0
    link.timing = timing
    link.tx_lock = threading.Lock()
    link.lock = threading.RLock()
    link.wifi_pings = __import__('collections').deque(maxlen=32)
    return link


class LinkSendTests(unittest.TestCase):
    def setUp(self):
        self.link = bare_link(WIFI_TIMING)
        self.packets = []
        self.outcomes = []

        def udp_send(sock, packet, address, cfg):
            self.packets.append(packet)
            if self.outcomes:
                outcome = self.outcomes.pop(0)
                if outcome is not None:
                    raise outcome
        patcher = patch.object(client, 'udp_send', side_effect=udp_send)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_retry_sends_identical_bytes_and_clears_congestion(self):
        self.outcomes = [refused(errno.ENOBUFS), refused(errno.EAGAIN)]
        self.link.tx_congested_since = 1.
        with patch.object(client.select, 'select', return_value=([], [], [])):
            self.link.send('PING')
        self.assertEqual(len(self.packets), 3)
        self.assertEqual(len(set(self.packets)), 1)  # same seq, same stamp: no new command
        self.assertEqual(self.link.sequence, 1)
        self.assertEqual(self.link.tx_retries, 2)
        self.assertEqual(self.link.tx_drops, 0)
        self.assertIsNone(self.link.tx_congested_since)

    def test_sustained_congestion_drops_and_marks_start(self):
        self.outcomes = [refused(errno.ENOBUFS)] * 10000
        with self.assertRaises(client.SendCongested):
            self.link.send('PING')
        first = self.link.tx_congested_since
        self.assertIsNotNone(first)
        with self.assertRaises(client.SendCongested):
            self.link.send('PING')
        self.assertEqual(self.link.tx_congested_since, first)  # measured from the first drop
        self.assertEqual(self.link.tx_drops, 2)
        self.assertEqual(self.link.sequence, 2)  # dropped bytes are never resent
        self.outcomes = []
        self.link.send('PING')
        self.assertIsNone(self.link.tx_congested_since)

    def test_real_link_failure_is_not_counted_as_congestion(self):
        self.outcomes = [refused(errno.ENETDOWN)]
        with self.assertRaises(OSError) as caught:
            self.link.send('PING')
        self.assertNotIsInstance(caught.exception, client.SendCongested)
        self.assertEqual(len(self.packets), 1)
        self.assertIsNone(self.link.tx_congested_since)
        self.assertEqual(self.link.tx_drops, 0)

    def test_stall_limit_follows_route_peer_timeout(self):
        for timing in (WIFI_TIMING, WIRED_TIMING):
            link = bare_link(timing)
            limit = timing['peer_timeout']
            self.assertIsNone(link.tx_stalled(5.))
            link.tx_congested_since = 5.
            self.assertIsNone(link.tx_stalled(5. + limit - .001))
            self.assertAlmostEqual(link.tx_stalled(5. + limit + .01), limit + .01)
            link.metadata, link.route_error = {}, None
            link.clock = NS(uncertainty=0.)
            for now, healthy in ((5. + limit - .001, True), (5. + limit + .01, False)):
                link.route_checked, link.peer_seen = now, NS(value=now)
                with patch.object(client.time, 'monotonic', return_value=now):
                    self.assertEqual(link.healthy(), healthy)


class FollowCongestionTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.
        changes = patch.object(client, 'time', NS(monotonic=lambda: self.now))
        changes.start()
        self.addCleanup(changes.stop)

    def async_link(self):
        link = bare_link(WIFI_TIMING)
        link.metadata = dict(async_follow_v1=True, follow_mode_with_target=True,
                             target_history_v1=True)
        link.clock_recovery = None
        link.actor = (None, None, None, threading.Event())
        link.clock = NS(uncertainty=.0001)
        link.congested = False

        def send(kind, **fields):
            if link.congested:
                raise client.SendCongested(errno.ENOBUFS, 'congested')
            return self.now, dict(target_offset=100., target_uncertainty=.0001, raw_sent=self.now)
        link.send = Mock(side_effect=send)
        link.start_async_follow()
        return link

    def test_dropped_target_is_skipped_never_resent(self):
        link = self.async_link()
        self.assertEqual(link.submit_target([(0x155, bytes(8))]), 1)
        link.congested = True
        self.now += .01
        self.assertIsNone(link.submit_target([(0x156, bytes(8))]))
        stream = link.stream
        self.assertEqual(sorted(stream.pending), [1])
        self.assertEqual([entry[0] for entry in stream.carried], [1])  # never in history
        self.assertAlmostEqual(stream.deadline, 10.25)  # still the first target's budget
        link.congested = False
        self.now += .01
        self.assertEqual(link.submit_target([(0x157, bytes(8))]), 3)
        sent = [call.kwargs['frames'][0][0] for call in link.send.call_args_list]
        self.assertEqual(sent, [0x155, 0x156, 0x157])  # 0x156 attempted once, then abandoned
        self.assertEqual(link.send.call_args.kwargs['history'][0][0], 1)

    def test_continuous_drops_hit_the_miss_budget(self):
        link = self.async_link()
        link.congested = True
        self.assertIsNone(link.submit_target([(0x155, bytes(8))]))
        self.assertAlmostEqual(link.stream.deadline, 10.25)  # no confirmed target yet
        self.now = 10.2
        self.assertIsNone(link.submit_target([(0x155, bytes(8))]))
        self.now = 10.25
        with self.assertRaisesRegex(RuntimeError, '确认超时'):
            link.submit_target([(0x155, bytes(8))])
        self.assertFalse(link.stream.pending)

    def sync_link(self, timing):
        link = bare_link(timing)
        link.pending = {}
        link.clock_recovery = None
        link.last_follow_ok = self.now - .01
        link.follow_deadline = None
        link.actor = (None, None, None, threading.Event())
        link.send = Mock(side_effect=client.SendCongested(errno.EAGAIN, 'congested'))
        return link

    def test_sync_follow_skips_only_within_wifi_budget(self):
        link = self.sync_link(WIFI_TIMING)
        frames = [[0x155, bytes(8).hex()]]
        with patch('builtins.print'):
            self.assertIsNone(link.rpc('CMD', follow=True, frames=frames))
        self.assertAlmostEqual(link.follow_deadline, 10.24)
        self.assertFalse(link.actor[3].is_set())
        self.assertFalse(link.pending)
        self.now = 10.24
        with self.assertRaisesRegex(RuntimeError, '确认超时'):
            link.rpc('CMD', follow=True, frames=frames)
        self.assertTrue(link.actor[3].is_set())
        self.assertEqual(link.send.call_count, 1)

    def test_wired_follow_and_unconfirmed_first_target_stop(self):
        for timing, last_ok in ((WIRED_TIMING, self.now - .01), (WIFI_TIMING, float('-inf'))):
            link = self.sync_link(timing)
            link.last_follow_ok = last_ok
            with patch('builtins.print'), self.assertRaisesRegex(RuntimeError, '发送拥塞'):
                link.rpc('CMD', follow=True, frames=[[0x155, bytes(8).hex()]])
            self.assertTrue(link.actor[3].is_set())
            self.assertFalse(link.pending)

    def test_nonfollow_rpc_reports_congestion_to_caller(self):
        link = self.sync_link(WIFI_TIMING)
        with self.assertRaises(client.SendCongested):
            link.rpc('CLAIM')
        self.assertFalse(link.actor[3].is_set())
        self.assertFalse(link.pending)


class ReceiveLoopTests(unittest.TestCase):
    def loop_once(self, link, now):
        def select(*unused):
            link.closed.set()
            return [], [], []
        with patch.object(client, 'request_realtime'), \
                patch.object(client.select, 'select', side_effect=select), \
                patch.object(client.time, 'monotonic', return_value=now), patch('builtins.print'):
            link.run()

    def link(self):
        link = bare_link(WIFI_TIMING)
        link.closed = threading.Event()
        link.trace = None
        link.clock_recovery = None
        link.peer_seen = NS(value=100.)
        link.actor = (NS(value=100.), NS(value=100.), None, threading.Event())
        link.healthy = Mock(return_value=True)
        link.error = None
        link.send = Mock(side_effect=client.SendCongested(errno.ENOBUFS, 'congested'))
        return link

    def test_dropped_probe_keeps_follow_running(self):
        link = self.link()
        link.tx_congested_since = 100.
        self.loop_once(link, 100.05)
        sent = [call.args[0] for call in link.send.call_args_list]
        self.assertEqual(sent, ['PING', 'HB'])  # each dropped alone, nothing resent
        self.assertFalse(link.actor[3].is_set())
        self.assertIsNone(link.error)

    def test_sustained_congestion_stops_follow(self):
        link = self.link()
        link.tx_congested_since = 100.
        link.actor = link.actor + (Mock(),)
        self.loop_once(link, 100. + WIFI_TIMING['peer_timeout'] + .01)
        self.assertTrue(link.actor[3].is_set())
        self.assertIn('发送持续拥塞', link.actor[4].call_args.args[0])

    def test_real_link_failure_still_stops_follow(self):
        link = self.link()
        def fail(*unused, **fields):
            link.closed.set()
            raise refused(errno.ENETDOWN)
        link.send = Mock(side_effect=fail)
        link.actor = link.actor + (Mock(),)
        self.loop_once(link, 100.05)
        self.assertTrue(link.actor[3].is_set())
        self.assertIn('链路线程异常', link.actor[4].call_args.args[0])


class StopTests(unittest.TestCase):
    def send_stop(self, outcomes):
        sent = []

        def udp_send(sock, packet, address, cfg):
            sent.append(packet)
            outcome = outcomes.pop(0) if outcomes else None
            if outcome is not None:
                raise outcome
        sock = Mock()
        with patch.object(client, 'config', return_value=dict(peer_ip='127.0.0.2', control_port=1)), \
                patch.object(client, 'udp_socket', return_value=sock), \
                patch.object(client, 'key_bytes', return_value=bytes(32)), \
                patch.object(client, 'udp_send', side_effect=udp_send), \
                patch.object(client, 'STOP_SEND_BUDGET', 0):
            try:
                client.send_stop()
            finally:
                sock.close.assert_called_once()
        return sent

    def test_one_refused_copy_does_not_cancel_the_rest(self):
        sent = self.send_stop([refused(errno.ENETUNREACH), refused(errno.ENOBUFS), None])
        self.assertEqual(len(sent), 3)
        self.assertEqual(len(set(sent)), 1)

    def test_stop_fails_loudly_when_no_copy_left(self):
        with self.assertRaises(OSError):
            self.send_stop([refused(errno.ENETDOWN)] * 3)


if __name__ == '__main__':
    unittest.main()
