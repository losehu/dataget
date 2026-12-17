"""No hardware access. Verify the same protocol and role metadata on ARM and Cat."""
import importlib.util
import hmac
import io
import json
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
CAT = HERE.parent.parent / 'cat' / 'piper_wired_node'


def load(folder, name):
    spec = importlib.util.spec_from_file_location(folder.name + '_' + name, folder / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def camera(index):
    port = '2-1.' + str(index + 1)
    return dict(name='cam%d' % index, serial='dcxin-' + port, factory_serial='dcxin-' + port,
                identity_method='uvc_port', pixel_format='MJPG', usb_vid='1bcf', usb_pid='2d50',
                usb_path=port, role=('wrist', 'top_left', 'top_right')[index])


class MjpegTests(unittest.TestCase):
    def setUp(self):
        self.arm = load(HERE, 'camera_modes')
        self.cat = load(CAT, 'camera_modes')
        self.native = dict(cameras=[camera(0), camera(2)], fps=30, width=1280, height=720)
        self.legacy = dict(self.native, cameras=[dict(name='cam0', serial='old')])

    def exchange(self, source, target):
        key, nonce = b'k' * 32, b'n' * 32
        packet = self.arm.mode_request(source, key, nonce)
        self.assertEqual(int.from_bytes(packet[:4], 'big'), len(packet) - 36)
        return self.cat.verify_mode(packet[4:-32], packet[-32:], key, nonce, target)

    def test_native_modes_and_legacy_boundaries(self):
        for cfg, modes in [(self.native, [(1280, 720), (1920, 1080), (1920, 1200)]),
                           (self.legacy, [(640, 480), (1280, 720)])]:
            supported = self.arm.modes_for(cfg)
            self.assertEqual([(m['width'], m['height']) for m in supported.values()], modes)
            for w, h in modes:
                self.assertEqual(self.exchange(dict(cfg, width=w, height=h), cfg),
                                 dict(width=w, height=h, fps=30))
        with self.assertRaises(ValueError):
            self.exchange(dict(self.native, width=640, height=480), self.native)
        with self.assertRaises(ValueError):
            self.exchange(dict(self.legacy, width=1920, height=1200), self.legacy)
        with self.assertRaises(ValueError):
            self.exchange(self.native, self.legacy)
        with self.assertRaises(ValueError):
            self.exchange(self.legacy, self.native)
        with self.assertRaises(ValueError):
            self.exchange(dict(self.native, fps=120), self.native)
        with self.assertRaises(ValueError):
            self.exchange(dict(self.native, cameras=[camera(0), self.legacy['cameras'][0]]), self.native)

    def test_preview_dims_preserve_original_frame(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('needs Pillow')
        with patch.object(sys, 'path', [str(CAT), *sys.path]), patch.dict(
                sys.modules, {'local_capture': Mock(), 'local_recorder': Mock()}):
            preview = load(CAT, 'preview_service')
        for width, height in ((1280, 720), (1920, 1080), (1920, 1200)):
            with self.subTest(height=height):
                data = io.BytesIO()
                Image.new('RGB', (width, height), 'blue').save(data, format='JPEG', quality=78)
                original = data.getvalue()
                frame = dict(jpeg=original, width=width, height=height, capture_pixel_format='MJPG')
                for profile in ('ethernet', 'usb_rndis', 'wifi'):
                    self.assertEqual(preview.PREVIEW_RATES[profile], 1024 * 1024)
                    payload, w, h, q = preview.preview_image(frame, profile)
                    self.assertEqual((w, h, q), (480, height * 480 // width, 75))
                    with Image.open(io.BytesIO(payload)) as decoded:
                        decoded.load()
                        self.assertEqual(decoded.size, (w, h))
                self.assertEqual(frame['jpeg'], original)
                self.assertEqual((frame['width'], frame['height']), (width, height))

    def _preview_jpeg(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('needs Pillow')
        image = io.BytesIO()
        Image.new('RGB', (480, 270), 'green').save(image, format='JPEG', quality=75)
        return image.getvalue()

    def _receive_preview(self, frames, *, profile='ethernet', capture_width=1280, bad_signature=None):
        try:
            import wired_cameras as receiver
        except ImportError:
            self.skipTest('needs preview dependencies')
        cfg = dict(self.native, record_on_nvidia=True, cameras=[camera(i) for i in range(3)])
        link = Mock(key=b'k'*32, cfg=dict(connection_profile=profile,
                    local_ip='192.168.1.1', peer_ip='192.168.1.3', video_port=45441))
        link.clock.uncertainty = .001
        link.clock.local.side_effect = lambda t: t
        stream = bytearray(b'n'*32)
        for i, (index, number, raw) in enumerate(frames):
            cam = cfg['cameras'][index]
            body = json.dumps(dict(name=cam['name'], serial=cam['serial'], factory_serial=cam['factory_serial'],
                usb_path=cam['usb_path'], usb_speed_mbps=5000, preview_only=True, capture_pixel_format='MJPG',
                capture_width=capture_width, capture_height=720, capture_fps=30, width=480, height=270,
                format='JPEG', jpeg_quality=75, size=len(raw), flags=0x2000, number=number, t=time.monotonic())).encode()
            stream.extend(len(body).to_bytes(4,'big') + body + raw + hmac.digest(link.key,body+raw,'sha256'))
            if i == bad_signature:
                stream[-1] ^= 1
        data = io.BytesIO(stream)
        with patch.object(receiver, 'assert_wired'), patch.object(receiver, 'get_link', return_value=link), \
                patch.object(threading.Thread, 'start'), patch.object(socket, 'socket') as make:
            viewer = receiver.Cameras(cfg)
            def receive(size):
                block = data.read(size)
                if data.tell() == len(stream):
                    viewer.closed.set()
                return block
            make.return_value.recv.side_effect = receive
            viewer.run()
            self.assertEqual(viewer.network_slack, .15 if profile == 'wifi' else 0.)
            make.return_value.setsockopt.assert_called_with(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            return viewer

    def test_arm_accepts_compact_preview_and_checks_capture_dimensions(self):
        raw = self._preview_jpeg()
        for profile, width in (('ethernet', 1280), ('ethernet', 480), ('wifi', 1280), ('wifi', 480)):
            with self.subTest(profile=profile, capture_width=width):
                viewer = self._receive_preview([(0, 1, raw)], profile=profile, capture_width=width)
                if width == 1280:
                    self.assertFalse(viewer.errors)
                    self.assertEqual(viewer.buffers['cam0'][0]['jpeg'], raw)
                else:
                    self.assertIn('原始采集模式不符', viewer.errors['wired'])
                    self.assertFalse(viewer.buffers['cam0'])

    def test_arm_discards_only_bad_signed_preview_frames(self):
        try:
            import cv2
            import numpy as np
            from jpeg_frame import jpeg_dimensions
        except ImportError:
            self.skipTest('needs preview dependencies')
        raw = self._preview_jpeg()
        # An invalid Huffman table selector leaves the earlier SOF and segment lengths intact.
        selector = raw.index(b'\xff\xc4') + 4
        bad_dht = raw[:selector] + b'\xff' + raw[selector+1:]
        self.assertEqual(jpeg_dimensions(bad_dht), (480, 270))
        self.assertIsNone(cv2.imdecode(np.frombuffer(bad_dht, np.uint8), cv2.IMREAD_COLOR))
        for reason, bad in (('marker', b'\x00' + raw[1:]), ('DHT', bad_dht)):
            with self.subTest(reason=reason):
                viewer = self._receive_preview([(0, 1, raw), (0, 2, bad), (1, 2, raw),
                                                (2, 2, raw), (0, 3, raw)])
                self.assertFalse(viewer.errors)
                self.assertEqual({name: [f['number'] for f in frames] for name, frames in viewer.buffers.items()},
                                 {'cam0': [1, 3], 'cam1': [2], 'cam2': [2]})

    def test_arm_rejects_bad_signature_even_on_corrupt_preview(self):
        raw = self._preview_jpeg()
        viewer = self._receive_preview([(0, 1, raw), (0, 2, b'\x00' + raw[1:]), (1, 2, raw)],
                                       bad_signature=1)
        self.assertIn('视频帧校验失败', viewer.errors['wired'])
        self.assertFalse(viewer.buffers['cam1'])

    def test_stale_preview_does_not_hide_healthy_cameras_or_satisfy_capture(self):
        raw = self._preview_jpeg()
        with patch.object(time, 'monotonic', return_value=10.):
            viewer = self._receive_preview([(0, 1, raw), (1, 2, raw), (2, 2, raw)])
            viewer.buffers['cam0'][-1]['arrival_t'] = 9.5
            self.assertEqual(set(viewer.previews()), {'cam1', 'cam2'})
            with self.assertRaises(RuntimeError):
                viewer.latest()

    def test_late_thumbnail_is_isolated_but_capture_and_hard_faults_stay_strict(self):
        raw = self._preview_jpeg()
        for profile in ('ethernet', 'usb_rndis', 'wifi'):
            with self.subTest(profile=profile), patch.object(time, 'monotonic', return_value=10.):
                viewer = self._receive_preview([(i, 2, raw) for i in range(3)], profile=profile)
                self.assertEqual(len(viewer.previews()), 3)
                viewer.buffers['cam2'][-1]['clock_valid'] = False
                self.assertEqual(set(viewer.previews()), {'cam0', 'cam1'})
                with self.assertRaisesRegex(RuntimeError, '时间戳'):
                    viewer.latest()
                for queue in viewer.buffers.values():
                    queue[-1]['clock_valid'] = False
                self.assertEqual(viewer.previews(), {})
                viewer.errors['wired'] = '视频连接断开'
                with self.assertRaisesRegex(RuntimeError, '连接断开'):
                    viewer.previews()

    def test_only_network_delay_gets_wifi_slack(self):
        import wired_cameras as receiver
        cfg = dict(self.native, record_on_nvidia=True)
        viewer = object.__new__(receiver.Cameras)
        viewer.cfg = cfg
        frames = {c['name']: dict(factory_serial=c['factory_serial'], arrival_t=9.72)
                  for c in cfg['cameras']}
        status = dict(t=9.75, cameras=frames, width=1280, height=720, fps=30)
        for profile in ('usb_rndis', 'ethernet', 'wifi'):
            status['profile'] = profile
            link = Mock(cfg=dict(connection_profile=profile), last_status=dict(acquisition=status))
            link.clock.local.side_effect = lambda t: t
            with self.subTest(profile=profile), patch.object(receiver, 'get_link', return_value=link), \
                    patch.object(receiver.time, 'monotonic', return_value=10.):
                if profile == 'wifi':
                    self.assertEqual(viewer.capture_snapshot(wait_for_refresh=False), frames)
                    frames['cam0']['arrival_t'] = 9.54
                    with self.assertRaisesRegex(RuntimeError, '采集端心跳异常'):
                        viewer.capture_snapshot(wait_for_refresh=False)
                    status['t'] = 9.64
                with self.assertRaisesRegex(RuntimeError, '状态心跳中断'):
                    viewer.capture_snapshot(wait_for_refresh=False)

    def test_camera_encoded_bytes_persist_in_hdf5(self):
        try:
            from PIL import Image
            import h5py
            import numpy
        except ImportError:
            self.skipTest('needs recording dependencies')
        with patch.object(sys, 'path', [str(CAT), *sys.path]), patch.dict(sys.modules):
            recorder = load(CAT, 'recorder')
        roles = load(HERE, 'camera_roles')
        data = io.BytesIO()
        Image.new('RGB', (1920, 1200), 'blue').save(data, format='JPEG', quality=77)
        original = data.getvalue()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = dict(self.native, width=1920, height=1200, data_root=tmp,
                       connection_profile='usb_rndis', control_hz=120, transport='usb_rndis')
            cams = SimpleNamespace(counter_snapshot=lambda: {}, latest=lambda: {}, lock=threading.Lock(),
                                   buffers={c['name']: [] for c in cfg['cameras']})
            with cams.lock:
                episode = recorder.Episode(cfg, 'test', cams, diagnostic=True)
                for i in range(4):
                    stamp = episode.started + .01 + i / 30
                    for cam in cfg['cameras']:
                        cams.buffers[cam['name']].append(dict(
                            t=stamp, arrival_t=stamp+.01, number=i, clock_valid=True,
                            device_ms=stamp*1000, domain='test', jpeg=original,
                            capture_pixel_format='MJPG', usb_serial='01.00.000',
                            usb_path=cam['usb_path'], factory_serial=cam['factory_serial']))
            deadline = time.monotonic() + 3
            while episode.frames < 4 and not episode.done.is_set() and time.monotonic() < deadline:
                time.sleep(.002)
            episode.finish()
            self.assertTrue(episode.done.wait(3))
            self.assertIsNone(episode.error)
            with h5py.File(episode.path) as f:
                roles.validate_recorded_camera_manifest(f, cfg)
                self.assertIn('MJPEG', f.attrs['image_encoding'])
                self.assertNotIn('95', f.attrs['image_encoding'])
                self.assertEqual(f.attrs['camera_backend'], 'remote_v4l2_mjpeg_passthrough')
                self.assertNotIn('cam1_reused_frames', f.attrs)
                self.assertEqual(set(f['observations/images']), {'cam0', 'cam2'})
                for cam in cfg['cameras']:
                    dataset = f['observations/images/' + cam['name']]
                    self.assertEqual(dataset.attrs['capture_usb_path'], cam['usb_path'])
                    self.assertEqual(dataset.attrs['capture_usb_serial'], '01.00.000')
                    self.assertNotIn('capture_factory_serial', dataset.attrs)
                    self.assertNotIn('rgb_intrinsics_json', dataset.attrs)
                    self.assertEqual(dataset.attrs['capture_pixel_format'], 'MJPG')
                    self.assertEqual(len(dataset), 4)
                    self.assertTrue(all(bytes(row) == original for row in dataset))

    def test_two_or_three_roles_and_no_fake_factory_calibration(self):
        arm = load(HERE, 'camera_roles')
        cat = load(CAT, 'camera_roles')
        for indices in [(0, 1), (1, 2), (0, 2), (0, 1, 2)]:
            cfg = dict(self.native, cameras=[camera(i) for i in indices])
            manifest = cat.camera_manifest(cfg)
            self.assertEqual(manifest, arm.camera_manifest(cfg))
            self.assertEqual(list(manifest['cameras']), ['cam%d' % i for i in indices])
            class Recording(dict):
                attrs = {'camera_roles_json': json.dumps(manifest)}
            record = Recording()
            for cam in cfg['cameras']:
                attrs = cat.stored_image_attributes(cam)
                self.assertEqual(attrs['pixel_format'], 'MJPG')
                self.assertNotIn('rgb_profiles_json', attrs)
                self.assertNotIn('factory_serial', attrs)
                record['observations/images/' + cam['name']] = SimpleNamespace(attrs=attrs)
            self.assertEqual(arm.validate_recorded_camera_manifest(record, cfg), manifest)
            attrs['usb_path'] = 'swapped'
            with self.assertRaises(ValueError):
                arm.validate_recorded_camera_manifest(record, cfg)
        for invalid in (dict(camera(1), usb_path=camera(0)['usb_path']),
                        dict(camera(1), rgb_profiles={'old': True})):
            with self.assertRaises(ValueError):
                cat.camera_manifest(dict(cameras=[camera(0), invalid]))


if __name__ == '__main__':
    unittest.main()
