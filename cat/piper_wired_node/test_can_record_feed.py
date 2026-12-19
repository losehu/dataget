"""Local recorder tap tests. No network interfaces, CAN hardware or motors."""
from contextlib import ExitStack
import errno
import math
from pathlib import Path
import socket
import stat
import struct
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import can_record_feed as feed
import wired_node as node


GRIP = (0x159, struct.pack('>iHBB', 1000, 500, 1, 0).hex())
POSITION = [(cid, struct.pack('>ii', cid, -cid).hex()) for cid in range(0x155, 0x158)] + [GRIP]
MIT = [(cid, '8000000000800800') for cid in range(0x15A, 0x160)] + [GRIP]


class SocketTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        path = Path(stack.enter_context(tempfile.TemporaryDirectory())) / 'test.sock'
        stack.enter_context(patch.object(feed, 'FEED_PATH', path))
        # Darwin lacks Unix SEQPACKET. Exercise the connection lifecycle
        # there with STREAM. Packet boundaries are tested on Linux below.
        if sys.platform == 'darwin':
            stack.enter_context(patch.object(socket, 'SOCK_SEQPACKET', socket.SOCK_STREAM))
        self.server = feed.RecorderFeed(path)
        self.addCleanup(self.server.close)
        self.assertIsNotNone(self.server.listener)
        self.assertFalse(self.server.listener.getblocking())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def connect(self):
        client = feed.connect_feed()
        self.addCleanup(client.close)
        self.assertTrue(client.getblocking())
        client.settimeout(.5)
        self.server.accept(1.)
        self.assertFalse(self.server.peer.getblocking())
        return client

    def test_exclusive_subscription_and_idle_reconnect(self):
        first = self.connect()
        rejected = self.connect()
        self.assertEqual(rejected.recv(128), b'')
        event = (10.0625, 0x2A5, b'abcdefgh')
        self.server.batch.append(event)
        self.server.flush()
        self.assertEqual(feed.decode_packet(first.recv(128)), event)
        first.close()
        second = self.connect()
        self.server.batch.append(event)
        self.server.flush()
        self.assertEqual(feed.decode_packet(second.recv(128)), event)
        self.server.close()
        self.assertEqual(second.recv(128), b'')
        self.assertFalse(feed.FEED_PATH.exists())

    def test_stuck_reader_disconnects_after_backlog_cap(self):
        client = self.connect()
        self.server.peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        appended = 0
        for _ in range(64):
            self.server.batch.extend((float(appended + i), 0x2A6, bytes(8)) for i in range(128))
            appended += 128
            self.server.flush()
            if self.server.peer is None:
                break
            # Short congestion keeps the unsent tail. Never more than the cap.
            self.assertLessEqual(len(self.server.batch), feed.MAX_PENDING)
        self.assertIsNone(self.server.peer)
        self.assertIsNone(self.server.batch)
        self.assertGreater(appended, feed.MAX_PENDING)
        # Everything delivered before EOF is an in-order prefix, no gaps.
        data = b''
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
        size = feed.HEADER.size + 8
        stamps = [feed.decode_packet(data[i:i+size])[0] for i in range(0, len(data), size)]
        self.assertEqual(stamps, [float(i) for i in range(len(stamps))])
        self.connect()
        self.assertEqual(self.server.batch, [])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux Unix SEQPACKET')
    def test_packet_boundaries(self):
        client = self.connect()
        self.assertEqual(client.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE), socket.SOCK_SEQPACKET)
        events = [(i + .125, kind, bytes(size)) for i, (kind, size) in enumerate(feed.PAYLOAD_SIZES.items())]
        self.server.batch.extend(events)
        self.server.flush()
        self.assertEqual([feed.decode_packet(client.recv(128)) for _ in events], events)


class Peer:
    """Scripted subscriber: each send consumes the next outcome or succeeds."""
    def __init__(self, *outcomes):
        self.outcomes, self.packets, self.closed = list(outcomes), [], False

    def send(self, packet):
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if isinstance(outcome, BaseException):
            raise outcome
        self.packets.append(packet)
        return len(packet) if outcome is None else outcome

    def close(self):
        self.closed = True


def subscribed(*outcomes):
    stream = feed.RecorderFeed.__new__(feed.RecorderFeed)
    stream.path, stream.listener, stream.next_accept = None, None, math.inf
    stream.peer, stream.batch = Peer(*outcomes), []
    return stream


def feedback(n, start=0):
    return [(float(start + i), 0x2A5 + (start + i) % 4, bytes([(start + i) & 255])*8) for i in range(n)]


def encoded(events):
    return [feed.HEADER.pack(stamp, kind) + payload for stamp, kind, payload in events]


