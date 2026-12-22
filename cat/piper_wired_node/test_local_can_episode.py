"""Exercise the Cat training writer with synthetic images and a private in-memory CAN feed."""
from collections import deque
import json
import struct
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

import can_timeline
from can_record_feed import HEADER
from local_recorder import LocalRecorder, Samples
from recorder import Episode, h5py


class Feed:
    def __init__(self):
        self.packets = deque()
        self.eof = self.closed = False

    def send(self, stamp, kind, payload):
        self.packets.append(HEADER.pack(stamp, kind) + payload)

    def recv(self, size):
        if self.packets:
            return self.packets.popleft()[:size]
        if self.eof:
            return b''
        raise BlockingIOError()

    def setblocking(self, value):
        assert not value

    def close(self):
        self.closed = True


def command(i, kind):
    width = 20000 + i * 100
    if kind == 0x155:
        joints = [1000 * (j - 3) + i * 10 for j in range(6)]
        data = struct.pack('>6i', *joints)
        labels = np.deg2rad(np.array(joints) / 1000.)
    else:
        positions = [32610 + 40 * j + i * 3 for j in range(6)]
        data = b''.join(struct.pack('>H', p) + bytes.fromhex('7ff1009007ff') for p in positions)
        labels = np.array(positions) * 25. / 65535 - 12.5
    return data + struct.pack('>iHBB', width, 500, 1, 0), np.r_[labels, width / 1e6]


