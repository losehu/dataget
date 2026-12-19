"""Synthetic MP4/JPEG and LeRobot regression tests. No networking or robot."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import av
import cv2
import h5py
import numpy as np
import pyarrow.parquet as pq

from camera_roles import camera_manifest, stored_image_attributes
import episode_video as video
import export_lerobot as exporter
import storage


FPS, COUNT, WIDTH, HEIGHT = 30, 18, 96, 64


def sample(i):
    return np.full((HEIGHT, WIDTH, 3), (30 + i * 8, 50, 130), dtype=np.uint8)


def make_video(codec='libx264', count=COUNT, start=0, width=WIDTH):
    target = io.BytesIO()
    with av.open(target, 'w', format='mp4') as mux:
        stream = mux.add_stream(codec, rate=FPS)
        stream.width, stream.height, stream.pix_fmt = width, HEIGHT, 'yuv420p'
        if codec == 'libx264':
            stream.options = {'crf': '18', 'g': '15', 'preset': 'fast'}
        elif codec == 'libx265':
            stream.options = {'crf': '21', 'g': '15', 'preset': 'fast',
                              'x265-params': 'pools=1:log-level=error'}
        for i in range(count):
            frame = av.VideoFrame.from_ndarray(sample(i), format='rgb24')
            frame.pts = start + i
            mux.mux(stream.encode(frame))
        mux.mux(stream.encode())
    return target.getvalue()


class VideoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mp4 = make_video()
        cls.hevc = make_video('libx265')

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.raw = self.root / 'raw'
        self.raw.mkdir()
        self.out = self.root / 'out'

    def record(self, index=1, jpeg=False, data=None, codec='h264'):
        path = self.raw / ('episode_%06d.hdf5' % index)
        cam = dict(name='cam0', serial='fake')
        cfg = dict(storage_host='nvidia', data_root='/mnt/piper_cat', width=WIDTH, height=HEIGHT,
                   cameras=[cam], leader='can0', follower='netcan0', adapter_serials={})
        with h5py.File(path, 'x') as f:
            f.attrs.update(task='offline', units='rad', fps=FPS, complete=True, quality_checked=True,
                           quality_json='{"issues":[]}', review_status='accepted', config_json=json.dumps(cfg),
                           camera_roles_json=json.dumps(camera_manifest(cfg)))
            f.create_dataset('action', data=np.arange(COUNT * 7).reshape(COUNT, 7))
            f.create_dataset('observations/qpos', data=np.ones((COUNT, 7)))
            f.create_dataset('timing/control_sample_age', data=np.zeros(COUNT))
            f['timing/cam0/capture_monotonic'] = 10. + np.arange(COUNT)/FPS
            f['timing/action_sent_monotonic'] = 10. + np.arange(COUNT)/FPS
            if jpeg:
                ds = f.create_dataset('observations/images/cam0', (COUNT,), dtype=h5py.vlen_dtype('uint8'))
                for i in range(COUNT):
                    ds[i] = cv2.imencode('.jpg', sample(i)[:, :, ::-1])[1]
            else:
                payload = (self.mp4 if codec == 'h264' else self.hevc) if data is None else data
                f.attrs.update(archive_format=f'piper_{codec}_mp4_v1', archive_source_sha256='a' * 64)
                ds = f.create_dataset('observations/images/cam0', data=np.frombuffer(payload, np.uint8))
                ds.attrs.update(video_codec=codec, video_container='mp4', video_frames=COUNT,
                                video_sha256=hashlib.sha256(payload).hexdigest(),
                                video_crf=18 if codec == 'h264' else 21,
                                video_gop=15, video_preset='fast', video_pix_fmt='yuv420p')
            ds.attrs.update(stored_image_attributes(cam))
        return path

    def exported_codec(self):
        meta = json.loads((self.out/'meta/info.json').read_text())
        return meta['features']['observation.images.cam0']['info']['video.codec']

    def check_extraction(self, codec, expected):
        src = self.record(codec=codec)
        unpacked = video.extract(src, self.root/'unpacked')
        self.assertEqual((unpacked/'cam0.mp4').read_bytes(), expected)
        with self.assertRaises(FileExistsError):
            video.extract(src, unpacked)
        return src

    def test_variable_capture_times_are_shared_by_video_and_parquet(self):
        src = self.record(codec='hevc')
        times = np.arange(COUNT)/FPS
        times[5:] += .009
        with h5py.File(src, 'r+') as f:
            f['timing/cam0/capture_monotonic'][:] = 10 + times
            f['timing/action_sent_monotonic'][:] = 10 + times
        with patch.object(exporter, '_encode_hevc', side_effect=AssertionError('lossy re-encode')):
            exporter.export(self.raw, self.out)
        table = pq.read_table(next(self.out.rglob('*.parquet')))
        np.testing.assert_allclose(table['timestamp'].to_numpy(), times, atol=1e-6)
        with av.open(str(next(self.out.rglob('*.mp4')))) as video_file:
            actual = [float(frame.pts * frame.time_base) for frame in video_file.decode(video=0)]
        np.testing.assert_allclose(actual, times, atol=1e-6)
        def packets(path):
            with av.open(path) as media:
                return [bytes(p) for p in media.demux(video=0) if p.size]
        self.assertEqual(packets(io.BytesIO(self.hevc)), packets(str(next(self.out.rglob('*.mp4')))))

    def test_variable_jpeg_and_invalid_capture_grid(self):
        src = self.record(jpeg=True)
        times = np.arange(COUNT)/FPS
        times[6:] += .01
        with h5py.File(src, 'r+') as f:
            f['timing/cam0/capture_monotonic'][:] = 10 + times
            f['timing/action_sent_monotonic'][:] = 10 + times
        exporter.export(self.raw, self.out)
        with av.open(str(next(self.out.rglob('*.mp4')))) as media:
            actual = [float(frame.pts * frame.time_base) for frame in media.decode(video=0)]
        np.testing.assert_allclose(actual, times, atol=1e-6)
        with h5py.File(src, 'r+') as f:
            f['timing/cam0/capture_monotonic'][1] = 10.
            with self.assertRaises(ValueError):
                exporter.capture_grid(f, 'cam0', COUNT)

    def test_hevc_extraction_and_export_are_exact(self):
        excluded = self.record(2, jpeg=True)
        with h5py.File(excluded, 'r+') as f:
            f.attrs['review_status'] = 'discarded'
        src = self.check_extraction('hevc', self.hevc)
        with patch.object(exporter, '_encode_hevc', side_effect=AssertionError('re-encode')):
            exporter.export(self.raw, self.out)
        self.assertEqual(next(self.out.rglob('*.mp4')).read_bytes(), self.hevc)
        self.assertEqual(self.exported_codec(), 'hevc')
        table = pq.read_table(next(self.out.rglob('*.parquet')))
        np.testing.assert_allclose(table['timestamp'].to_numpy(), np.arange(COUNT)/FPS, atol=1e-6)
        stats = json.loads((self.out/'meta/stats.json').read_text())['observation.images.cam0']
        with h5py.File(src, 'r') as f:
            decoded = np.stack(list(video.iter_rgb(f, 'cam0')))
        self.assertEqual(stats['count'], [COUNT])
        np.testing.assert_allclose(np.array(stats['mean']).ravel(),
                                   decoded[:, ::8, ::8, :].mean((0, 1, 2)) / 255)

    def check_hevc_export(self, src):
        original = src.read_bytes()
        exporter.export(self.raw, self.out)
        self.assertEqual(src.read_bytes(), original)
        self.assertEqual(self.exported_codec(), 'hevc')
        path, = self.out.rglob('*.mp4')
        frames = video.decode_mp4(str(path), COUNT, FPS, WIDTH, HEIGHT, codec='hevc')
        self.assertEqual(len(list(frames)), COUNT)

    def test_h264_extraction_is_exact_and_export_is_hevc(self):
        self.check_hevc_export(self.check_extraction('h264', self.mp4))

    def test_mjpeg_exports_straight_to_hevc(self):
        self.check_hevc_export(self.record(jpeg=True))

    def test_mixed_legacy_and_archived(self):
        hevc = self.record(codec='hevc')
        original = hevc.read_bytes()
        for name in (hevc, self.record(2), self.record(3, jpeg=True)):
            with h5py.File(name, 'r') as f:
                red = [int(img[32, 32, 0]) for img in video.iter_rgb(f, 'cam0')]
                self.assertEqual(len(red), COUNT)
                self.assertTrue(all(a < b for a, b in zip(red, red[1:])))
        exporter.export(self.raw, self.out)
        paths = sorted(self.out.rglob('*.mp4'))
        self.assertEqual(len(paths), 3)
        self.assertEqual(hevc.read_bytes(), original)
        self.assertEqual(self.exported_codec(), 'hevc')
        self.assertEqual(paths[0].read_bytes(), self.hevc)
        for path in paths:
            frames = video.decode_mp4(str(path), COUNT, FPS, WIDTH, HEIGHT, codec='hevc')
            self.assertEqual(len(list(frames)), COUNT)

    def test_hevc_codec_mismatch_refused(self):
        wrong = self.record(data=self.mp4, codec='hevc')
        with h5py.File(wrong) as f, self.assertRaisesRegex(ValueError, 'codec'):
            list(video.iter_rgb(f, 'cam0'))
        for fn, source in ((video.extract, wrong), (exporter.export, self.raw)):
            with self.assertRaisesRegex(ValueError, 'codec'):
                fn(source, self.out)
            self.assertFalse(self.out.exists())
        with h5py.File(wrong, 'r+') as f:
            f['observations/images/cam0'].attrs['video_codec'] = 'h264'
        with self.assertRaisesRegex(ValueError, 'metadata'):
            video.extract(wrong, self.out)

    def test_failures_leave_no_output(self):
        for data in (make_video(count=COUNT-1), make_video(start=2), make_video(codec='mpeg4'),
                     make_video(width=80), self.mp4):
            with self.subTest(size=len(data)):
                path = self.record(data=data)
                if data == self.mp4:
                    with h5py.File(path, 'r+') as f:
                        f['observations/images/cam0'].attrs['video_sha256'] = '0' * 64
                for fn, source in ((video.extract, path), (exporter.export, self.raw)):
                    with self.assertRaises(ValueError):
                        fn(source, self.out)
                    self.assertEqual(set(self.root.iterdir()), {self.raw})
                path.unlink()

    def test_reaudit_even_with_clean_old_quality_report(self):
        path = self.record()
        with h5py.File(path, 'r+') as f:
            f['control/cat_sent'] = f['timing/action_sent_monotonic'][:]
            f['control/target_backfilled'] = np.arange(COUNT) == 1
        with self.assertRaisesRegex(ValueError, 'No complete'):
            exporter.export(self.raw, self.out)
        with h5py.File(path, 'r+') as f:
            f['control/target_backfilled'][1] = False
            f['timing/cam0/capture_monotonic'][1] -= .001
        with self.assertRaisesRegex(ValueError, 'No complete'):
            exporter.export(self.raw, self.out)
        self.assertFalse(self.out.exists())

    def test_reject_quality_and_missing_mount(self):
        source = self.record()
        table = self.root/'mountinfo'
        table.write_text('')
        with patch.object(storage, 'MOUNT', str(self.raw.resolve())), \
                patch.object(exporter, 'require_nvidia_path',
                             side_effect=lambda path: storage.require_nvidia_path(path, table)):
            with self.assertRaisesRegex(RuntimeError, '挂载'):
                exporter.export(self.raw, self.out)
        with h5py.File(source, 'r+') as f:
            f['timing/control_sample_age'][0] = .025
        with self.assertRaisesRegex(ValueError, 'No complete'):
            exporter.export(self.raw, self.out)
        self.assertFalse(self.out.exists())


if __name__ == '__main__':
    unittest.main()
