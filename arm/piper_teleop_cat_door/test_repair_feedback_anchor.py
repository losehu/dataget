"""Repair a synthetic board recording whose third camera runs half a frame late."""
import json
from pathlib import Path
import tempfile
import unittest

import h5py
import numpy as np

import repair_feedback_anchor as repair
from action_alignment import FEEDBACK_LABEL

N = 6


class RepairFeedbackAnchor(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root/'archive/LubanCat_live_1/raw/episode_000001.hdf5'
        self.source.parent.mkdir(parents=True)
        self.output = self.root/'fixed/LubanCat_live_1/raw/episode_000001.hdf5'
        base = 100. + np.arange(N)/30
        stamps = np.arange(99.9, 100.4, .005)
        ids = np.tile(repair.FEEDBACK_IDS, len(stamps))
        times = np.repeat(stamps, 4)
        payload = np.zeros((len(times), 2), '>i4')
        payload[:, 0] = np.repeat(np.arange(len(stamps))*100, 4)
        payload[ids != 0x2A8, 1] = -payload[ids != 0x2A8, 0]
        self.capture = [base+.0042, base+.0042, base+.0207]
        with h5py.File(self.source, 'w') as f:
            f['local_can/feedback/first_id'] = ids.astype('uint16')
            f['local_can/feedback/monotonic'] = times
            f['local_can/feedback/payload'] = payload.view('u1').reshape(-1, 8)
            for i, stamp in enumerate(self.capture):
                f['timing/cam%d/capture_monotonic' % i] = stamp
                f['observations/images/cam%d' % i] = np.arange(10, dtype='u1')
            state_times, state = repair.select(f, self.capture[0])
            following = np.minimum(np.arange(N)+1, N-1)
            f['timing/anchor_monotonic'] = self.capture[0]
            f['timing/state_source_monotonic'] = state_times
            f['timing/action_feedback_monotonic'] = state_times[following]
            f['observations/qpos'] = state.astype('f4')
            f['action'] = state.astype('f4')[following]
            f['timing/action_sent_monotonic'] = base
            f['timing/action_cutoff_monotonic'] = self.capture[0]
            f['timing/control_sample_age'] = self.capture[0]-base
            f['original_command'] = np.zeros((N, 7), 'f4')
            f['local_can/commands/monotonic'] = base
            f['local_can/commands/first_id'] = np.full(N, 0x155, 'uint16')
            f['local_can/commands/payload'] = np.zeros((N, 56), 'u1')
            cfg = dict(cameras=[dict(name='cam%d' % i) for i in range(3)], max_image_action_skew_ms=20)
            f.attrs.update(complete=True, local_can_version=1, action_source=FEEDBACK_LABEL,
                           review_status='accepted', recording_mode='cat_independent_v1',
                           retained_with_issues=True, config_json=json.dumps(cfg))
            issues = repair.audit(f)['issues']
            self.assertEqual(len(issues), 1)
            f.attrs['quality_json'] = json.dumps(dict(issues=issues+['另一问题'], image_command_skew_ms={}))

    def test_repaired_copy_passes_and_source_is_untouched(self):
        self.assertTrue(repair.affected(self.source))
        before = self.source.read_bytes()
        row = repair.repair(self.source, self.output)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(row['issues'], ['另一问题'])  # Unrelated findings survive.
        self.assertLess(row['feedback_skew_ms'], 20)
        self.assertFalse(repair.affected(self.output))
        with h5py.File(self.source) as a, h5py.File(self.output) as b:
            self.assertEqual(repair.audit(b)['issues'], [])
            self.assertTrue(b.attrs['retained_with_issues'])
            np.testing.assert_allclose(b['timing/anchor_monotonic'][:], self.capture[0]+.00825)
            self.assertFalse(np.array_equal(a['observations/qpos'][:], b['observations/qpos'][:]))
            changed = {'timing/anchor_monotonic', 'timing/state_source_monotonic', 'timing/control_sample_age',
                       'timing/action_feedback_monotonic', 'observations/qpos', 'action'}

            def compare(name, item):
                if isinstance(item, h5py.Dataset) and name not in changed:
                    np.testing.assert_array_equal(item[()], b[name][()], err_msg=name)
            a.visititems(compare)
        with self.assertRaises(FileExistsError):
            repair.repair(self.source, self.output)

    def test_unreproducible_state_leaves_no_output(self):
        with h5py.File(self.source, 'r+') as f:
            f['observations/qpos'][2, 0] += .01
        with self.assertRaises(ValueError):
            repair.repair(self.source, self.output)
        self.assertEqual(list(self.output.parent.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
