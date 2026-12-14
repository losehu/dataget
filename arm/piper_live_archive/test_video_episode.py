"""Synthetic archive tests, isolated from the camera, CAN and user files."""
from fractions import Fraction
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import av
import h5py
import numpy as np

import video_episode as codec


class VideoEpisodeTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source = Path(folder.name) / 'episode_000001.hdf5'
        self.output = Path(folder.name) / 'staging'
        self.n = 33
        self.cameras = ['cam1', 'cam0', 'cam2']
        self.colors = [(218, 27, 52), (41, 195, 96), (22, 20, 202)]
        with h5py.File(self.source, 'x') as f:
            cfg = dict(width=128, height=72, fps=30, cameras=[dict(name=c) for c in self.cameras])
            f.attrs.update(episode_id=1, config_json=json.dumps(cfg), complete=True, review_status='accepted',
                           quality_checked=True, quality_json='{"issues":[]}', fps=30, task='开门',
                           image_encoding='MJPEG, camera-encoded JPEG frames, device-defined quality')
            f.create_dataset('action', data=np.arange(self.n*7, dtype='f4').reshape(self.n, 7))
            f.create_dataset('base/command', data=np.full((self.n, 3), np.nan, dtype='f4'))
            f['base'].attrs['axes'] = 'vx,vy,w'
            f.create_dataset('control/t_send', data=np.arange(self.n*4)/120)
            f.create_dataset('timestamp', data=np.arange(self.n)/30)
            f.create_dataset('observations/qpos', data=np.ones((self.n, 7), dtype='f4'))
            f.create_dataset('leader/qpos', data=np.ones((self.n, 7), dtype='f4'))
            for cam, color in zip(self.cameras, self.colors):
                f.create_dataset('timing/' + cam + '/capture_monotonic', data=np.arange(self.n)/30+17.)
                frames = f.create_dataset('observations/images/' + cam, (self.n,),
                                          dtype=h5py.vlen_dtype(np.dtype('uint8')))
                frames.attrs.update(camera_id=cam, label='夹爪', capture_width=128,
                                    capture_height=72, capture_fps=30, preview_rotation_cw=90)
                enc = av.CodecContext.create('mjpeg', 'w')
                enc.width, enc.height, enc.time_base = 128, 72, Fraction(1, 30)
                enc.pix_fmt = 'yuvj420p' if cam == 'cam1' else 'yuvj422p'
                enc.thread_count = 1
                for i in range(self.n):
                    rgb = np.full((72, 128, 3), color, dtype=np.uint8)
                    rgb[:, 64:, :] = 15 + 7*i
                    frame = av.VideoFrame.from_ndarray(rgb, format='rgb24')
                    frames[i] = np.frombuffer(bytes(enc.encode(frame)[0]), dtype='u1')

    def transcode(self):
        self.sha = hashlib.sha256(self.source.read_bytes()).hexdigest()
        result = codec.convert(self.source, self.output, self.sha)
        self.assertEqual(self.sha, hashlib.sha256(self.source.read_bytes()).hexdigest())
        return result

    def test_color_alignment_metadata_and_keyframes(self):
        self.assertEqual(self.transcode(), dict(cameras=self.cameras, frames=self.n,
                                                fps=30, width=128, height=72))
        with h5py.File(self.output, 'r') as f:
            self.assertEqual(f.attrs['archive_format'], 'piper_hevc_mp4_v1')
            self.assertEqual(f.attrs['archive_source_sha256'], self.sha)
            self.assertIn('MJPEG', f.attrs['archive_original_image_encoding'])
            self.assertEqual(f.attrs['task'], '开门')
            self.assertEqual(f['base'].attrs['axes'], 'vx,vy,w')
            self.assertTrue(np.isnan(f['base/command'][:]).all())
            np.testing.assert_array_equal(f['control/t_send'][:], np.arange(self.n*4)/120)
            for cam, color in zip(self.cameras, self.colors):
                ds = f['observations/images/' + cam]
                self.assertEqual(ds.attrs['preview_rotation_cw'], 90)
                self.assertEqual(ds.attrs['video_codec'], 'hevc')
                self.assertEqual(ds.attrs['video_crf'], 21)
                self.assertEqual(ds.attrs['video_frames'], self.n)
                video = ds[:].tobytes()
                self.assertEqual(hashlib.sha256(video).hexdigest(), ds.attrs['video_sha256'])
                with av.open(io.BytesIO(video)) as container:
                    self.assertEqual(container.streams.video[0].codec_context.name, 'hevc')
                    self.assertEqual(container.streams.video[0].codec_context.codec_tag, 'hvc1')
                    frames = list(container.decode(video=0))
                    self.assertEqual(len(frames), self.n)
                    keys = [i for i, frame in enumerate(frames) if frame.key_frame]
                    self.assertEqual(keys[0], 0)
                    self.assertLessEqual(max(np.diff(keys + [self.n])), 15)
                    self.assertLess(len(keys), self.n)
                    for i, frame in enumerate(frames):
                        self.assertEqual(frame.pts * frame.time_base, Fraction(i, 30))
                        rgb = frame.to_ndarray(format='rgb24')
                        np.testing.assert_allclose(rgb[30, 25], color, atol=8)
                        np.testing.assert_allclose(rgb[30, 100], 15 + 7*i, atol=6)

    def legacy_fixture(self):
        """Tiny synthetic legacy streams, independent of the production encoder."""
        original = hashlib.sha256(self.source.read_bytes()).hexdigest()
        with h5py.File(self.source, 'r+') as f:
            f.attrs.update(archive_format='piper_h264_mp4_v1', archive_source_sha256=original,
                           archive_original_image_encoding=f.attrs['image_encoding'],
                           image_encoding='H.264 CRF 18, MP4 per camera; frame i matches action[i]')
            for cam, color in zip(self.cameras, self.colors):
                video = io.BytesIO()
                with av.open(video, mode='w', format='mp4') as mux:
                    stream = mux.add_stream('libx264', rate=30)
                    stream.width, stream.height = 128, 72
                    stream.thread_count = 1
                    stream.options = dict(crf='18', g='15', preset='fast')
                    for i in range(self.n):
                        rgb = np.full((72, 128, 3), color, dtype='u1')
                        rgb[:, 64:, :] = 15 + 7*i
                        frame = av.VideoFrame.from_ndarray(rgb, format='rgb24')
                        frame.pts, frame.time_base = i, Fraction(1, 30)
                        for packet in stream.encode(frame):
                            mux.mux(packet)
                    for packet in stream.encode():
                        mux.mux(packet)
                key = 'observations/images/' + cam
                attrs = dict(f[key].attrs)
                del f[key]
                raw = video.getvalue()
                ds = f.create_dataset(key, data=np.frombuffer(raw, dtype='u1'))
                ds.attrs.update(attrs, video_codec='h264', video_container='mp4', video_frames=self.n,
                                video_crf=18, video_gop=15, video_preset='fast', video_pix_fmt='yuv420p',
                                video_sha256=hashlib.sha256(raw).hexdigest())
        return original

    def test_legacy_opt_in_and_provenance(self):
        original = self.legacy_fixture()
        with self.assertRaisesRegex(ValueError, 'explicitly authorized'):
            self.transcode()
        self.assertFalse(self.output.exists())
        codec.convert(self.source, self.output, self.sha, allow_h264=True)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), self.sha)
        with h5py.File(self.output, 'r') as f:
            self.assertEqual(f.attrs['archive_original_sha256'], original)
            self.assertEqual(f.attrs['archive_source_sha256'], self.sha)
            self.assertEqual(f.attrs['archive_previous_format'], 'piper_h264_mp4_v1')
            self.assertIn('MJPEG', f.attrs['archive_original_image_encoding'])
            self.assertEqual(f.attrs['archive_format'], 'piper_hevc_mp4_v1')
            for cam, color in zip(self.cameras, self.colors):
                ds = f['observations/images/' + cam]
                self.assertEqual(ds.attrs['video_codec'], 'hevc')
                self.assertEqual(ds.attrs['video_crf'], 21)
                with av.open(io.BytesIO(ds[:].tobytes())) as container:
                    for i, frame in enumerate(container.decode(video=0)):
                        rgb = frame.to_ndarray(format='rgb24')
                        np.testing.assert_allclose(rgb[30, 25], color, atol=8)
                        np.testing.assert_allclose(rgb[30, 100], 15 + 7*i, atol=6)

    def test_legacy_integrity_failure(self):
        self.legacy_fixture()
        with h5py.File(self.source, 'r+') as f:
            f['observations/images/cam0'].attrs['video_sha256'] = 'e'*64
        sha = hashlib.sha256(self.source.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, 'MP4 SHA-256 mismatch'):
            codec.convert(self.source, self.output, sha, allow_h264=True)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), sha)

    def test_discarded_keeps_all_original_flags(self):
        with h5py.File(self.source, 'r+') as f:
            f.attrs.update(review_status='discarded', complete=False, operator_discarded=True,
                           quality_json='{"issues":["操作员按 Backspace 作废本条"]}')
        self.transcode()
        with h5py.File(self.output, 'r') as f:
            self.assertFalse(f.attrs['complete'])
            self.assertTrue(f.attrs['operator_discarded'])
            self.assertEqual(f.attrs['review_status'], 'discarded')
            self.assertIn('Backspace', f.attrs['quality_json'])

    def test_incomplete_rejected_without_touching_input(self):
        with h5py.File(self.source, 'r+') as f:
            f.attrs['complete'] = False
        with self.assertRaises(ValueError):
            self.transcode()
        self.assertFalse(self.output.exists())
        self.assertEqual(self.sha, hashlib.sha256(self.source.read_bytes()).hexdigest())

    def test_invalid_source_frame_fails_closed(self):
        with h5py.File(self.source, 'r+') as f:
            f['observations/images/cam0'][9] = np.array([0xff, 0xd8, 0x12], dtype='u1')
        with self.assertRaisesRegex(ValueError, 'incomplete JPEG'):
            self.transcode()
        self.assertEqual(self.sha, hashlib.sha256(self.source.read_bytes()).hexdigest())

    def test_reject_existing_destination_and_double_conversion(self):
        self.transcode()
        before = hashlib.sha256(self.output.read_bytes()).hexdigest()
        with self.assertRaises(OSError):
            self.transcode()
        with self.assertRaises(ValueError):
            codec.convert(self.output, self.source.with_suffix('.new'), before)
        self.assertEqual(before, hashlib.sha256(self.output.read_bytes()).hexdigest())

    def test_reopen_detects_silent_corruption(self):
        self.transcode()
        for path, index in [('control/t_send', 5), ('action', (1, 3)), ('observations/images/cam2', 27)]:
            with self.subTest(path=path):
                with h5py.File(self.output, 'r+') as f:
                    original = f[path][index]
                    f[path][index] = 0 if original else 1
                with self.assertRaises(ValueError):
                    codec.verify(self.source, self.output, self.sha)
                with h5py.File(self.output, 'r+') as f:
                    f[path][index] = original
        with h5py.File(self.output, 'r+') as f:
            f['observations/images/cam1'].attrs['preview_rotation_cw'] = 0
        with self.assertRaisesRegex(ValueError, 'attribute mismatch'):
            codec.verify(self.source, self.output, self.sha)


if __name__ == '__main__':
    unittest.main()
