"""Cat recorder and service boundary with synthetic paired frames, no device or MPP required."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from camera_roles import validate_recorded_camera_manifest
import hardware_hevc
import local_recorder
import recorder


def configuration():
    cameras = []
    for index in range(3):
        port = '2-1.%d' % (index+1)
        cameras.append(dict(name='cam%d' % index, role='view%d' % index, pixel_format='MJPG',
                            usb_path=port, usb_vid='1bcf', usb_pid='2d50', identity_method='uvc_port',
                            serial='dcxin-'+port, factory_serial='dcxin-'+port, preview_rotation_cw=index*90))
    return dict(cameras=cameras, width=1280, height=720, fps=30, control_hz=120,
                transport='usb_rndis', connection_profile='usb_rndis')


class CodecSelection(unittest.TestCase):
    def test_only_cat_selects_codec(self):
        cfg = configuration()
        for link, mode, local, requested, expected in [
                ('usb_rndis', cfg, None, 'mjpeg', 'rk3588_mpp'),
                ('usb_rndis', cfg, 'mjpeg', 'rk3588_mpp', 'mjpeg'),
                ('ethernet', cfg, None, 'mjpeg', 'rk3588_mpp'),
                ('ethernet', cfg, 'mjpeg', 'rk3588_mpp', 'mjpeg'),
                ('wifi', cfg, None, 'mjpeg', 'rk3588_mpp'),
                ('wifi', cfg, 'mjpeg', 'rk3588_mpp', 'mjpeg'),
                ('wifi', dict(cfg, width=1920, height=1200), None, 'rk3588_mpp', 'mjpeg'),
                ('wifi', dict(cfg, cameras=cfg['cameras'][:2]), None, 'rk3588_mpp', 'mjpeg'),
                ('ethernet', dict(cfg, cameras=cfg['cameras'][:2]), None, 'rk3588_mpp', 'mjpeg'),
                ('ethernet', dict(cfg, width=1920, height=1080), None, 'rk3588_mpp', 'mjpeg'),
                ('unknown', cfg, 'rk3588_mpp', 'rk3588_mpp', 'mjpeg'),
                ('usb_rndis', dict(cfg, width=1920, height=1080), None, 'rk3588_mpp', 'mjpeg'),
                ('usb_rndis', dict(cfg, fps=60), None, 'rk3588_mpp', 'mjpeg'),
                ('usb_rndis', dict(cfg, cameras=cfg['cameras'][:2]), None, 'rk3588_mpp', 'mjpeg'),
                ('usb_rndis', dict(cfg, cameras=[dict(name=str(i), serial=str(i)) for i in range(3)]),
                 None, 'rk3588_mpp', 'mjpeg')]:
            with self.subTest(mode=mode, link=link, local=local), patch.dict(os.environ), \
                    patch.object(local_recorder, 'Episode') as build:
                os.environ.pop('PIPER_CAT_CODEC', None)
                if local:
                    os.environ['PIPER_CAT_CODEC'] = local
                client = dict(mode, data_root='/mnt/piper_cat', recording_codec=requested)
                service = local_recorder.LocalRecorder(SimpleNamespace(cfg=mode), link)
                service.command(dict(type='START', task='trial', request='a'*32, cfg=client, diagnostic=True))
                selected = build.call_args.args[0]
                self.assertEqual(selected['recording_codec'], expected)
                self.assertEqual(selected['connection_profile'], link)
                self.assertEqual(hardware_hevc.hardware_enabled(selected), expected == 'rk3588_mpp')
                self.assertEqual(client['recording_codec'], requested)
        with patch.dict(os.environ, PIPER_CAT_CODEC='invalid'), self.assertRaises(ValueError):
            local_recorder.recording_codec(cfg, 'usb_rndis')


class EncoderFailure(RuntimeError):
    pass


class Recording(unittest.TestCase):
    def record(self, count=5, error=None, phase='finish', discard=False, close_error=None,
               abort=None, quality_only=False, repairs=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = dict(configuration(), data_root=tmp.name, recording_codec='rk3588_mpp')
        cams = SimpleNamespace(lock=threading.Lock(), counter_snapshot=lambda: {},
                               buffers={cam['name']: [] for cam in cfg['cameras']})

        def start(f):
            f.attrs['image_encoding'] = 'HEVC'
            for name in cams.buffers:
                f.create_dataset('observations/images/'+name, (0,), maxshape=(None,), dtype='uint8')

        writer = self.writer = Mock()
        writer.start.side_effect = start
        writer.repairs.return_value = repairs or {}
        writer.close.side_effect = close_error
        if error is not None and phase != 'finish':
            getattr(writer, phase).side_effect = error
        module = SimpleNamespace(HardwareVideoError=EncoderFailure, hardware_enabled=lambda _: True,
                                 HardwareHEVC=lambda _: writer)
        self.events = []
        controller = self.control = SimpleNamespace(request_stop=Mock(
            side_effect=lambda reason: self.events.append('stop')))

        def finish(_f, frames, **kwargs):
            self.events.append('finish')
            if error is not None and phase == 'finish':
                raise error

        writer.finish.side_effect = finish
        controller.sample_before = lambda t: dict(
            t=t-.002, t_send=t-.001, state=np.zeros(7), action=np.ones(7), leader=np.ones(7),
            state_times=np.full(4, t-.003), leader_times=np.full(4, t-.004),
            base_cmd=[.1, .2, .3], base_cmd_t=t-.005)
        with patch.object(threading.Thread, 'start'):
            ep = recorder.Episode(cfg, 'offline', cams, controller=controller, episode_id=3)
        ep.started -= .5
        self.inputs = []
        for i in range(count):
            stamp = ep.started + .01 + i / 30
            for cam in cfg['cameras']:
                name = cam['name']
                frame = (name + '-%d' % i).encode()
                self.inputs.append((name, frame))
                cams.buffers[name].append(dict(t=stamp, arrival_t=stamp+.01, clock_valid=True,
                    device_ms=stamp*1000, number=i, domain='test', jpeg=frame,
                    capture_pixel_format='MJPG', usb_path=cam['usb_path'], usb_speed_mbps=5000))

        def latest():
            if ep.frames >= count:
                ep.discard() if discard else ep.finish(abort, quality_only=quality_only)
            return {}

        cams.latest = latest
        with patch.dict(sys.modules, hardware_hevc=module):
            ep.run()
        writer.close.assert_called_once_with()
        return ep

    def test_pairing_metadata_and_short_tail(self):
        ep = self.record()
        self.assertIsNone(ep.error)
        self.assertEqual(ep.quality['issues'], [])
        self.assertEqual([c.args for c in self.writer.append.call_args_list], self.inputs)
        self.assertEqual(self.writer.drain.call_count, 2)
        self.assertEqual(self.writer.finish.call_args.args[1], 5)
        self.assertTrue(ep.path.endswith('.pending.hdf5'))
        with recorder.h5py.File(ep.path, 'r') as f:
            self.assertTrue(f.attrs['complete'])
            self.assertTrue(f.attrs['video_finalized'])
            self.assertFalse(f.attrs['recording_aborted'])
            self.assertEqual(f.attrs['image_encoding'], 'HEVC')
            self.assertIn('asynchronous', f.attrs['write_monotonic_semantics'])
            self.assertEqual(f.attrs['write_monotonic_semantics'], ep.quality['write_monotonic_semantics'])
            cfg = json.loads(f.attrs['config_json'])
            self.assertEqual(cfg['camera_backend'], 'remote_v4l2_mjpeg_rk3588_hevc')
            validate_recorded_camera_manifest(f, cfg)
            for cam in cfg['cameras']:
                name = cam['name']
                ds = f['observations/images/'+name]
                self.assertEqual(len(ds), 0)  # Only the injected encoder can write these bytes.
                self.assertEqual(ds.attrs['capture_pixel_format'], 'MJPG')
                self.assertEqual(ds.attrs['capture_usb_path'], cam['usb_path'])
                np.testing.assert_equal(f['timing/'+name+'/frame_number'][:], np.arange(5))
            for key in ['action', 'timestamp', 'timing/write_monotonic', 'base/command']:
                self.assertEqual(len(f[key]), 5)

    def test_repaired_video_is_kept_and_reported(self):
        ep = self.record(repairs=dict(cam2=dict(restarts=[1, 1], replaced=[2])))
        line = 'cam2 第 3 帧图像损坏，已用相邻的一帧代替，共 1 帧'
        self.assertIsNone(ep.error)
        self.assertEqual(ep.video_notice, line)
        self.assertEqual(ep.quality['issues'], [])
        self.assertIn(line, ep.quality['warnings'])
        with recorder.h5py.File(ep.path, 'r') as f:
            self.assertEqual(json.loads(f.attrs['quality_json'])['video_repairs']['cam2']['replaced'], [2])
        self.assertIsNone(self.record().video_notice)
        ep = self.record(repairs=dict(cam2=dict(restarts=[0]*4, replaced=[0, 1, 2, 3])))
        self.assertEqual(ep.quality['issues'], ['cam2 损坏图像超过 3 帧，禁止训练导出'])

    def test_review_name_appears_only_after_final_quality_write(self):
        original = recorder.Episode._quality_report
        for abort in (None, 'interrupted'):
            with self.subTest(abort=abort):
                observed = []
                def observe(ep, *args):
                    path = Path(ep.path)
                    before = sorted(path.parent.glob('*.hdf5'))
                    original(ep, *args)
                    observed.append((before, path, path.stat().st_size, ep.done.is_set()))
                with patch.object(recorder.Episode, '_quality_report', observe):
                    ep = self.record(abort=abort, quality_only=bool(abort))
                (before, partial, length, done), = observed
                self.assertEqual(before, [partial])
                self.assertFalse(done)
                self.assertEqual(partial.name, 'episode_000003.partial.hdf5')
                self.assertFalse(partial.exists())
                self.assertTrue(ep.path.endswith('.aborted.hdf5' if abort else '.pending.hdf5'))
                self.assertEqual(Path(ep.path).stat().st_size, length)
                with recorder.h5py.File(ep.path, 'r') as f:
                    self.assertEqual(f.attrs['episode_id'], 3)
                    self.assertTrue(f.attrs['quality_checked'])
                    self.assertEqual(json.loads(f.attrs['quality_json']), ep.quality)

    def test_incomplete_quality_write_does_not_publish(self):
        with patch.object(recorder, 'inspect_quality', side_effect=OSError('read failed')):
            ep = self.record()
        self.assertTrue(ep.done.is_set())
        self.assertTrue(ep.path.endswith('.partial.hdf5'))
        self.assertTrue(Path(ep.path).exists())
        self.assertFalse(ep.quality['quality_checked'])
        self.assertIn('read failed', ep.error)
        self.control.request_stop.assert_called_once()

    def test_late_collision_preserves_both_files(self):
        original = recorder.Episode._quality_report
        def publish_other(ep, *args):
            original(ep, *args)
            Path(ep.path).with_name('episode_000003.pending.hdf5').write_bytes(b'existing')
        with patch.object(recorder.Episode, '_quality_report', publish_other):
            ep = self.record()
        self.assertTrue(ep.done.is_set())
        self.assertTrue(ep.path.endswith('.partial.hdf5'))
        self.assertEqual(Path(ep.path).with_name('episode_000003.pending.hdf5').read_bytes(), b'existing')
        self.assertTrue(Path(ep.path).exists())
        self.assertTrue(ep.quality['fatal_error'])
        self.control.request_stop.assert_called_once()

    def test_encoding_error_aborts_only_the_episode(self):
        for phase in ('start', 'append', 'drain', 'finish'):
            with self.subTest(phase=phase):
                ep = self.record(error=EncoderFailure('failed'), phase=phase)
                self.control.request_stop.assert_not_called()
                self.assertTrue(ep.quality_only)
                self.assertIn('H.265', ep.error)
                self.assertTrue(ep.path.endswith('.aborted.hdf5'))
                self.assertFalse(list(Path(ep.path).parent.glob('*.pending.hdf5')))
                with recorder.h5py.File(ep.path, 'r') as f:
                    self.assertEqual(f.attrs['archive_encoder'], 'rk3588_mpp')
                    self.assertFalse(f.attrs['complete'])
                    self.assertTrue(f.attrs['quality_only_abort'])
                    self.assertTrue(f.attrs['recording_aborted'])
                    self.assertFalse(f.attrs['video_finalized'])
                self.assertFalse(ep.quality['video_finalized'])
                self.assertTrue(ep.quality['recording_aborted'])
                service = local_recorder.LocalRecorder(ep.cameras, 'usb_rndis')
                service.samples, service.episode, service.request = self.control, ep, 'a'*32
                status = service.status()
                self.assertTrue(status['quality_only'])
                report = json.loads(Path(status['report']).read_text())
                self.assertTrue(report['quality_only'])
                self.assertEqual(report['error'], ep.error)
                self.assertEqual(report['frames'], ep.frames)
                self.assertIsNone(report['quality']['fatal_error'])
                self.control.request_stop.assert_not_called()

    def test_external_abort_seals_prefix_after_control_stop_with_deadline(self):
        for quality_only in (True, False):
            for fails in (False, True):
                with self.subTest(quality_only=quality_only, fails=fails):
                    error = EncoderFailure('probe timeout') if fails else None
                    ep = self.record(abort='external abort', quality_only=quality_only, error=error)
                    self.assertEqual(self.events, ['finish'] if quality_only else ['stop', 'finish'])
                    self.assertEqual(ep.quality_only, quality_only)
                    self.assertTrue(ep.error.startswith('external abort'))
                    self.assertEqual('probe timeout' in ep.error, fails)
                    self.assertTrue(ep.path.endswith('.aborted.hdf5'))
                    self.assertIn('deadline', self.writer.finish.call_args.kwargs)
                    self.assertEqual(self.writer.finish.call_args.args[1], 5)
                    self.assertTrue(ep.quality['recording_aborted'])
                    self.assertEqual(ep.quality['video_finalized'], not fails)
                    self.assertEqual(ep.quality['fatal_error'], None if quality_only else ep.error)
                    with recorder.h5py.File(ep.path, 'r') as f:
                        self.assertFalse(f.attrs['complete'])
                        self.assertEqual(f.attrs['video_finalized'], not fails)
                        self.assertEqual(f.attrs['error'], ep.error)
                        self.assertEqual(len(f['action']), 5)

    def test_cleanup_does_not_mask_failure(self):
        ep = self.record(abort='stream ended', quality_only=True, error=OSError('disk full'))
        self.assertFalse(ep.quality_only)
        self.assertIn('disk full', ep.error)
        self.assertIn('stream ended', ep.error)
        self.control.request_stop.assert_called_once()
        ep = self.record(abort='control error', count=0)
        self.assertEqual(ep.error, 'control error')
        self.control.request_stop.assert_called_once()
        self.writer.finish.assert_not_called()
        ep = self.record(close_error=EncoderFailure('pipe'))
        self.assertTrue(ep.quality_only)
        self.control.request_stop.assert_not_called()

    def test_storage_error_remains_fatal(self):
        ep = self.record(error=OSError('disk full'), close_error=EncoderFailure('teardown'))
        self.assertEqual(ep.error, 'disk full')
        self.assertFalse(ep.quality_only)
        self.control.request_stop.assert_called_once()
        self.assertTrue(ep.path.endswith('.aborted.hdf5'))

    def test_empty_discard_and_short_clip(self):
        for n, discard in ((0, True), (0, False), (1, False)):
            ep = self.record(count=n, discard=discard)
            self.assertTrue(ep.quality_only)
            self.assertTrue(ep.path.endswith('.aborted.hdf5'))
            self.writer.finish.assert_not_called()
        ep = self.record(discard=True)
        self.assertIsNone(ep.error)
        self.assertTrue(ep.quality['operator_discarded'])
        self.assertTrue(ep.quality['video_finalized'])
        self.assertFalse(ep.quality['recording_aborted'])
        self.assertEqual(self.writer.finish.call_args.args[1], 5)


if __name__ == '__main__':
    unittest.main()
