"""Local recorder tap tests. No network interfaces, CAN hardware or motors."""
from contextlib import ExitStack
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

    def test_slow_reader_disconnects_without_retry(self):
        client = self.connect()
        self.server.peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        for _ in range(64):
            self.server.batch.extend([(1., 0x2A6, bytes(8))] * 128)
            self.server.flush()
            if self.server.peer is None:
                break
        self.assertIsNone(self.server.peer)
        self.assertIsNone(self.server.batch)
        while client.recv(128):
            pass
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


class DispatchTests(unittest.TestCase):
    def test_decode_rejects_invalid_kinds_timestamps_and_sizes(self):
        for packet in (b'', b'x', feed.HEADER.pack(1., 0x151) + bytes(8),
                       feed.HEADER.pack(1., 0x155) + bytes(24), feed.HEADER.pack(1., 0x15A) + bytes(57),
                       feed.HEADER.pack(-1., 0x2A6) + bytes(8), feed.HEADER.pack(math.nan, 0x2A6) + bytes(8)):
            with self.assertRaises(ValueError):
                feed.decode_packet(packet)

    def dispatch(self, subscribe=True, overflow=False, fail_tx=False):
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
        def record(data):
            events.append(('record', feed.decode_packet(data)))
            if overflow:
                raise BlockingIOError()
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
        for overflow in (False, True):
            events = self.dispatch(overflow=overflow)
            self.assertEqual([e for e in events if e[0] != 'record'], baseline)
            self.assertEqual(sum(e[0] == 'record' for e in events), 1 if overflow else 7)


if __name__ == '__main__':
    unittest.main()
