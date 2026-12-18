"""All datagrams stay in process memory. No drivers or network access required."""
import io
import json
import queue
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
import socket
import struct
import time

if __package__:
    from . import wifi_link_probe as probe
else:
    import wifi_link_probe as probe


def config(role):
    return SimpleNamespace(role=role, token=b'a'*16, seconds=3, preview=True)


class Pipe:
    def __init__(self, role):
        self.role = role
        self.inbox = queue.Queue()
        self.priority = None
        self.held = None
        self.current = None
        self.sent = []

    def setsockopt(self, level, key, value):
        assert level == socket.IPPROTO_IP and key == socket.IP_TOS
        self.priority = value

    def send(self, packet):
        kind, seq, _ = probe.decode(packet, config(self.peer.role))
        self.sent.append((kind, seq, self.priority, len(packet)))
        # Lose two adjacent high-priority messages. Reverse a pair in the
        # opposite direction, and repeat one thumbnail.
        record = (packet, time.time_ns())
        if self.role == 'host' and kind > probe.END and seq in (12, 13):
            return len(packet)
        if self.role == 'cat' and kind > probe.END and kind != probe.IMAGE and seq == 20:
            self.held = record
            return len(packet)
        self.peer.inbox.put(record)
        if kind == probe.IMAGE and seq == 1:
            self.peer.inbox.put(record)
        if self.held and kind != probe.IMAGE:
            self.peer.inbox.put(self.held)
            self.held = None
        return len(packet)

    def recvmsg(self, size, ancillary):
        if self.current is not None:
            packet, now = self.current
            self.current = None
        else:
            try:
                packet, now = self.inbox.get_nowait()
            except queue.Empty:
                raise BlockingIOError
        stamp = struct.pack('=qq', *divmod(now, 10**9))
        return packet, [(socket.SOL_SOCKET, probe.SO_TIMESTAMPNS, stamp)], 0, None


def wait(read, write, errors, timeout):
    sock, = read
    try:
        sock.current = sock.inbox.get(timeout=timeout)
    except queue.Empty:
        return [], [], []
    return [sock], [], []


class LinkProbeTests(unittest.TestCase):
    def test_stats_use_successful_sequence_numbers_and_tail_count(self):
        track = probe.Track()
        for seq in (1, 3, 2, 6, 6):
            track.accept(seq, 3000, 10)
        self.assertFalse(track.report(None)['exact_total'])
        result = track.report(9)
        self.assertEqual((result['received'], result['lost'], result['max_consecutive_lost']), (4, 5, 3))
        self.assertEqual((result['reordered'], result['duplicates']), (1, 1))
        self.assertEqual(result['rx_gap_ms']['n'], 3)
        self.assertEqual(result['advancing_gap_ms']['n'], 2)

    def test_old_packet_cannot_hide_a_stall(self):
        track = probe.Track()
        for seq, ms in [(3, 0), (2, 70), (4, 130)]:
            track.accept(seq, ms * 10**6, 0)
        result = track.report(4)
        self.assertEqual(result['rx_gap_ms']['over120'], 0)
        self.assertEqual(result['advancing_gap_ms']['over120'], 1)

    def test_percentiles_and_strict_thresholds(self):
        values = probe.metrics(i*10**6 for i in (120, 1, 121, 60, 132))
        self.assertEqual(values['p50'], 120)
        self.assertEqual(values['p999'], 132)
        self.assertEqual(values['over60'], 3)
        self.assertEqual(values['over120'], 2)
        self.assertIsNone(probe.metrics([])['max'])

    def test_kernel_timing_excludes_receiver_delay(self):
        track = probe.Track()
        track.accept(1, 0, 0)
        track.accept(2, 150000000, 148000000)
        data = track.report(2)
        self.assertEqual(data['rx_gap_ms']['max'], 150.)
        self.assertEqual(data['kernel_gap_ms']['max'], 2.)
        self.assertEqual(data['kernel_to_user_ms']['max'], 148.)
        self.assertIsNone(probe.kernel_lag([], 1))
        self.assertIsNone(probe.kernel_lag([(socket.SOL_SOCKET, probe.SO_TIMESTAMPNS,
                                            struct.pack('=qq', 8, 0))], 2))

    def test_strict_envelope(self):
        host = config('host')
        cat = config('cat')
        frame = probe.HEADER.pack(probe.MAGIC, host.token, host.seconds, True,
                                  probe.SAMPLE, 9, 0).ljust(probe.SIZES[probe.SAMPLE], b'\0')
        self.assertEqual(probe.decode(frame, cat), (probe.SAMPLE, 9, 0))
        self.assertIsNone(probe.decode(frame, host))
        for bad in (frame[:8], frame[:-1], frame+b'9', b'?' + frame[1:]):
            self.assertIsNone(probe.decode(bad, cat))
        cat.token = b'b'*16
        self.assertIsNone(probe.decode(frame, cat))

    def test_no_peer_bounded_and_fixed_endpoints(self):
        args = ['probe', '--role', 'cat', '--seconds', '3', '--token', '34'*16]
        output = io.StringIO()
        with patch('sys.argv', args), patch('sys.stdout', output), \
                patch.object(probe.socket, 'socket') as make, \
                patch.object(probe.time, 'monotonic', side_effect=[10.,31.]):
            self.assertEqual(probe.main(), 1)
        sock = make.return_value.__enter__.return_value
        sock.bind.assert_called_once_with(('192.168.57.2', 46431))
        sock.connect.assert_called_once_with(('192.168.57.1', 46430))
        self.assertFalse(json.loads(output.getvalue())['complete'])

    def test_split_priority(self):
        self.pair_over_memory_inboxes(True)

    def test_pair_over_memory_inboxes(self):
        self.pair_over_memory_inboxes(False)

    def pair_over_memory_inboxes(self, split):
        def settings(role):
            args = config(role)
            args.split_priority = split
            return args
        host, cat = Pipe('host'), Pipe('cat')
        host.peer, cat.peer = cat, host
        with patch.object(probe.select, 'select', wait), ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(probe.run, settings('cat'), cat)
            b = pool.submit(probe.run, settings('host'), host)
            board, arm = a.result(timeout=12), b.result(timeout=12)
        for result in (board, arm):
            self.assertTrue(result['complete'])
            self.assertTrue(result['rx']['exact_total'])
            self.assertGreater(result['rtt_ms']['n'], 20)
            self.assertFalse(result['socket_errors'])
        self.assertEqual(board['tx'], arm['rx']['sent'])
        self.assertEqual(arm['tx'], board['rx']['sent'])
        self.assertEqual(board['rx']['max_consecutive_lost'], 2)
        self.assertEqual(board['rx']['lost'], 2)
        self.assertEqual(arm['rx']['lost'], 0)
        self.assertEqual(arm['rx']['reordered'], 1)
        self.assertEqual(arm['preview_rx']['duplicates'], 1)
        self.assertEqual(arm['preview_rx']['lost'], 0)
        self.assertGreater(arm['preview_rx']['received'], 200)
        for peer in (host, cat):
            for kind, _, priority, length in peer.sent:
                expected = 0x20 if kind == probe.IMAGE else 0xb8
                if split and (peer is host or kind == probe.ACK):
                    expected = 0xc0
                self.assertEqual(priority, expected)
                self.assertEqual(length, probe.SIZES[kind])


if __name__ == '__main__':
    unittest.main()
