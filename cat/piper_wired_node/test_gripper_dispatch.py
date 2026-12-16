"""Offline Cat command checks. No CAN, network or hardware access."""
import struct
import unittest
from unittest.mock import Mock, patch

import wired_node as node


class GripperDispatchTest(unittest.TestCase):
    def test_only_the_local_config_can_raise_the_limit(self):
        path = Mock()
        path.read_text.side_effect = [FileNotFoundError(), '{}', '{"gripper_effort":5000}',
                                      '{"gripper_effort":5001}', '{"gripper_effort":true}']
        self.assertEqual(node.configured_gripper_limit(path), 500)
        self.assertEqual(node.configured_gripper_limit(path), 500)
        self.assertEqual(node.configured_gripper_limit(path), 5000)
        with self.assertRaises(ValueError):
            node.configured_gripper_limit(path)
        with self.assertRaises(ValueError):
            node.configured_gripper_limit(path)

    def setUp(self):
        self.state = node.GuardState(node.mp.get_context('spawn'))
        self.state.armed.value = True
        for lease in self.state.peer_until, self.state.control_until, self.state.ui_until:
            lease.value = 100.2

    def command(self, profile, effort, age=0., **kwargs):
        timing = node.route_timing({'connection_profile': profile})
        frames = [(cid, '00' * 8) for cid in (0x155, 0x156, 0x157)]
        frames.append((0x159, struct.pack('>iHBB', 43210, effort, 1, 0).hex()))
        msg = dict(frames=frames, sent=100.-age, offset=0., uncertainty=.0005,
                   operation='op', follow=True, request='test', gripper_limit=5000)
        with patch.object(node.time, 'monotonic', return_value=100.):
            return node.apply_command(None, self.state, node.FollowClockRecovery(timing),
                                      'op', msg, timing, **kwargs)[0]

    def test_sender_cannot_override_local_limit_on_any_transport(self):
        for profile in ('wifi', 'ethernet', 'usb_rndis'):
            with self.subTest(profile=profile), patch.object(node, 'send_can') as send:
                with self.assertRaisesRegex(ValueError, '0x159'):
                    self.command(profile, 5000)
                with self.assertRaisesRegex(ValueError, '0x159'):
                    self.command(profile, 5001, gripper_limit=5000)
                send.assert_not_called()
                self.assertTrue(self.command(profile, 5000, gripper_limit=5000)['ok'])
                send.assert_called_once()
                self.assertEqual(send.call_args.args[1][-1],
                                 (0x159, struct.pack('>iHBB', 43210, 5000, 1, 0)))

    def test_full_effort_obeys_transport_timing_and_lease(self):
        with patch.object(node, 'send_can') as send:
            late = node.route_timing({'connection_profile': 'wifi'})['command_age'] + .01
            self.assertEqual(self.command('wifi', 5000, late, gripper_limit=5000)['retry'], 'stale_skip')
            with self.assertRaises(node.RejectedCommandTime):
                self.command('usb_rndis', 5000, late, gripper_limit=5000)
            self.state.latched.value = True
            with self.assertRaisesRegex(ValueError, 'lease'):
                self.command('wifi', 5000, gripper_limit=5000)
            send.assert_not_called()


if __name__ == '__main__':
    unittest.main()
