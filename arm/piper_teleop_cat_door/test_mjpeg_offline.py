"""No hardware access. Verify the same protocol and role metadata on ARM and Cat."""
import importlib.util
import io
import json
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
                self.assertEqual(preview.preview_image(frame, 'ethernet'), (original, width, height, None))
                payload, w, h, q = preview.preview_image(frame, 'usb_rndis')
                self.assertEqual((w, h, q), (480, height * 480 // width, 75))
                with Image.open(io.BytesIO(payload)) as decoded:
                    decoded.load()
                    self.assertEqual(decoded.size, (w, h))
                self.assertEqual(frame['jpeg'], original)
                self.assertEqual((frame['width'], frame['height']), (width, height))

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