class CongestionTests(unittest.TestCase):
    def test_transient_failure_keeps_ordered_tail_for_next_cycle(self):
        for error in (BlockingIOError(errno.EAGAIN, 'full'), OSError(errno.ENOBUFS, 'no buffers')):
            stream = subscribed(None, None, error)
            peer, first = stream.peer, feedback(5)
            stream.batch.extend(first)
            stream.flush()
            self.assertIs(stream.peer, peer)
            self.assertEqual(stream.congested, 1)
            self.assertEqual(stream.batch, first[2:])
            # New frames queue behind the retained tail, never ahead of it.
            later = feedback(3, start=5)
            stream.batch.extend(later)
            stream.flush()
            self.assertEqual(stream.batch, [])
            self.assertEqual(peer.packets, encoded(first + later))
            self.assertFalse(peer.closed)

    def test_retried_command_is_identical_and_converted_once(self):
        stream = subscribed(BlockingIOError(errno.EAGAIN, 'full'))
        peer = stream.peer
        stream.batch.extend([(1.5, None, POSITION[:-1]), (2.5, None, MIT), (3.5, None, POSITION)])
        stream.flush()
        # The incomplete target is dropped, the MIT target kept as bytes.
        mit = b''.join(bytes.fromhex(data) for _, data in MIT)
        self.assertEqual(stream.batch[0], (2.5, 0x15A, mit))
        stream.flush()
        position = b''.join(bytes.fromhex(data) for _, data in POSITION)
        self.assertEqual(peer.packets, [feed.HEADER.pack(2.5, 0x15A) + mit,
                                        feed.HEADER.pack(3.5, 0x155) + position])
        self.assertEqual([feed.decode_packet(p)[0] for p in peer.packets], [2.5, 3.5])

    def test_reader_gone_or_short_send_disconnects(self):
        for outcome in (BrokenPipeError(errno.EPIPE, 'pipe'), ConnectionResetError(errno.ECONNRESET, 'reset'),
                        OSError(errno.ENOTCONN, 'gone'), 3, ValueError('bad')):
            stream = subscribed(None, outcome)
            peer = stream.peer
            stream.batch.extend(feedback(4))
            stream.flush()
            self.assertIsNone(stream.peer)
            self.assertIsNone(stream.batch)
            self.assertTrue(peer.closed)
            self.assertEqual(stream.congested, 0)

    def test_backlog_cap_disconnects_instead_of_losing_data(self):
        stream = subscribed(*[BlockingIOError(errno.EAGAIN, 'full')] * 64)
        peer, cycles = stream.peer, 0
        while stream.peer is not None:
            self.assertLess(cycles, 64)
            stream.batch.extend(feedback(192, start=cycles * 192))
            stream.flush()
            cycles += 1
        self.assertEqual(cycles, feed.MAX_PENDING // 192 + 1)
        self.assertTrue(peer.closed)
        self.assertEqual(peer.packets, [])

    def test_one_flush_is_bounded_and_the_backlog_drains(self):
        stream = subscribed()
        events = feedback(feed.MAX_FLUSH + 100)
        stream.batch.extend(events)
        stream.flush()
        self.assertEqual(len(stream.peer.packets), feed.MAX_FLUSH)
        self.assertEqual(stream.batch, events[feed.MAX_FLUSH:])
        stream.flush()
        self.assertEqual(stream.peer.packets, encoded(events))
        self.assertEqual(stream.batch, [])


class DispatchTests(unittest.TestCase):
    def test_decode_rejects_invalid_kinds_timestamps_and_sizes(self):
        for packet in (b'', b'x', feed.HEADER.pack(1., 0x151) + bytes(8),
                       feed.HEADER.pack(1., 0x155) + bytes(24), feed.HEADER.pack(1., 0x15A) + bytes(57),
                       feed.HEADER.pack(-1., 0x2A6) + bytes(8), feed.HEADER.pack(math.nan, 0x2A6) + bytes(8)):
            with self.assertRaises(ValueError):
                feed.decode_packet(packet)

    def dispatch(self, subscribe=True, record_errors=(), fail_tx=False):
        # Run one complete authenticated endpoint cycle with deterministic
        # timestamps, including a mode refresh, an incomplete target and a skip.
        state = node.GuardState(node.mp.get_context('spawn'))
        route = dict(connection_profile='wifi', interface='test', local_ip='127.0.0.1')
        key, client = b'local test', ('127.0.0.1', 1234)
        events = []
        def packet(n, kind='CMD', **extra):
            msg = dict(client='client', boot='session', seq=n, type=kind, request=n, operation='op',
                       sent=100., offset=0., uncertainty=.001, follow=True, frames=POSITION)
            msg.update(extra)
            return node.encode(msg, key), client, route
        requests = [packet(1, 'HELLO'), packet(2, 'CLAIM'), packet(3, refresh_follow_mode=True),
                    packet(4, frames=MIT, refresh_follow_mode='mit'),
                    packet(5, frames=POSITION[:-1]), packet(6, follow=False),
                    packet(7, frames=[(0x151, node.MIT_MODE_FRAME[1].hex())]),
                    packet(8, sent=99.8), packet(9), BlockingIOError()]
        now = [100.]
        def send_can(bus, frames):
            events.append(('can', frames))
            if fail_tx and len([e for e in events if e[0] == 'can']) == 6:
                raise OSError('incomplete transmission')
            now[0] += .001
        def emit(sock, data, address, cfg):
            events.append(('udp', node.decode(data, key)))
        record_errors = list(record_errors)
        def record(data):
            events.append(('record', feed.decode_packet(data)))
            if record_errors:
                raise record_errors.pop(0)
            return len(data)
        bus, sock, ctx = Mock(), Mock(), Mock()
        ctx.Process.return_value.is_alive.return_value = False
        ancillary = [(1, 35, struct.pack('=qq', 99, 937500000))]
        feedback = [(cid, 8) for cid in range(0x2A5, 0x2A9)]
        feedback += [(0x2A1, 8), (0x2A5, 7), (0x2A6, 9), (0x800002A7, 8), (0x200002A8, 8)]
        bus.recvmsg.side_effect = [(node.CAN_FRAME.pack(cid, dlc, bytes([cid & 255])*8),
                                    ancillary, 0, None) for cid, dlc in feedback] + [BlockingIOError()]
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            cfg = dict(lock_file=tmp+'/lock', local_events_socket=tmp+'/events',
                       can_channel='can-test', control_port=123)
            stream = feed.RecorderFeed(Path(tmp)/'unused.sock')
            stack.callback(stream.close)
            stream.next_accept = math.inf
            if subscribe:
                stream.peer = Mock(send=Mock(side_effect=record))
                stream.batch = []
            stack.enter_context(patch.object(feed, 'RecorderFeed', return_value=stream))
            def mock(name, **kw):
                return stack.enter_context(patch.object(node, name, **kw))
            mock('config', return_value=cfg)
            mock('configured_gripper_limit', return_value=5000)
            mock('endpoint_profiles', return_value=[route])
            mock('assert_wired')
            mock('interface_metadata', return_value={})
            mock('can_socket', return_value=bus)
            mock('endpoint_socket', return_value=sock)
            mock('key_bytes', return_value=key)
            mock('GuardState', return_value=state)
            mock('mp').get_context.return_value = ctx
            mock('uuid').uuid4.return_value.hex = 'session'
            clock = mock('time')
            clock.monotonic.side_effect = lambda: now[0]
            clock.time.return_value = 100.
            signals = mock('signal')
            def ready(*args):
                signals.signal.call_args.args[1]()
                return [bus, sock], [], []
            mock('select').select.side_effect = ready
            mock('receive_endpoint', side_effect=requests)
            mock('udp_send', side_effect=emit)
            mock('send_can', side_effect=send_can)
            mock('damping_stop', side_effect=lambda bus: events.append(('stop', None)))
            stack.enter_context(patch('builtins.print'))
            node.main()
        return events

    def test_only_valid_feedback_and_applied_complete_targets_after_ack(self):
        events = self.dispatch(fail_tx=True)
        acks = {m['request']: m for kind, m in events if kind == 'udp' and m['type'] == 'ACK'}
        self.assertEqual(acks[8]['retry'], 'stale_skip')
        self.assertFalse(acks[9]['ok'])
        records = [packet for kind, packet in events if kind == 'record']
        expected = [(99.9375, cid, bytes([cid & 255])*8) for cid in range(0x2A5, 0x2A9)]
        for request, batch in ((3, POSITION), (4, MIT)):
            expected.append((acks[request]['sent'], batch[0][0],
                             b''.join(bytes.fromhex(data) for _, data in batch)))
        self.assertEqual(records, expected)
        self.assertGreater(events.index(('record', records[0])), events.index(('udp', acks[9])))

    def test_no_subscriber_and_backpressure_leave_control_identical(self):
        baseline = self.dispatch(subscribe=False)
        self.assertFalse(any(e[0] == 'record' for e in baseline))
        delivered = [e for e in self.dispatch() if e[0] == 'record']
        self.assertEqual(len(delivered), 7)
        # The harness runs one endpoint cycle. A refused first packet stays
        # queued (retry: CongestionTests) or ends the subscription. Either
        # way control traffic and CAN writes stay identical.
        for error in (BlockingIOError(errno.EAGAIN, 'full'), OSError(errno.ENOBUFS, 'no buffers'),
                      BrokenPipeError(errno.EPIPE, 'pipe')):
            events = self.dispatch(record_errors=(error,))
            self.assertEqual([e for e in events if e[0] != 'record'], baseline)
            self.assertEqual([e for e in events if e[0] == 'record'], delivered[:1])

if __name__ == '__main__':
    unittest.main()
