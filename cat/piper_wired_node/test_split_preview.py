"""Exercise the board's detachable preview channel without cameras or a network."""
import hmac
import io
import json
import socket
import sys
import threading
import unittest
from unittest.mock import MagicMock, Mock, call, patch

from camera_modes import mode_request
with patch.dict(sys.modules, {'local_recorder': Mock()}):
    import preview_service as preview


KEY = b'K' * 32
NONCE = b'PIPER2PV' + b'N' * 24
CHALLENGE = b'P' * 32
CFG = dict(width=1280, height=720, fps=30, cameras=[dict(name='cam0', serial='camera')])


def digest(body):
    return hmac.digest(KEY, body, 'sha256')


class SplitProtocol(unittest.TestCase):
    def test_choice_bound_to_authenticated_handshake(self):
        server = Mock()
        profiles = [dict(local_ip='cat', peer_ip='arm', connection_profile='wifi')]
        for domain, listener in [(b'video-auth', None), (b'video-split-v1', (server, 'cat', 'arm'))]:
            conn = Mock()
            conn.getsockname.return_value = ('cat', 45441)
            data = digest(domain + NONCE) + mode_request(CFG, KEY, NONCE)
            conn.recv.side_effect = io.BytesIO(data).read
            with self.subTest(domain=domain), patch.object(preview, 'ROOT') as root, \
                    patch.object(preview, 'assert_wired'), patch.object(preview, 'camera_memory'), \
                    patch.object(preview.secrets, 'token_bytes', return_value=NONCE[8:]), \
                    patch.object(preview, 'stream') as stream:
                (root/'config.json').read_text.return_value = json.dumps(CFG)
                preview.session(conn, ('arm', 1234), profiles, KEY, threading.Event(), server=server)
                conn.sendall.assert_called_once_with(NONCE)
                self.assertEqual(stream.call_args.kwargs['listener'], listener)
                self.assertEqual(stream.call_args.args[-1], CFG)

    def test_authentication_is_fresh_and_bound_to_record_session(self):
        conn = Mock()
        proof = digest(b'preview-auth-v1' + NONCE + CHALLENGE)
        with patch.object(preview.secrets, 'token_bytes', return_value=CHALLENGE):
            conn.recv.side_effect = [proof[:5], proof[5:]]
            self.assertEqual(preview.preview_auth(conn, KEY, NONCE),
                             digest(b'preview-key-v1' + NONCE + CHALLENGE))
            conn.sendall.assert_called_once_with(CHALLENGE)
            for bad in (digest(b'video-auth' + CHALLENGE),
                        digest(b'preview-auth-v1' + NONCE + b'X' * 32),
                        digest(b'preview-auth-v1' + b'Y' * 32 + CHALLENGE)):
                conn.recv.side_effect = [bad]
                with self.assertRaisesRegex(ValueError, 'authentication'):
                    preview.preview_auth(conn, KEY, NONCE)

    def test_slow_partial_authentication_has_fixed_deadline(self):
        conn = Mock()
        conn.recv.return_value = b'x'
        with patch.object(preview, 'time') as clock:
            clock.monotonic.side_effect = [1., 1.25, 1.6, 1.81]
            with self.assertRaises(TimeoutError):
                preview.preview_auth(conn, KEY, NONCE)
        self.assertEqual(conn.recv.call_count, 2)

    def test_listener_rejects_wrong_route_and_survives_send_failure(self):
        stopped, shutdown = threading.Event(), threading.Event()
        server = Mock()
        peers = [MagicMock() for _ in range(4)]
        for conn in peers:
            conn.getsockname.return_value = ('cat', 45441)
        peers[0].getsockname.return_value = ('other', 45441)
        server.accept.side_effect = [(peers[0], ('arm', 1)), (peers[1], ('other', 2)),
                                     (peers[2], ('arm', 3)), (peers[3], ('arm', 4))]
        timer = threading.Timer(2, shutdown.set)
        timer.start()
        self.addCleanup(timer.cancel)

        def send(conn, *args, **kwargs):
            if conn is peers[2]:
                raise BrokenPipeError('slow receiver')
            shutdown.set()

        with patch.object(preview.select, 'select', return_value=([server], [], [])), \
                patch.object(preview, 'preview_auth', return_value=b'key') as auth, \
                patch.object(preview, 'preview_loop', side_effect=send) as stream, \
                patch('builtins.print'):
            preview.preview_listener((server, 'cat', 'arm'), KEY, NONCE, Mock(), CFG,
                                     'wifi', 1024 * 1024, stopped, shutdown)
        self.assertFalse(stopped.is_set())
        self.assertEqual(auth.call_args_list, [call(p, KEY, NONCE) for p in peers[2:]])
        self.assertEqual(stream.call_count, 2)
        self.assertTrue(stream.call_args.kwargs['split'])
        for conn in peers:
            conn.__exit__.assert_called_once()
        peers[-1].setsockopt.assert_any_call(socket.IPPROTO_IP, socket.IP_TOS, 0x20)
        peers[-1].setsockopt.assert_any_call(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)


