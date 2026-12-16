"""Offline gripper command checks. No CAN device or network connection is opened."""
import struct
import unittest
from unittest.mock import Mock

import numpy as np

import hardware
from mit_assist import MitAssist
from wired_common import validate_frames


def gripper_frame(effort, width=43210, enabled=1, zero=0):
    return [[0x159, struct.pack('>iHBB', width, effort, enabled, zero).hex()]]


class GripperEffortTest(unittest.TestCase):
    def test_check_before_home_with_legacy_and_new_cats(self):
        hardware.check_gripper_effort({'gripper_effort': 500}, {})
        cfg = {'gripper_effort': 5000}
        hardware.check_gripper_effort(cfg, {'gripper_limit': 5000})
        for metadata in ({}, {'gripper_limit': 4999}):
            with self.subTest(metadata=metadata), self.assertRaisesRegex(RuntimeError, 'LubanCat'):
                hardware.check_gripper_effort(cfg, metadata)

    def test_invalid_values_cannot_raise_the_protocol_maximum(self):
        for invalid in (-1, 5001, 5000., True, '5000', None):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    hardware.check_gripper_effort({'gripper_effort': invalid}, {'gripper_limit': 5000})
                with self.assertRaises(ValueError):
                    validate_frames(gripper_frame(500), gripper_limit=invalid)

    def test_position_and_mit_send_the_same_gripper_command(self):
        target = np.array([0., .1, -.1, 0., 0., 0., .04321])
        for effort in (500, 5000):
            cfg = dict(gripper_effort=effort, mit_assist=dict(
                kp=4, kd=.35, deadband_deg=1, gain_nm_per_deg=.5, max_torque_nm=5))
            for mode in ('position', 'mit'):
                with self.subTest(effort=effort, mode=mode):
                    bus = Mock(spec=hardware.RemoteBus)
                    bus.send_batch.return_value = True
                    if mode == 'position':
                        applied = hardware.command_target(bus, target, cfg, follow=True)
                    else:
                        applied = MitAssist(cfg).command(bus, target, target, 1., cfg, follow=True)
                    bus.send_batch.assert_called_once()
                    frames, = bus.send_batch.call_args.args
                    self.assertEqual(frames[-1][0], 0x159)
                    self.assertEqual(struct.unpack('>iHBB', frames[-1][1]), (43210, effort, 1, 0))
                    self.assertEqual(applied[6], target[6])
                    wire = [[cid, data.hex()] for cid, data in frames]
                    self.assertEqual(validate_frames(wire, gripper_limit=effort), frames)

    def test_effort_obeys_the_configured_limit(self):
        for limit, accepted in ((500, (0, 500)), (5000, (0, 500, 5000))):
            for effort in accepted:
                with self.subTest(limit=limit, effort=effort):
                    validate_frames(gripper_frame(effort), gripper_limit=limit)
            with self.assertRaises(ValueError):
                validate_frames(gripper_frame(limit + 1), gripper_limit=limit)

    def test_larger_effort_limit_does_not_relax_other_fields(self):
        for invalid in (dict(width=-1), dict(width=100001), dict(enabled=0),
                        dict(enabled=2), dict(zero=0xAE)):
            with self.subTest(**invalid), self.assertRaises(ValueError):
                validate_frames(gripper_frame(5000, **invalid), gripper_limit=5000)


if __name__ == '__main__':
    unittest.main()
