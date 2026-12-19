"""Action provenance and signed skew on fixed 3-view training rows."""
import unittest
import h5py
import numpy as np

from action_alignment import inspect_actions


class Alignment(unittest.TestCase):
    def setUp(self):
        self.f = f = h5py.File('memory.h5', 'w', driver='core', backing_store=False)
        self.addCleanup(f.close)
        self.cfg = dict(cameras=[dict(name='cam%d'%i) for i in range(3)], connection_profile='wifi')
        sent = np.arange(3, dtype=float)/30 + 10.
        f.attrs['local_can_version'] = 1
        f['timing/action_sent_monotonic'] = sent
        f['local_can/commands/monotonic'] = sent
        f['control/cat_sent'] = np.sort(np.r_[sent, sent[1]-.005])
        f['control/target_backfilled'] = [False, True, False, False]
        for i in range(3):
            f['timing/cam%d/capture_monotonic'%i] = sent+.004

    def audit(self):
        report = dict(issues=[])
        inspect_actions(self.f, self.cfg, report, 3)
        return report

    def test_only_selected_backfill_is_fatal(self):
        self.assertEqual(self.audit()['issues'], [])
        self.f['control/target_backfilled'][2] = True
        report = self.audit()
        self.assertEqual(report['target_backfilled_frames'], 1)
        self.assertTrue(report['issues'])

    def test_check_each_camera_both_directions(self):
        self.f['timing/cam1/capture_monotonic'][0] -= .011
        self.f['timing/cam2/capture_monotonic'][2] += .020
        result = self.audit()
        views = result['view_action_skew_ms']
        self.assertEqual(len(result['issues']), 2)
        self.assertAlmostEqual(views['cam1']['min'], -7.)
        self.assertAlmostEqual(views['cam2']['max'], 24.)
        self.assertEqual(views['cam1']['first_invalid'], 0)
        self.assertEqual(views['cam2']['first_invalid'], 2)

    def test_missing_bad_clock_and_orphan_action(self):
        for key in ['control/target_backfilled','timing/cam1/capture_monotonic','local_can/commands/monotonic']:
            data = self.f[key][:]
            del self.f[key]
            self.assertTrue(self.audit()['issues'])
            self.f[key] = data
        self.f['timing/cam1/capture_monotonic'][0] = np.nan
        self.assertTrue(self.audit()['issues'])

    def test_honor_stricter_limit_and_cap_looser_config(self):
        self.cfg['max_image_action_skew_ms'] = 3
        self.assertTrue(self.audit()['issues'])
        self.cfg['max_image_action_skew_ms'] = 50
        self.f['timing/cam2/capture_monotonic'][2] += .018
        self.assertTrue(self.audit()['issues'])
