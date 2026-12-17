"""Camera-specific failures using mock camera processes and transport only."""
import hmac
import io
import json
import queue
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

import local_capture as capture
import wired_video_node as video
with patch.dict(sys.modules, {'local_recorder': Mock()}):
    import preview_service as preview


KEY, NONCE = b'k'*32, b'n'*32
CAM = dict(name='cam1', role='top_left', identity_method='uvc_port', usb_path='8-1.3',
           usb_vid='1bcf', usb_pid='2d50', serial='dcxin-8-1.3', factory_serial='dcxin-8-1.3',
           pixel_format='MJPG')
CFG = dict(width=1280, height=720, fps=30, cameras=[CAM])
LABEL = '左上相机（cam1，USB 8-1.3）'


class CameraErrorTests(unittest.TestCase):
    def setUp(self):
        self.shutdown = threading.Event()
        self.conn = Mock()
        self.eof = queue.Queue()
        self.conn.recv.side_effect = lambda size: self.eof.get(timeout=2)
        self.conn.shutdown.side_effect = lambda how: self.eof.put(b'')
        self.recorder = Mock()
        self.process = Mock(stdout=io.BytesIO())
        self.process.poll.return_value = 1
        self.device = self.mock(video, 'camera_device', return_value='/dev/video6')
        self.mock(capture, 'usb_status', return_value=dict(usb_path='8-1.3'))
        self.mock(capture.subprocess, 'Popen', return_value=self.process)
        self.mock(preview, 'LocalRecorder', return_value=self.recorder)
        self.publish = self.mock(preview, 'local_event')

    def mock(self, obj, name, **kwargs):
        stub = patch.object(obj, name, **kwargs)
        self.addCleanup(stub.stop)
        return stub.start()

    def stream(self):
        timeout = threading.Timer(2, self.shutdown.set)
        timeout.start()
        try:
            preview.stream(self.conn, self.shutdown, KEY, NONCE, 'wifi', None, CFG)
        finally:
            timeout.cancel()

    def error_header(self):
        self.conn.setblocking.assert_called_once_with(False)
        self.conn.sendall.assert_called_once()
        packet, = self.conn.sendall.call_args.args
        size = int.from_bytes(packet[:4], 'big')
        self.assertLessEqual(size, 4096)
        self.assertEqual(len(packet), size + 36)
        body = packet[4:-32]
        self.assertEqual(hmac.digest(KEY, body, 'sha256'), packet[-32:])
        return json.loads(body)['error']

    def test_startup_missing_port_uses_negotiated_view(self):
        self.device.side_effect = FileNotFoundError(2, 'missing', '/sys/bus/usb/devices/8-1.3')
        with self.assertRaisesRegex(capture.CameraFailure, LABEL):
            self.stream()
        self.assertEqual(self.error_header(), LABEL+'未识别，请检查相机连接')
        self.conn.send.assert_not_called()

    def test_eof_is_not_a_usb_diagnosis(self):
        with self.assertRaisesRegex(capture.CameraFailure, '采集进程已退出'):
            self.stream()
        self.assertEqual(self.error_header(), LABEL+'采集进程已退出')
        self.assertEqual(self.publish.call_args.args[0]['error'], LABEL+'采集进程已退出')
        self.conn.close.assert_called_once()
        self.recorder.close.assert_called_once()

    def test_shutdown_does_not_write_diagnostics(self):
        self.device.side_effect = TimeoutError()
        self.shutdown.set()
        with self.assertRaisesRegex(capture.CameraFailure, LABEL+'等待相机响应超时'):
            self.stream()
        self.conn.sendall.assert_not_called()

    def test_invalid_capture_and_unwritable_viewer_preserve_local_failure(self):
        self.process.stdout = io.BytesIO(b'bad header\n')
        self.conn.sendall.side_effect = BlockingIOError()
        with self.assertRaisesRegex(capture.CameraFailure, LABEL+'采集数据格式异常'):
            self.stream()
        self.assertEqual(self.error_header(), LABEL+'采集数据格式异常')
        self.recorder.close.assert_called_once()

    def test_temporary_errors_have_detail_but_keep_legacy_status_and_socket(self):
        cameras = object.__new__(capture.LocalCameras)
        cameras.labels = {'cam1': LABEL}
        cameras.errors = {}
        cameras.lock = threading.Lock()
        cameras.buffers = {'cam1': []}
        cameras.close = Mock()
        for items, expected in [([], '尚未收到首帧'),
                ([dict(arrival_t=time.monotonic()-1, clock_valid=True)], '超过 200 毫秒未更新'),
                ([dict(arrival_t=time.monotonic(), clock_valid=False)], '图像时间戳异常')]:
            cameras.buffers['cam1'] = items
            with self.assertRaises(capture.CameraNotReady) as caught:
                cameras.latest()
            self.assertEqual(caught.exception.camera_detail, LABEL+expected)
        cameras.buffers['cam1'] = []
        self.mock(preview, 'LocalCameras', return_value=cameras)
        def received(event):
            if event.get('camera_detail'):
                self.shutdown.set()
        self.publish.side_effect = received
        self.stream()
        status = self.publish.call_args_list[0].args[0]
        self.assertEqual(status['error'], 'LubanCat 本地相机尚未就绪或采集超时')
        self.assertEqual(status['camera_detail'], LABEL+'尚未收到首帧')
        self.conn.sendall.assert_not_called()

    def test_no_error_packet_after_partial_preview(self):
        cameras = self.mock(preview, 'LocalCameras').return_value
        frame = dict(number=1, flags=0, t=1., width=1280, height=720, capture_pixel_format='MJPG')
        self.mock(preview, 'synchronized_preview_set', return_value=[frame])
        self.mock(preview, 'preview_image', return_value=(b'jpeg', 480, 270, 75))
        self.conn.send.side_effect = [3, OSError('preview interrupted')]
        with self.assertRaisesRegex(OSError, 'preview interrupted'):
            self.stream()
        self.conn.sendall.assert_not_called()
        cameras.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
