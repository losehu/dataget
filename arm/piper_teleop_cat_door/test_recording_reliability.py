"""Offline regression tests, with temporary HDF5 files and no network, CAN or camera access.

Run with the ARM Python environment from a checkout containing both arm/ and cat/.
For a separately staged Cat source directory set PIPER_CAT_SOURCE.
"""
import importlib.util
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import h5py
import numpy as np

HERE = Path(__file__).resolve().parent
CAT = Path(os.environ.get('PIPER_CAT_SOURCE', HERE.parent.parent / 'cat/piper_wired_node'))
sys.path.insert(0, str(HERE))
import recorder as arm
import remote_recorder as remote


def load(path):
    spec = importlib.util.spec_from_file_location('offline_' + path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cat = load(CAT / 'recorder.py')
with patch.dict(sys.modules, {'recorder': cat, 'local_capture': SimpleNamespace(local_event=Mock())}):
    local = load(CAT / 'local_recorder.py')
# Exercise staging and validation without requiring the separate video export dependencies.
with patch.dict(sys.modules, {k: Mock() for k in ('av', 'cv2', 'pyarrow', 'pyarrow.parquet')}):
    exporter = load(HERE / 'export_lerobot.py')


def sample(t):
    return dict(t=t, t_send=t + .002, state=np.ones(7), action=np.ones(7), leader=np.ones(7),
                state_times=np.full(4, t), leader_times=np.full(4, t), base_cmd_t=float('nan'))


class RecordingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = dict(connection_profile='usb_rndis', data_root=str(self.root),
                        fps=30, control_hz=120, width=32, height=32, max_image_action_skew_ms=20,
                        cameras=[dict(name='cam%d' % i, serial=str(i)) for i in range(3)])

    def test_duplicates_and_conflicts(self):
        sam = local.Samples()
        sam.add(sample(1.))
        self.assertIsNone(sam.live_from)
        sam.episode = SimpleNamespace(started=1., append_raw=Mock())
        sam.add(sample(2.))
        sam.add(sample(2.))
        sam.add(sample(1.))
        self.assertEqual(sam.duplicates, 2)
        self.assertAlmostEqual(sam.live_from, 2.002)
        self.assertEqual(sam.episode.append_raw.call_count, 1)
        with self.assertRaises(ValueError):
            sam.add(dict(sample(2.), action=np.zeros(7)))
        with self.assertRaises(ValueError):
            sam.add(sample(1.5))
        self.assertEqual(sam.live, 1)

    def test_pairing_only_waits_for_open_wifi_interval(self):
        for profile, diagnostic, age, bracket in [
                ('ethernet', False, .03, False), ('usb_rndis', False, .03, False),
                ('wifi', True, .03, False), ('wifi', False, .019, False),
                ('wifi', False, .301, False), ('wifi', False, .03, True)]:
            with self.subTest(profile=profile, diagnostic=diagnostic, age=age, bracket=bracket):
                ctrl = local.Samples(diagnostic, profile=profile, cfg=self.cfg)
                ctrl.episode = SimpleNamespace(started=0., append_raw=Mock(), stop=threading.Event())
                ctrl.add(sample(1. - age - .002))
                if bracket:
                    ctrl.add(sample(1.001))
                with patch.object(ctrl.arrived, 'wait_for') as wait:
                    self.assertAlmostEqual(ctrl.sample_before(1.)['t_send'], 1. - age)
                    wait.assert_not_called()
                with self.assertRaises(cat.QualityAbort):
                    ctrl.sample_before(.1)

    def test_legacy_pairing_ignores_backfill_even_when_it_arrives_late(self):
        ctrl = local.Samples(profile='wifi', cfg=self.cfg)
        ctrl.episode = SimpleNamespace(started=0., append_raw=Mock(), stop=threading.Event())
        ctrl.add(sample(.968))
        def arrive(*args, **kwargs):
            ctrl.history.append(dict(sample(.99), target_backfilled=True))
            return False
        with patch.object(ctrl.arrived, 'wait_for', side_effect=arrive):
            self.assertAlmostEqual(ctrl.sample_before(1.)['t_send'], .97)
        ctrl.add(sample(1.001))
        self.assertAlmostEqual(ctrl.sample_before(1.)['t_send'], .97)
        self.assertEqual(ctrl.pairing['recovered_frames'], 0)

    def test_wifi_pairing_deadline_and_finish(self):
        ctrl = local.Samples(profile='wifi', cfg=self.cfg)
        stop = threading.Event()
        ctrl.episode = SimpleNamespace(started=0., append_raw=Mock(), stop=stop,
                                       finish=lambda *a, **kw: stop.set())
        ctrl.add(sample(.968))
        with patch.object(ctrl.arrived, 'wait_for', return_value=False) as wait:
            self.assertAlmostEqual(ctrl.sample_before(1.)['t_send'], .97)
            self.assertEqual(wait.call_args.kwargs['timeout'], .025)
        self.assertEqual(ctrl.pairing['timeouts'], 1)
        self.assertEqual(ctrl.pairing['recovered_frames'], 0)
        self.assertAlmostEqual(local.Samples(profile='wifi', cfg=dict(self.cfg, fps=60)).wait_s, 1/60)

        service = local.LocalRecorder(None, 'wifi')
        service.samples, service.episode, service.request = ctrl, ctrl.episode, 'id'
        ctrl.wait_s = 2.  # Allow a slow scheduler. FINISH must wake the writer early.
        waiting = threading.Event()
        original_wait = ctrl.arrived.wait

        def wait_for_data(timeout):
            waiting.set()
            return original_wait(timeout)

        with patch.object(ctrl.arrived, 'wait', wait_for_data):
            writer = threading.Thread(target=ctrl.sample_before, args=(1.,))
            writer.start()
            self.assertTrue(waiting.wait(1))
            service.command({'type': 'FINISH', 'request': 'id'})
            writer.join(1)
            self.assertFalse(writer.is_alive())
        self.assertEqual(ctrl.pairing['timeouts'], 1)

    def test_wifi_late_whole_sample_preserves_real_gap_and_stale_base(self):
        cfg = dict(self.cfg, connection_profile='wifi', camera_backend='synthetic')
        ctrl = local.Samples(profile='wifi', cfg=cfg)
        ctrl.request_stop = Mock()
        ctrl.wait_s = 1.  # Avoid scheduling races on busy test hosts.
        waiting = threading.Event()
        original_wait = ctrl.arrived.wait

        def wait_for_data(timeout):
            waiting.set()
            return original_wait(timeout)

        def command(sent, value, base_age=.01):
            row = sample(sent - .002)
            return dict(row, action=np.full(7, value), base_cmd=np.full(3, value / 10),
                        base_cmd_t=row['t'] - base_age)

        cams = SimpleNamespace(counter_snapshot=lambda: {}, latest=lambda: {}, lock=threading.Lock(),
                               buffers={c['name']: [] for c in cfg['cameras']})
        with patch.object(ctrl.arrived, 'wait', wait_for_data):
            with cams.lock:
                ep = cat.Episode(cfg, 'late', cams, ctrl, episode_id=3)
                ctrl.episode = ep
                first, second = ep.started + .05, ep.started + .05 + 1/30
                ctrl.add(command(first - .030, 1))
                for i, stamp in enumerate((first, second)):
                    frame = dict(t=stamp, arrival_t=stamp+.01, number=i, clock_valid=True,
                                 device_ms=stamp*1000, domain='test', jpeg=b'offline')
                    for frames in cams.buffers.values():
                        frames.append(frame)
            self.assertTrue(waiting.wait(2))
            ctrl.add(command(first - .005, 2, base_age=.339))
            ctrl.add(command(second - .025, 3))
            ctrl.add(command(second + .003, 4))
            deadline = time.monotonic() + 2
            while ep.frames < 2 and not ep.done.is_set() and time.monotonic() < deadline:
                time.sleep(.002)
            ep.finish()
            self.assertTrue(ep.done.wait(2))
        self.assertIsNone(ep.error)
        stats = ep.quality['action_pairing']
        self.assertEqual(stats['recovered_frames'], 1)
        self.assertEqual(stats['timeouts'], 0)
        self.assertEqual(ep.quality['base_command_frames_stale'], 1)
        self.assertTrue(any('图像-动作时间差有 1 帧' in s for s in ep.quality['issues']))
        self.assertTrue(any('底盘手柄指令超龄 1 帧' in s for s in ep.quality['issues']))
        with h5py.File(ep.path) as f:
            np.testing.assert_allclose(f['action'][:, 0], [2, 3])
            np.testing.assert_allclose(f['base/command'][:, 0], [.2, .3])
            np.testing.assert_allclose(f['timing/control_sample_age'][:], [.005, .025])
            np.testing.assert_allclose(f['timing/control_monotonic'][:] -
                                       f['timing/base_command_monotonic'][:], [.339, .01])
            self.assertEqual(json.loads(f.attrs['quality_json'])['action_pairing'], stats)
        ctrl.request_stop.assert_not_called()

    def test_fps_and_age(self):
        for mod in (arm, cat):
            self.assertEqual(mod.classify_control_sample_age(.05, 0.), 'ok')
            with self.assertRaises(mod.QualityAbort):
                mod.classify_control_sample_age(.051, 0.)
            for stamps in ([1., 1.], [1., np.nan], [2., 1.], [1., 5., 4.]):
                with self.assertRaises(mod.QualityAbort):
                    mod.measured_fps(np.asarray(stamps))
            self.assertAlmostEqual(mod.measured_fps(np.arange(4)/30), 30)

    def test_wifi_keeps_stale_rows_but_does_not_relax_training_limits(self):
        ctrl = local.Samples()
        ctrl.request_stop = Mock()
        cfg = dict(self.cfg, connection_profile='wifi', clock_uncertainty_limit_ms=2.5,
                   transport='wired_udp_authenticated_v1', camera_backend='synthetic')
        cams = SimpleNamespace(counter_snapshot=lambda: {}, latest=lambda: {}, lock=threading.Lock(),
                               buffers={c['name']: [] for c in cfg['cameras']})
        with cams.lock:
            ep = cat.Episode(cfg, 'wifi', cams, ctrl, episode_id=1)
            ctrl.episode = ep
            ctrl.add(sample(ep.started + .006))
            for i in range(3):
                stamp = ep.started + .01 + i/30
                frame = dict(t=stamp, arrival_t=stamp+.01, number=i, clock_valid=True,
                             device_ms=stamp*1000, domain='test', jpeg=b'offline')
                for frames in cams.buffers.values():
                    frames.append(frame)
        deadline = time.monotonic() + 2
        while ep.frames < 3 and not ep.done.is_set() and time.monotonic() < deadline:
            time.sleep(.002)
        ep.finish()
        self.assertTrue(ep.done.wait(2))
        self.assertIsNone(ep.error)
        self.assertEqual(ep.quality['control_sample_stale_frames'], 1)
        self.assertTrue(any('图像-动作时间差' in s for s in ep.quality['issues']))
        with h5py.File(ep.path) as f:
            self.assertEqual(len(f['action']), 3)
            self.assertEqual(f.attrs['control_sample_age_limit_s'], .05)
            self.assertEqual(f.attrs['control_sample_hard_age_s'], .30)
            self.assertEqual(f.attrs['image_action_export_limit_ms'], 20)
            self.assertEqual(f.attrs['clock_uncertainty_limit_ms'], 8.)
            self.assertEqual(json.loads(f.attrs['config_json'])['clock_uncertainty_limit_ms'], 8.)
        self.assertEqual(cfg['clock_uncertainty_limit_ms'], 2.5)
        ctrl.request_stop.assert_not_called()

    def test_profile_cutoffs_and_quality_reports(self):
        path = self.root / 'synthetic.hdf5'
        with h5py.File(path, 'w') as f:
            f['control/t'] = [0., .024, .048]
            f['control/network_rtt_ms'] = [3., 3., 3.]
            f['control/network_clock_uncertainty_ms'] = [6., 6., 6.]
        for mod in (arm, cat):
            for profile in ('usb_rndis', 'ethernet', 'wifi', None):
                with self.subTest(profile=profile, module=mod.__name__):
                    cfg = dict(self.cfg, connection_profile=profile)
                    hard = mod.link_timing(profile)['control_sample_hard_age']
                    if profile == 'wifi':
                        self.assertEqual(mod.classify_control_sample_age(.3, hard), 'stale')
                    else:
                        with self.assertRaises(mod.QualityAbort):
                            mod.classify_control_sample_age(.051, hard)
                    with self.assertRaises(mod.QualityAbort):
                        mod.classify_control_sample_age(.301, hard)
                    report = mod.inspect_quality(path, cfg)
                    self.assertEqual(report['control_timing_gaps'], 0 if profile == 'wifi' else 2)
                    self.assertEqual(any('网络时钟映射' in s for s in report['issues']), profile != 'wifi')
                    if profile != 'wifi':
                        self.assertEqual(mod.clock_limit_ms(dict(cfg, clock_uncertainty_limit_ms=1)), 1)

    def test_cat_records_and_counts_history_recovered_targets(self):
        episode = cat.Episode.__new__(cat.Episode)
        episode.raw, episode.timeline, episode.cfg = queue.Queue(), None, {}
        rows = [dict(sample(n / 120), target_backfilled=n == 2) for n in (1, 2, 3)]
        rows.append(sample(4 / 120))  # an older ARM build sends no flag at all
        path = self.root / 'backfilled.hdf5'
        with h5py.File(path, 'w') as f:
            for row in rows:
                episode.raw.put(row)
            self.assertEqual(episode.drain_raw(f), 4)
            self.assertEqual(f['control/target_backfilled'][:].tolist(), [False, True, False, False])
        self.assertEqual(cat.inspect_quality(path, self.cfg)['target_backfilled_samples'], 1)

    def test_cat_synthetic_frames(self):
        # Keep the synthetic clock near zero even on a long-running host.
        # At > 2**20 seconds one float ULP exceeds the 7-place ms assertion.
        origin = time.monotonic()
        clock = SimpleNamespace(monotonic=lambda: time.monotonic() - origin + 100., sleep=time.sleep)
        patcher = patch.object(cat, 'time', clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        ctrl = local.Samples()
        ctrl.request_stop = Mock()
        cams = SimpleNamespace(counter_snapshot=lambda: {}, latest=lambda: {}, lock=threading.Lock(),
                               buffers={c['name']: [] for c in self.cfg['cameras']})
        # Hold the frame lock while populating deterministic synthetic timestamps.
        with cams.lock:
            ep = cat.Episode(self.cfg, 'test', cams, ctrl, episode_id=12)
            ctrl.episode = ep
            for i in range(5):
                stamp = ep.started + .01 + i / 30
                if i > 0:
                    ctrl.add(sample(stamp - .032))  # age 30 ms, issue blocks export
                frame = dict(t=stamp, arrival_t=stamp+.01, number=i, clock_valid=True,
                             device_ms=stamp*1000, domain='test', jpeg=b'offline')
                for frames in cams.buffers.values():
                    frames.append(frame)
        deadline = time.monotonic() + 2
        while ep.frames < 4 and not ep.done.is_set() and time.monotonic() < deadline:
            time.sleep(.002)
        ep.finish()
        self.assertTrue(ep.done.wait(2))
        self.assertIsNone(ep.error)
        self.assertEqual(ep.quality['startup_skipped_frames'], 1)
        self.assertTrue(any('图像-动作时间差' in s for s in ep.quality['issues']))
        self.assertAlmostEqual(ep.quality['control_cycle_age_ms']['max'], 32.)
        self.assertAlmostEqual(ep.quality['control_sample_age_ms']['max'], 30.)
        with h5py.File(ep.path) as f:
            self.assertTrue(f.attrs['quality_checked'])
            np.testing.assert_allclose(f['timing/control_sample_age'][:], .03)
        ctrl.request_stop.assert_not_called()

    def test_cat_camera_timeout_and_short_recording(self):
        for mod in (arm, cat):
            ctrl = Mock()
            cams = SimpleNamespace(counter_snapshot=lambda: {}, latest=lambda: {}, lock=threading.Lock(),
                                   buffers={c['name']: [] for c in self.cfg['cameras']})
            for idx, short in enumerate((True, False)):
                ep = mod.Episode(self.cfg, 'test', cams, ctrl, duration=.01 if short else None,
                                 episode_id=idx + (100 if mod is cat else 0))
                self.assertTrue(ep.done.wait(3))
                # A camera pairing fault ends the recording, never teleop.
                self.assertTrue(ep.quality_only)
                ctrl.request_stop.assert_not_called()
                self.assertIn('不足两帧' if short else '200 ms', ep.error)
                ctrl.reset_mock()

    def test_camera_faults_end_recording_not_teleop(self):
        # Invalid pair clock, camera read error and USB downgrade mid-recording.
        def downgraded():
            # USB 3 at START, then a mid-recording downgrade the loop rechecks.
            speed = 5000. if not calls else 480.
            calls.append(speed)
            return {c['name']: dict(usb_speed_mbps=speed) for c in self.cfg['cameras']}
        calls = []
        faults = [('时间戳无效', False, dict(latest=lambda: {}), {}),
                  ('摄像头错误', True, dict(latest=Mock(side_effect=RuntimeError('摄像头错误: gone'))), {}),
                  ('USB 3', True, dict(latest=downgraded), dict(require_usb3=True))]
        for mod in (arm, cat):
            for idx, (text, valid, cam_fields, extra) in enumerate(faults):
                with self.subTest(mod=mod.__name__, fault=text):
                    ctrl, calls[:] = Mock(), []
                    cams = SimpleNamespace(counter_snapshot=lambda: {}, lock=threading.Lock(),
                                           buffers={c['name']: [] for c in self.cfg['cameras']}, **cam_fields)
                    with cams.lock:
                        ep = mod.Episode(dict(self.cfg, **extra), 'test', cams, ctrl,
                                         episode_id=200 + idx + (10 if mod is cat else 0))
                        for i in range(3):
                            stamp = ep.started + .01 + i / 30
                            for frames in cams.buffers.values():
                                frames.append(dict(t=stamp, arrival_t=stamp, number=i, clock_valid=valid,
                                                   device_ms=0., domain='test', jpeg=b'x'))
                    self.assertTrue(ep.done.wait(3))
                    self.assertTrue(ep.quality_only, ep.error)
                    self.assertIn(text, ep.error)
                    ctrl.request_stop.assert_not_called()

    def test_alignment_limits_have_one_source(self):
        limits = cat.alignment_limits
        for cfg, expected in [({}, (20., 20.)),
                              (dict(max_camera_skew_ms=25, max_image_action_skew_ms=20), (20., 20.)),
                              (dict(max_camera_skew_ms=12, max_image_action_skew_ms=20), (12., 20.)),
                              (dict(max_camera_skew_ms=25, max_image_action_skew_ms=15), (15., 15.)),
                              (dict(max_camera_skew_ms=25, max_image_action_skew_ms=50), (20., 20.))]:
            with self.subTest(cfg=cfg):
                self.assertEqual(limits(cfg), expected)
                self.assertEqual(arm.alignment_limits(cfg), expected)
        for bad in (0, -1, float('nan'), float('inf'), 'x', None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                limits(dict(max_image_action_skew_ms=bad))
        # Pairing at the boundary: 20 ms groups pair, 20.5 ms groups are dropped.
        names = ['a', 'b', 'c']
        def group(skew):
            return {n: [dict(t=10. + skew*i/2000, number=1, clock_valid=True)] for i, n in enumerate(names)}
        camera = limits(dict(max_camera_skew_ms=25))[0] / 1000
        for mod in (arm, cat):
            self.assertIsNotNone(mod.CameraPairer(names, 9., 30, camera).take(group(20.)))
            self.assertIsNone(mod.CameraPairer(names, 9., 30, camera).take(group(20.5)))

    def test_combined_overflow_and_aborted_tail(self):
        ctrl = local.Samples()
        ctrl.request_stop = Mock()
        cams = SimpleNamespace(counter_snapshot=lambda: {}, latest=lambda: {}, lock=threading.Lock(),
                               buffers={c['name']: [] for c in self.cfg['cameras']})
        with cams.lock:
            ep = cat.Episode(self.cfg, 'test', cams, ctrl, episode_id=1)
            ctrl.episode = ep
            ep.raw = queue.Queue(maxsize=1)
            service = local.LocalRecorder(cams, 'usb_rndis')
            service.episode, service.samples, service.request = ep, ctrl, 'test'
            stamps = ep.started + .01 + np.asarray([0, 1, 3]) / 30
            # Last frame is 69 ms after the most recent command. The first
            # two good rows must survive even though they are below batch size.
            service.command(dict(type='SAMPLES', request='test', arm_dropped_control_samples=3,
                                 samples=[sample(t - .004) for t in stamps[:2]]))
            for i, stamp in enumerate(stamps):
                frame = dict(t=stamp, arrival_t=stamp+.01, number=i, clock_valid=True,
                             device_ms=stamp*1000, domain='test', jpeg=b'offline')
                for frames in cams.buffers.values():
                    frames.append(frame)
        self.assertTrue(ep.done.wait(3))
        self.assertTrue(ep.quality_only)
        self.assertIn('50 ms', ep.error)
        self.assertTrue(ep.path.endswith('.aborted.hdf5'))
        ctrl.request_stop.assert_not_called()
        status = service.status()
        self.assertEqual(status['frames'], 2)
        with h5py.File(ep.path) as f:
            self.assertEqual(len(f['action']), 2)
            self.assertFalse(f.attrs['complete'])
            self.assertEqual(f.attrs['control_sample_hard_age_s'], .05)
            self.assertEqual(f.attrs['image_action_export_limit_ms'], 20)
            quality = json.loads(f.attrs['quality_json'])
        self.assertEqual(quality, json.loads(Path(status['report']).read_text())['quality'])
        self.assertEqual(quality['dropped_control_samples'], 4)
        self.assertEqual(quality['arm_dropped_control_samples'], 3)
        arm.mark_arm_drops(quality, 3)
        self.assertEqual(quality['dropped_control_samples'], 4)
        self.assertIn('ARM 样本队列已满', str(quality['issues']))
        self.assertIn('本地录制样本队列已满', str(quality['issues']))
        with self.assertRaisesRegex(ValueError, 'No complete'):
            exporter.export(self.root/'raw', self.root/'export')

    def test_file_collision_preserves_other_recordings(self):
        raw = self.root/'raw'
        raw.mkdir()
        for offset, mod in enumerate((arm, cat)):
            for i, marker in enumerate(('partial', 'aborted')):
                idx = 1 + i + 10 * offset
                other = raw/('episode_%06d.%s.hdf5' % (idx, marker))
                other.write_bytes(b'prior recording')
                ctrl = Mock()
                cams = SimpleNamespace(counter_snapshot=lambda: {}, latest=lambda: {}, lock=threading.Lock(),
                                       buffers={c['name']: [] for c in self.cfg['cameras']})
                ep = mod.Episode(self.cfg, 'test', cams, ctrl, episode_id=idx, duration=.01)
                self.assertTrue(ep.done.wait(3))
                self.assertFalse(ep.quality_only)
                self.assertTrue(ep.quality['issues'])
                self.assertEqual(other.read_bytes(), b'prior recording')
                self.assertTrue(ep.path.endswith('.partial.hdf5'))
                self.assertTrue(Path(ep.path).exists())
                ctrl.request_stop.assert_called()
        with self.assertRaisesRegex(ValueError, 'No complete'):
            exporter.export(raw, self.root/'export')

    def _remote(self, report, *, broken=False, overflow=False, acquisition_error=None):
        clock = SimpleNamespace(offset=0., uncertainty=.001, local=float)
        link = SimpleNamespace(last_status={}, healthy=lambda: not broken, clock=clock)
        ctl = SimpleNamespace(lock=threading.Lock(), history=[], request_stop=Mock())
        started, go = threading.Event(), threading.Event()
        def send(msg):
            if msg['type'] == 'START':
                started.set()
                go.wait(2)
        cams = SimpleNamespace(capture_snapshot=lambda: {}, errors={}, send_record=send)
        with patch.object(remote, 'get_link', return_value=link), patch.object(remote, 'MOUNT', self.root):
            ep = remote.RemoteEpisode(self.cfg, 'test', cams, ctl, episode_id=1)
            self.assertTrue(started.wait(2))
            if overflow:
                ep.raw = queue.Queue(maxsize=2)
                for i in range(5):
                    ep.append_raw(sample(float(i)))
            path = str(remote.DATA/'raw/episode_000001.pending.hdf5')
            msg = dict(request=ep.request, started=0., path=path, frames=2, done=True,
                       report=str(remote.DATA/'status.json'))
            if report:
                (self.root/'status.json').write_text(json.dumps(
                    dict({'path': path, 'frames': 2, 'quality': {'issues': []}}, **report)))
            link.last_status = {'acquisition': {'record': msg, 'error': acquisition_error}}
            go.set()
            self.assertTrue(ep.done.wait(3))
        return ep, ctl.request_stop.called

    def test_remote_quality_and_storage(self):
        ep, stopped = self._remote(dict(error='不足两帧', quality_only=True))
        self.assertFalse(stopped)
        self.assertTrue(ep.quality['issues'])
        ep, stopped = self._remote(dict(error='disk full', quality_only=False))
        self.assertTrue(stopped)
        ep, stopped = self._remote(None, broken=True)
        self.assertTrue(stopped)

    def test_remote_report_unavailable(self):
        ep, stopped = self._remote(None)
        self.assertFalse(stopped)
        self.assertFalse(ep.quality['quality_checked'])
        self.assertTrue(ep.quality['issues'])

    def test_remote_incomplete_report_and_camera_fault(self):
        for report in [dict(error=None, quality={'issues': [], 'quality_checked': False}),
                       dict(error=None, quality={'issues': [], 'dropped_control_samples': 1}),
                       dict(error=None, request='previous recording'), dict(error=None, frames=3)]:
            ep, stopped = self._remote(report)
            self.assertFalse(stopped)
            self.assertTrue(ep.quality['issues'])
        ep, stopped = self._remote(None, acquisition_error='camera missing')
        self.assertFalse(stopped)
        self.assertTrue(ep.quality_only)
        self.assertIn('camera missing', ep.error)
        # The same camera fault on a broken link still stops control.
        ep, stopped = self._remote(None, broken=True, acquisition_error='camera missing')
        self.assertTrue(stopped)
        self.assertFalse(ep.quality_only)

    def test_remote_overflow(self):
        ep, stopped = self._remote(dict(error=None), overflow=True)
        self.assertFalse(stopped)
        self.assertEqual(ep.quality['dropped_control_samples'], 3)
        self.assertTrue(ep.quality['issues'])

    def test_export_rejects_report_and_timing_conflicts(self):
        raw = self.root/'raw'
        raw.mkdir()
        for idx, quality in enumerate([{'issues': [], 'dropped_control_samples': 1},
                                       {'issues': [], 'quality_checked': False},
                                       {'issues': [], 'fatal_error': 'camera timeout'},
                                       {'issues': []}]):
            with h5py.File(raw/('episode_%06d.hdf5' % (idx + 1)), 'x') as f:
                f.attrs.update(complete=True, review_status='accepted', quality_checked=True,
                               config_json=json.dumps(self.cfg), quality_json=json.dumps(quality))
                if idx == 3:
                    f['timing/action_sent_monotonic'] = [1., 1.033]
                    for cam in self.cfg['cameras']:
                        f['timing/'+cam['name']+'/capture_monotonic'] = [1.001, 1.034]
                    f['timing/control_sample_age'] = [.001, .021]
                    f['action'] = np.ones((2, 7))
        with self.assertRaisesRegex(ValueError, 'No complete'):
            exporter.export(raw, self.root/'export')

    def test_export_retry_and_safe_staging(self):
        raw = self.root/'raw'
        raw.mkdir()
        output = self.root/'export'
        old = self.root/'export.partial'
        old.mkdir()
        source = raw/'episode_000001.hdf5'
        with h5py.File(source, 'x') as f:
            f.attrs.update(complete=True, review_status='accepted', quality_checked=False,
                           config_json=json.dumps(self.cfg))
        with self.assertRaisesRegex(ValueError, 'No complete'):
            exporter.export(raw, output)
        with h5py.File(source, 'r+') as f:
            f.attrs['quality_checked'] = True
        with self.assertRaisesRegex(ValueError, 'No complete'):
            exporter.export(raw, output)
        with h5py.File(source, 'r+') as f:
            f.attrs['quality_json'] = json.dumps({'issues': []})
            f['action'] = np.zeros((2, 7))
            f['timing/action_sent_monotonic'] = [1., 1.033]
            for camera in self.cfg['cameras']:
                f['timing/' + camera['name'] + '/capture_monotonic'] = [1.001, 1.034]
        def write(files, stage):
            self.assertEqual(files, [source])
            (stage/'result').write_text('test')
        with patch.object(exporter, '_write_dataset', side_effect=OSError('failed')):
            with self.assertRaisesRegex(OSError, 'failed'):
                exporter.export(raw, output)
        self.assertEqual(set(self.root.iterdir()), {old, raw})
        with patch.object(exporter, '_write_dataset', side_effect=write):
            exporter.export(raw, output)
        self.assertTrue(old.exists())
        self.assertTrue((output/'result').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