class LocalCanEpisode(unittest.TestCase):
    def test_independent_feedback_groups_across_exposure(self):
        # Reconstruct the four packet offsets around episode 129 frame 465.
        # Only the newer J1/J2 packet was already present at exposure.
        feed = Feed()
        initial = [25.09386, 24.94003, 24.74808, 24.24521]
        following = [-.09033, .02716, .15339, .26675]
        for j, delay in enumerate(initial):
            feed.send(10 - delay / 1000, 0x2A5+j, bytes(8))
        feed.send(10 - .003717, 0x155, bytes(32))
        for j, delay in enumerate(following):
            feed.send(10 + delay / 1000, 0x2A5+j, struct.pack('>ii', 1000, 0))
        with patch.object(can_timeline, 'connect_feed', return_value=feed), can_timeline.CanTimeline() as reader:
            row = reader.sample_before(10.)
            ages = (10 - np.array(row['state_times'])) * 1000
            np.testing.assert_allclose(ages, [.09033] + initial[1:])
            np.testing.assert_allclose(row['state'], [np.pi/180] + [0.]*6)
            self.assertLess(max(ages), 25.)

    def record(self, kind=0x155, fault=None, *, local_base=False, control_stream=False, independent=False):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        cfg = dict(data_root=folder.name, fps=30, control_hz=120, width=32, height=32,
                   max_image_action_skew_ms=20, connection_profile='wifi', camera_backend='synthetic',
                   cameras=[dict(name='cam%d' % n, serial=str(n)) for n in range(3)])
        cfg["independent_recording"] = independent
        if local_base:
            cfg.update(base_command_source='cat_local', base_command_required=True,
                       base_command_max_age_s=.3, base_command_control_stream=control_stream)
        cameras = SimpleNamespace(lock=threading.Lock(), counter_snapshot=lambda: {},
                                  buffers={c['name']: [] for c in cfg['cameras']})
        ctrl = Samples(profile='wifi', cfg=cfg, local_can=True)
        ctrl.request_stop = Mock()
        feed = Feed()
        # Drive the real writer synchronously so ARM arrivals depend on frame
        # count rather than thread scheduling or a wall-clock sleep.
        with patch.object(threading.Thread, 'start'):
            ep = Episode(cfg, 'offline', cameras, controller=ctrl, episode_id=7)
        if local_base:
            # Use a recent, completed time range to replay a real ring offline too.
            ep.started -= .5
        ctrl.episode = ep
        service = LocalRecorder(cameras, 'wifi')
        service.request, service.samples, service.episode = 'x', ctrl, ep
        rows, feedback, stamps, payloads = [], [], [], []
        for i in range(13):
            sent = ep.started + .012 + i / 120.
            joints = [200 * (j - 2) - i * 10 for j in range(6)]
            width = 9000 + i * 100
            if fault != 'old_feedback' or i not in (5, 6, 7):
                packets = [struct.pack('>ii', *joints[j:j+2]) for j in (0, 2, 4)]
                packets.append(struct.pack('>i4x', width))
                for j, data in enumerate(packets):
                    stamp = sent - .001 + j * .0001
                    feed.send(stamp, 0x2A5 + j, data)
                    stamps.append(stamp)
            feedback.append(np.r_[np.deg2rad(np.array(joints) / 1000.), width / 1e6])
            if fault == 'old_action' and i in (5, 6, 7):
                continue
            data, action = command(i, kind)
            if fault != 'three_lost' or i not in (5, 6, 7):
                feed.send(sent, kind, data)
            payloads.append(data.ljust(56, b'\0'))
            if fault == 'missing_arm' and i == 7:
                continue
            t = sent - .002
            key = sent
            if i == 7 and fault == 'wrong_stamp':
                key = float(np.nextafter(sent, np.inf))
            if i == 7 and fault == 'wrong_action':
                action[0] += .1
            age = .339 if fault == 'old_base' and i == 7 else .01
            rows.append(dict(t=t, t_send=sent + .004, cat_sent=key,
                             target_backfilled=((fault == 'history' and i == 7) or
                                                (fault == 'three_lost' and i in (5, 6, 7))),
                             action=action, state=np.full(7, -2.), state_times=np.full(4, t),
                             leader=np.full(7, i), leader_times=np.full(4, t-.001),
                             leader_raw=np.full(7, -i), leader_hold=i == 3,
                             leader_link_response=t-.003, gripper_saturated=i == 7,
                             base_cmd=[.01*i, -.01*i, .1], base_cmd_t=t-age))
        # The clock-mapped t_send of the correct cycle is AFTER the anchor.
        # Only the original Cat timestamp can recover the right metadata.
        for i in range(3):
            anchor = ep.started + .012 + (3 + 4*i) / 120. + .003
            for name, frames in cameras.buffers.items():
                delta = -.006 if name == 'cam1' and fault in ('earlier_view', 'late_view') else 0
                if name == 'cam2' and fault == 'phase_offset':
                    delta = .0165  # Free-running camera, half a frame behind.
                frames.append(dict(t=anchor + delta, arrival_t=anchor+max(0, delta)+.01, number=i, clock_valid=True,
                                   device_ms=anchor*1000, domain='synthetic', jpeg=b'offline'))
        if not independent:
            ctrl.add(rows[0])
        late = deque()
        if fault in ('late_local', 'late_view'):
            # Deliver the final two cycles only after the image was written.
            for _ in range(10):
                late.appendleft(feed.packets.pop())

        def latest():
            if fault == 'disconnect' and ep.frames:
                feed.eof = True
            if ep.frames == 3 and not ep.stop.is_set():
                if fault == 'seal':
                    service.command(dict(type='SEAL', request='x'))
                    return {}
                if ep.frames == 3 and late:
                    feed.packets.extend(late)
                    late.clear()
                for row in ([] if independent else rows[1:]):
                    ctrl.add(row)
                ep.finish()
            return {}

        cameras.latest = latest
        if fault == 'seal':
            def send_tail(timeout):
                self.assertEqual(service.status()['sealed_key'], rows[11]['cat_sent'])
                service.command(dict(type='SAMPLES', request='x', samples=rows[1:12]))
                service.command(dict(type='FINISH', request='x'))
                return ep.stop.is_set()
            ep.stop.wait = send_tail
        with patch.object(can_timeline, 'connect_feed', return_value=feed):
            ep.run()
        self.assertTrue(ep.done.is_set())
        self.assertTrue(feed.closed)
        ctrl.request_stop.assert_not_called()
        self.rows, self.feedback, self.stamps, self.payloads = rows, np.array(feedback), stamps, payloads
        return ep

    def test_reject_mixed_version_history_and_choose_before_all_views(self):
        ep = self.record(fault='history')
        self.assertTrue(ep.quality_only)
        self.assertIn('历史补发', ep.error)
        ep = self.record(fault='earlier_view')
        self.assertEqual(ep.quality['issues'], [])
        self.assertAlmostEqual(ep.quality['view_command_skew_ms']['cam1']['max'], 5.33333, places=3)
        with h5py.File(ep.path) as f:
            np.testing.assert_array_equal(f['leader/qpos'][:][:, 0], [2, 6, 10])

    def test_late_arrivals_cannot_reselect_action_after_first_view(self):
        ep = self.record(fault='late_view')
        self.assertEqual(ep.quality['issues'], [])
        with h5py.File(ep.path) as f:
            np.testing.assert_array_equal(f['leader/qpos'][:][:, 0], [2, 6, 10])
            self.assertTrue(np.all(f['timing/action_sent_monotonic'][:] <=
                                   f['timing/cam1/capture_monotonic'][:]))

    def test_three_lost_targets_expose_real_gap_even_with_intent_history(self):
        ep = self.record(fault='three_lost')
        self.assertEqual(ep.quality['target_backfilled_samples'], 3)
        self.assertEqual(ep.quality['target_backfilled_frames'], 0)
        self.assertEqual(ep.quality['issues'], [])
        self.assertEqual(ep.quality['command_skew_over_limit_frames'],1)
        self.assertEqual(ep.quality['image_feedback_skew_ms']['invalid'],0)
        with h5py.File(ep.path) as f:
            self.assertEqual(len(f['local_can/commands/monotonic']), 10)
            self.assertAlmostEqual(f['timing/control_sample_age'][1], .028)
            np.testing.assert_array_equal(f['leader/qpos'][:][:, 0], [3, 4, 11])

    def test_bad_feedback_and_label_are_rejected(self):
        from action_alignment import inspect_actions
        for key in ('action','observations/qpos','timing/action_feedback_monotonic',
                    'timing/state_source_monotonic','original_command','timing/cam2/capture_monotonic'):
            ep = self.record()
            with h5py.File(ep.path,'r+') as f:
                cfg = json.loads(f.attrs['config_json'])
                data=f[key][:]
                data[0] -= .03
                f[key][:]=data
                report = {'issues':[]}
                inspect_actions(f,cfg,report,3)
                self.assertTrue(report['issues'],key)

    def test_independent_recording(self):
        from action_alignment import inspect_actions
        for kind in (0x155,0x15a):
            with self.subTest(kind=kind), patch('base_local.Reader') as reader:
                reader.return_value.samples.side_effect = lambda stamps: [
                    ((.4,-.2,0.),t-.001) for t in stamps]
                ep = self.record(kind, 'late_local', local_base=True, independent=True)
                self.assertIsNone(ep.error)
                self.assertEqual(ep.quality['issues'],[])
                self.assertEqual(ep.quality['recording_mode'],'cat_independent_v1')
                with h5py.File(ep.path,'r+') as f:
                    self.assertNotIn('control/t',f)
                    self.assertNotIn('leader/qpos',f)
                    np.testing.assert_array_equal(f['action'][:], f['observations/qpos'][:][[1,2,2]])
                    np.testing.assert_allclose(f['base/command'][:],[[.4,-.2,0.]]*3)
                    self.assertEqual(len(f['local_can/commands/monotonic']),13)
                    data=f['original_command'][:]
                    data[1,0]+=.1
                    f['original_command'][:]=data
                    report={'issues':[]}
                    inspect_actions(f,json.loads(f.attrs['config_json']),report,3)
                    self.assertTrue(report['issues'])

    def test_direct_base_uses_actual_can_time_even_on_late_realign(self):
        for stream in (False, True):
            with self.subTest(stream=stream), patch('base_local.Reader') as reader:
                reader.return_value.samples.side_effect = lambda stamps: [
                    ((.4, -.2, 0.), t-.001) for t in stamps]
                ep = self.record(fault='late_local', local_base=True, control_stream=stream)
                self.assertIsNone(ep.error)
                self.assertEqual(ep.quality['issues'], [])
                self.assertEqual(ep.quality['base_command_source'], 'cat_local')
                self.assertAlmostEqual(ep.quality['base_command_age_ms']['max'], 1., places=3)
                with h5py.File(ep.path, 'r') as f:
                    np.testing.assert_allclose(f['base/command'][:], [[.4, -.2, 0.]] * 3)
                    np.testing.assert_allclose(f['timing/base_command_monotonic'][:],
                                               f['timing/action_sent_monotonic'][:] - .001)
                    self.assertTrue((f['timing/base_command_monotonic'][:] >
                                     f['timing/control_monotonic'][:]).all())
                    self.assertEqual('control/base_cmd' in f, stream)
                    if stream:
                        np.testing.assert_allclose(f['control/base_cmd'][:][:, 0], .4)
                        np.testing.assert_allclose(f['control/base_cmd_t'][:], f['control/cat_sent'][:] - .001)

    def test_direct_base_never_falls_back_to_host(self):
        for age in (.319, -.04, float('nan')):
            with self.subTest(age=age), patch('base_local.Reader') as reader:
                reader.return_value.samples.side_effect = lambda stamps: [
                    ((.4, -.2, 0.), t-age) if np.isfinite(age) else ((age, age, age), age)
                    for t in stamps]
                ep = self.record(local_base=True)
                self.assertIsNone(ep.error)
                self.assertTrue(any('手柄' in issue for issue in ep.quality['issues']))
                if age > .3:
                    self.assertEqual(ep.quality['base_command_frames_stale'], 3)
                if not np.isfinite(age):
                    self.assertEqual(ep.quality['base_command_frames_missing'], 3)

    def test_required_direct_base_rejects_only_the_start(self):
        cameras = SimpleNamespace(cfg=dict(base_command_source='cat_local', base_command_required=True))
        with patch('base_local.Reader') as reader:
            reader.return_value.status.return_value = dict(fresh=False, state='offline')
            service = LocalRecorder(cameras, 'wifi')
            for source in (None, 'cat_local'):
                request = ('x' if source else 'y') * 32
                service.command(dict(type='START', request=request, cfg=dict(
                    base_command_source=source, base_command_required=False)))
                self.assertTrue(service.status()['start_rejected'])
                self.assertIsNone(service.episode)
                for kind in ('SAMPLES','FINISH','DISCARD'):
                    service.command(dict(type=kind, request=request))
                self.assertEqual(service.status()['request'], request)
            reader.return_value.status.return_value = dict(fresh=True, age_ms=8, state='live')
            self.assertIsNone(service.check_base(dict(base_command_source='cat_local'),False))
            self.assertTrue(service.base_status()['ready'])
            service.close()

    def test_seal_admits_delayed_host_tail_and_late_local_is_realigned(self):
        for fault in ('seal', 'late_local'):
            with self.subTest(fault=fault):
                ep = self.record(fault=fault)
                self.assertIsNone(ep.error)
                self.assertEqual(ep.quality['issues'], [])
                self.assertEqual(ep.quality['local_can']['realigned_frames'], int(fault == 'late_local'))
                with h5py.File(ep.path, 'r') as f:
                    np.testing.assert_allclose(f['observations/qpos'][:], self.feedback[[3,7,11]])
                    np.testing.assert_array_equal(f['leader/qpos'][:][:,0], [3,7,11])
                    np.testing.assert_allclose(f['timing/control_sample_age'][:], .003)

    def test_gripper_feedback_requires_travel_mode(self):
        for mode in (1, 4):
            with self.subTest(mode=mode), self.assertRaisesRegex(can_timeline.QualityAbort, '行程模式'):
                can_timeline.position([bytes(8)]*3 + [bytes(7)+bytes([mode])])

    def test_delayed_arm_metadata_matches_cat_cycle_in_both_command_modes(self):
        for kind in (0x155, 0x15A):
            with self.subTest(kind=kind):
                ep = self.record(kind)
                self.assertIsNone(ep.error)
                self.assertTrue(ep.path.endswith('.pending.hdf5'))
                self.assertEqual(ep.quality['issues'], [])
                self.assertEqual(ep.quality['local_can']['feedback_packets'], 52)
                self.assertEqual(ep.quality['local_can']['command_batches'], 13)
                self.assertEqual(ep.quality['local_can']['host_metadata_matched_frames'], 3)
                chosen = [3, 7, 11]
                with h5py.File(ep.path, 'r') as f:
                    self.assertTrue(f.attrs['complete'])
                    self.assertTrue(f.attrs['quality_checked'])
                    self.assertEqual(json.loads(f.attrs['quality_json'])['local_can'], ep.quality['local_can'])
                    sent = np.array([r['cat_sent'] for r in self.rows])
                    np.testing.assert_array_equal(f['local_can/commands/monotonic'][:], sent)
                    np.testing.assert_array_equal(f['local_can/commands/first_id'][:], np.full(13, kind))
                    np.testing.assert_array_equal(f['local_can/feedback/monotonic'][:], self.stamps)
                    self.assertEqual(f['local_can/commands/payload'][:].tobytes(), b''.join(self.payloads))
                    np.testing.assert_array_equal(f['control/cat_sent'][:], sent)
                    np.testing.assert_array_equal(f['control/t_send'][:], sent+.004)
                    np.testing.assert_array_equal(f['timing/action_sent_monotonic'][:], sent[chosen])
                    np.testing.assert_allclose(f['timing/control_sample_age'][:], .003, atol=1e-8)
                    np.testing.assert_allclose(f['observations/qpos'][:], self.feedback[chosen])
                    np.testing.assert_array_equal(f['timing/state_source_monotonic'][:],
                                                  np.array(self.stamps).reshape(-1, 4)[chosen])
                    np.testing.assert_array_equal(f['action'][:], f['observations/qpos'][:][[1,2,2]])
                    np.testing.assert_array_equal(f['timing/action_feedback_monotonic'][:],
                                                  f['timing/state_source_monotonic'][:][[1,2,2]])
                    for src, dest in [('action', 'original_command'), ('leader', 'leader/qpos'),
                                      ('leader_raw', 'leader/raw_qpos'), ('base_cmd', 'base/command'),
                                      ('t', 'timing/control_monotonic'), ('leader_hold', 'timing/leader_hold'),
                                      ('leader_times', 'timing/leader_source_monotonic'),
                                      ('leader_link_response', 'timing/leader_link_response'),
                                      ('base_cmd_t', 'timing/base_command_monotonic'),
                                      ('gripper_saturated', 'timing/gripper_target_saturated')]:
                        np.testing.assert_allclose(f[dest][:], [self.rows[i][src] for i in chosen],
                                                   rtol=0, atol=1e-7, err_msg=dest)
                    self.assertNotIn('control/base_cmd', f)

    def test_disconnect_and_unmatched_arm_cycle_prevent_publication(self):
        for fault, issue in [('disconnect', '通道中断'), ('missing_arm', '找不到同一次下发'),
                             ('wrong_stamp', '找不到同一次下发'), ('wrong_action', '目标与对应的主机')]:
            with self.subTest(fault=fault):
                ep = self.record(fault=fault)
                self.assertTrue(ep.quality_only, ep.error)
                self.assertIn(issue, ep.error)
                self.assertTrue(ep.quality['issues'])
                self.assertIsNone(ep.quality['fatal_error'])
                self.assertTrue(ep.path.endswith('.aborted.hdf5'))
                with h5py.File(ep.path, 'r') as f:
                    self.assertFalse(f.attrs.get('complete', False))

    def test_half_frame_camera_phase_stays_within_the_feedback_limit(self):
        ep = self.record(fault='phase_offset', independent=True)
        self.assertIsNone(ep.error)
        self.assertEqual(ep.quality['issues'], [])
        self.assertLess(ep.quality['image_feedback_skew_ms']['max'], 20.)
        with h5py.File(ep.path, 'r') as f:
            views = np.array([f['timing/cam%d/capture_monotonic' % i][:] for i in range(3)])
            anchors = f['timing/anchor_monotonic'][:]
            np.testing.assert_allclose(anchors, views[0] + .00825, rtol=0, atol=1e-6)
            # Commands still have to precede every view.
            np.testing.assert_array_equal(f['timing/action_cutoff_monotonic'][:], views.min(axis=0))
            self.assertTrue(np.all(f['timing/action_sent_monotonic'][:] <= views.min(axis=0)))
            source = f['timing/state_source_monotonic'][:]
            self.assertTrue(np.all(source <= anchors[:, None]))
            # The original anchor would have exceeded the limit on the late view.
            stamps = np.array(self.stamps).reshape(-1, 4)
            before = np.array([stamps[stamps[:, 0] <= t][-1] for t in views[0]])
            self.assertTrue(np.all(views[2][:, None] - before[:, :1] > .020))

    def test_real_gaps_never_borrow_the_closer_future_sample(self):
        for fault, issue in [('old_action', '图像-动作时间差'), ('old_feedback', '图像-关节反馈时间差'),
                             ('old_base', '底盘手柄指令超龄')]:
            with self.subTest(fault=fault):
                ep = self.record(fault=fault)
                self.assertIsNone(ep.error)
                if fault == 'old_action':
                    self.assertEqual(ep.quality['issues'], [])
                    self.assertEqual(ep.quality['command_skew_over_limit_frames'],1)
                else:
                    self.assertTrue(any(issue in s for s in ep.quality['issues']), ep.quality['issues'])
                with h5py.File(ep.path, 'r') as f:
                    anchors = f['timing/anchor_monotonic'][:]
                    self.assertTrue(np.all(f['timing/action_sent_monotonic'][:] <= anchors))
                    self.assertTrue(np.all(f['timing/state_source_monotonic'][:] <= anchors[:, None]))
                    if fault == 'old_action':
                        self.assertAlmostEqual(f['timing/control_sample_age'][1], .028)
                    elif fault == 'old_feedback':
                        np.testing.assert_allclose(f['observations/qpos'][1], self.feedback[4])
                    else:
                        self.assertEqual(ep.quality['base_command_frames_stale'], 1)


if __name__ == '__main__':
    unittest.main()
