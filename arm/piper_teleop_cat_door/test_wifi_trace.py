"""Metadata-only diagnostics with temporary storage and loopback sockets."""
import errno
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

import wifi_trace as wt


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux UDP ancillary data and tmpfs')
class WiFiTraceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(self.sock.close)
        self.sock.bind(('127.0.0.1', 0))
        self.sock.settimeout(1)

    def trace(self, role='host'):
        t = wt.Trace(self.sock, role, directory=self.folder, capacity=4)
        self.addCleanup(t.close)
        return t

    def read(self, name='host.bin'):
        return list(wt.read_trace(self.folder / name))

    def test_rx_preserves_routing_and_only_saves_metadata(self):
        self.sock.setsockopt(socket.IPPROTO_IP, 8, 1)  # IP_PKTINFO
        t = self.trace()
        t.pair('private-client-id', 'private-boot-id')
        secret = b'never include the control payload'
        self.sock.sendto(secret, self.sock.getsockname())
        data, ancillary, flags, peer = t.recvmsg(1024, 128)
        self.assertEqual((data, peer), (secret, self.sock.getsockname()))
        self.assertFalse(flags & socket.MSG_CTRUNC)
        self.assertTrue(any(l == socket.IPPROTO_IP and k == 8 for l,k,_ in ancillary))
        t.write(1, dict(type='ACK', seq=302, secret=secret))
        row, = self.read()
        self.assertEqual((row['seq'], row['size'], row['drops']), (302, len(secret), 0))
        self.assertGreater(row['kernel_ns'], 0)
        self.assertLessEqual(row['kernel_ns'], row['wall_ns'])
        self.assertNotEqual(row['session'], 0)
        data = (self.folder/'host.bin').read_bytes()
        for value in (secret, b'private-client-id', b'private-boot-id'):
            self.assertNotIn(value, data)

    def test_wrap_error_and_rotation(self):
        t = self.trace()
        t.pair('first', 'board')
        for seq in range(5):
            t.write(0, dict(type='PING', seq=seq), 142)
        t.write(0, dict(type='TARGET', seq=5), 566, errno.EAGAIN)
        t.write(2, 'CONTROL_END')
        r = self.read()
        self.assertEqual([x['n'] for x in r], [4, 5, 6, 7])
        self.assertEqual(r[-2]['result'], errno.EAGAIN)
        self.assertGreaterEqual(r[-2]['outq_bytes'], 0)
        self.assertEqual(r[-1]['direction'], 'event')
        t.close()
        t.write(2, 'TRIP')
        t2 = self.trace()
        t2.pair('second', 'board')
        t2.write(1, result=-1)
        self.assertNotEqual(self.read()[0]['session'], r[-1]['session'])
        self.assertEqual(self.read('host.previous.bin'), r)
        self.assertEqual((self.folder/'host.bin').stat().st_mode & 0o777, 0o600)

    def test_fails_open_only_for_diagnostics(self):
        with patch.object(wt, '_allocate', side_effect=OSError(errno.ENOSPC, 'full')) as alloc:
            self.assertIsNone(wt.attach(self.sock, 'host', False))
            alloc.assert_not_called()
            with patch('builtins.print', side_effect=BrokenPipeError):
                self.assertIsNone(wt.attach(self.sock, 'host', True))
        self.sock.sendto(b'test', self.sock.getsockname())
        self.assertEqual(self.sock.recv(1024), b'test')

    def test_shared_session_missing_ioctl_and_corrupt_record(self):
        h, c = self.trace(), self.trace('cat')
        for t in (h,c):
            t.pair('same', 'boot')
            with patch.object(wt.fcntl, 'ioctl', side_effect=OSError()):
                t.write(0, dict(type='FRAMES', seq=100))
        self.assertEqual(self.read()[0]['session'], self.read('cat.bin')[0]['session'])
        self.assertEqual(self.read()[0]['outq_bytes'], -1)
        h.buf[wt.HEADER.size+wt.ROW.size-8] = 3
        self.assertEqual(self.read(), [])

    def test_insecure_directory_is_refused(self):
        os.chmod(self.folder, 0o755)
        with self.assertRaises(PermissionError):
            self.trace()