class SplitTransmission(unittest.TestCase):
    def test_wireless_rate_is_per_link_and_chunked(self):
        conn, stopped = Mock(), threading.Event()
        conn.send.side_effect = lambda chunk: len(chunk)
        payload = b'Q' * 10000
        with patch.object(stopped, 'wait') as pace:
            preview.send_preview(conn, payload, stopped, threading.Event(),
                                 preview.WIFI_PREVIEW_RATE, split=True)
        parts = [args[0][0] for args in conn.send.call_args_list]
        self.assertEqual(b''.join(parts), payload)
        self.assertLessEqual(max(map(len, parts)), 4096)
        self.assertAlmostEqual(sum(arg[0][0] for arg in pace.call_args_list), len(payload)/(320*1024))

    def test_split_wifi_only_throttles_preview(self):
        for profile, split, expected in [('wifi', True, 320*1024), ('wifi', False, 1024*1024),
                                         ('ethernet', True, 1024*1024), ('usb_rndis', True, 1024*1024)]:
            shutdown = threading.Event()
            frame = dict(number=1, t=1., flags=0x2000, width=1280, height=720)
            with self.subTest(profile=profile, split=split), \
                    patch.object(preview.select, 'select', return_value=([], [], [])), \
                    patch.object(preview, 'synchronized_preview_set', return_value=[frame]), \
                    patch.object(preview, 'preview_image', return_value=(b'jpeg', 480, 270, 75)), \
                    patch.object(preview, 'send_preview', side_effect=lambda *a, **kw: shutdown.set()) as send:
                preview.preview_loop(Mock(), KEY, Mock(), CFG, profile, preview.PREVIEW_RATES[profile],
                                     threading.Event(), shutdown, split=split)
                self.assertEqual(send.call_args.args[4], expected)

    def test_partial_frame_cannot_block_new_viewer_forever(self):
        conn, stopped = Mock(), threading.Event()
        conn.send.side_effect = [2, socket.timeout(), socket.timeout()]
        with patch.object(preview, 'time') as clock:
            clock.monotonic.side_effect = [1., 1., 1.4, 1.7, 2.01]
            with self.assertRaisesRegex(TimeoutError, 'stalled'):
                preview.send_preview(conn, b'abcdef', stopped, threading.Event(), split=True)
        self.assertFalse(stopped.is_set())

    def test_no_frames_releases_preview_only(self):
        stopped = threading.Event()
        with patch.object(preview.select, 'select', return_value=([], [], [])), \
                patch.object(preview, 'time') as clock, \
                patch.object(preview, 'synchronized_preview_set', return_value=None):
            clock.monotonic.side_effect = [1., 1., 1., 1., 3.6, 3.6]
            with self.assertRaisesRegex(TimeoutError, 'No fresh preview'):
                preview.preview_loop(Mock(), KEY, Mock(), CFG, 'wifi', 1024*1024,
                                     stopped, threading.Event(), split=True)
        self.assertFalse(stopped.is_set())

    def test_capture_failure_terminates_main_without_preview(self):
        conn, cameras, recorder = Mock(), Mock(), Mock()
        cameras.latest.side_effect = preview.CameraFailure('cam0 offline')
        eof = threading.Event()
        conn.recv.side_effect = lambda n: eof.wait(1) and b''
        conn.shutdown.side_effect = lambda how: eof.set()
        with patch.object(preview, 'LocalCameras', return_value=cameras), \
                patch.object(preview, 'LocalRecorder', return_value=recorder), \
                patch.object(preview, 'local_event'), \
                patch.object(preview.select, 'select', return_value=([], [], [])):
            with self.assertRaisesRegex(preview.CameraFailure, 'cam0 offline'):
                preview.stream(conn, threading.Event(), KEY, NONCE, 'wifi', 1024*1024,
                               CFG, listener=(Mock(), 'cat', 'arm'))
        frame = conn.sendall.call_args.args[0]
        self.assertEqual(frame[-32:], digest(frame[4:-32]))
        self.assertEqual(json.loads(frame[4:-32]), {'error': 'cam0 offline'})
        cameras.close.assert_called_once()
        recorder.close.assert_called_once()
        self.assertFalse(any(t.name == 'preview-only' for t in threading.enumerate()))

    def test_recording_socket_loss_is_fatal_and_report_failure_releases_cameras(self):
        conn, cameras, recorder = Mock(), Mock(), Mock()
        conn.recv.return_value = b''
        cameras.latest.return_value = {}
        recorder.close.side_effect = OSError('report write failed')
        with patch.object(preview, 'LocalCameras', return_value=cameras), \
                patch.object(preview, 'LocalRecorder', return_value=recorder), \
                patch.object(preview, 'local_event') as health, patch('builtins.print'):
            with self.assertRaisesRegex(OSError, 'report write failed'):
                preview.stream(conn, threading.Event(), KEY, NONCE, 'wifi', 1024*1024,
                               CFG, listener=(Mock(), 'cat', 'arm'))
        self.assertIsInstance(recorder.fail.call_args.args[0], EOFError)
        cameras.close.assert_called_once()
        self.assertEqual(health.call_args.args[0]['cameras'], {})


if __name__ == '__main__':
    unittest.main()
