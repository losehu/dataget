"""Exercise the real preview loop and both workers without cameras, storage or sockets."""
import hmac
import io
import json
import queue
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

try:
    from PIL import Image
except ImportError:
    Image = None
from local_capture import LocalCameras

with patch.dict(sys.modules, {'local_recorder': Mock()}):
    import preview_service as preview


KEY, NONCE = b'k' * 32, b'n' * 32
NAMES = ('cam0', 'cam1', 'cam2')
CFG = dict(width=1280, height=720, fps=30,
           cameras=[dict(name=n, serial=n, pixel_format='MJPG') for n in NAMES])


@unittest.skipIf(Image is None, 'requires Pillow')
class PreviewIsolation(unittest.TestCase):
    def setUp(self):
        image = io.BytesIO()
        Image.new('RGB', (1280, 720), 'blue').save(image, 'JPEG')
        self.jpeg = image.getvalue()
        self.cameras = object.__new__(LocalCameras)
        self.cameras.lock = threading.Lock()
        self.cameras.buffers = {name: [] for name in NAMES}
        self.cameras.errors = {}
        self.cameras.close = Mock()
        self.recorder, self.conn = Mock(), Mock()
        self.commands = queue.Queue()
        self.conn.recv.side_effect = lambda size: self.commands.get(timeout=2)
        self.conn.shutdown.side_effect = lambda how: self.commands.put(b'')
        self.shutdown = threading.Event()
        self.originals = []

    def feed(self, number, cam1=None):
        now = time.monotonic()
        with self.cameras.lock:
            for name in NAMES:
                frame = dict(t=now, arrival_t=now, number=number, clock_valid=True, flags=0x2000,
                             width=1280, height=720, capture_pixel_format='MJPG',
                             jpeg=cam1 if name == 'cam1' and cam1 is not None else self.jpeg)
                self.cameras.buffers[name].append(frame)
                self.originals.append((frame, dict(frame)))

    def stream(self, health=None):
        timeout = threading.Timer(2, self.shutdown.set)
        timeout.start()
        self.addCleanup(timeout.cancel)
        with patch.object(preview, 'LocalCameras', return_value=self.cameras), \
                patch.object(preview, 'LocalRecorder', return_value=self.recorder), \
                patch.object(preview, 'local_event', side_effect=health):
            preview.stream(self.conn, self.shutdown, KEY, NONCE, 'usb_rndis',
                           preview.PREVIEW_RATES['usb_rndis'], CFG)

    def test_slow_report_does_not_delay_capture_health(self):
        blocked, release = threading.Event(), threading.Event()
        seen = []
        def disk():
            blocked.set()
            release.wait(1)
            return dict(done=True)
        def publish(status):
            if blocked.is_set() and not release.is_set() and status['cameras']:
                seen.append(status)
                self.feed(len(seen)+1)
                if len(seen) == 10:
                    release.set()
                    self.shutdown.set()
        self.feed(1)
        self.conn.send.side_effect = len
        self.recorder.status.side_effect = disk
        self.stream(publish)
        self.assertEqual(len(seen), 10)
        self.assertGreater(seen[-1]['t'] - seen[0]['t'], .2)
        self.assertTrue(all(s['record'] is None for s in seen))

    def test_bad_dht_skips_one_view_and_keeps_workers_alive(self):
        # Keep the JPEG markers, segment lengths and resolution intact.
        index = self.jpeg.index(b'\xff\xc4') + 4
        self.feed(1, self.jpeg[:index] + b'\xf0' + self.jpeg[index+1:])
        sent = []
        healthy = threading.Event()

        def publish(status):
            if (not status['error'] and self.recorder.command.called
                    and all(status['cameras'][name]['number'] == 2 for name in NAMES)):
                healthy.set()

        def send(packet):
            size = int.from_bytes(packet[:4], 'big')
            header = json.loads(bytes(packet[4:4+size]))
            self.assertEqual(hmac.digest(KEY, packet[4:-32], 'sha256'), bytes(packet[-32:]))
            sent.append((header['name'], header['number']))
            if sent[-1] == ('cam2', 1):
                self.feed(2)
                body = b'{"type":"SAMPLES","samples":[]}'
                signature = hmac.digest(KEY, b'video-command'+NONCE+body, 'sha256')
                for block in (len(body).to_bytes(4, 'big'), body, signature):
                    self.commands.put(block)
            elif sent[-1] == ('cam2', 2):
                self.assertTrue(healthy.wait(1))
                self.shutdown.set()
            return len(packet)

        self.conn.send.side_effect = send
        self.stream(publish)
        self.assertEqual(sent, [('cam0', 1), ('cam2', 1), ('cam0', 2), ('cam1', 2), ('cam2', 2)])
        self.recorder.command.assert_called_once_with(dict(type='SAMPLES', samples=[]))
        self.recorder.fail.assert_not_called()
        for frame, original in self.originals:
            self.assertEqual(frame, original)

    def test_send_error_still_closes_stream(self):
        self.feed(1)
        self.conn.send.side_effect = OSError('send failed')
        with self.assertRaisesRegex(OSError, 'send failed'):
            self.stream()
        self.conn.close.assert_called_once()
        self.cameras.close.assert_called_once()
        self.recorder.close.assert_called_once()

    def test_capture_error_still_closes_stream(self):
        self.cameras.errors['cam1'] = 'capture ended'
        with self.assertRaisesRegex(RuntimeError, 'capture ended'):
            self.stream()
        self.conn.send.assert_not_called()
        self.conn.close.assert_called_once()
        self.cameras.close.assert_called_once()
        self.recorder.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
