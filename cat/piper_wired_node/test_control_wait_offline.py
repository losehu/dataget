"""Deterministic control and watchdog timing tests. No network or CAN devices."""
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import wired_node as node


class ProbeLock:
    def __init__(self):
        self.entries = 0
        self.held = False
        self.on_enter = lambda: None

    def __enter__(self):
        self.entries += 1
        self.on_enter()
        self.held = True

    def __exit__(self, *args):
        self.held = False


class ControlWaitTest(unittest.TestCase):
    def setUp(self):
        self.now = 100.
        self.state = node.GuardState(node.mp.get_context('spawn'))
        self.state.armed.value = True
        self.state.progress.value = self.now
        for lease in (self.state.peer_until, self.state.control_until, self.state.ui_until):
            lease.value = self.now + .1
        self.state.lock = self.lock = ProbeLock()
        cid, data = node.FOLLOW_MODE_FRAME
        self.message = dict(frames=[(cid, data.hex())],
                            sent=self.now, offset=0., uncertainty=.00051, operation='op', follow=True)
        clock = patch.object(node, 'time', SimpleNamespace(monotonic=lambda: self.now))
        clock.start()
        self.addCleanup(clock.stop)

    def poll(self, offsets=(0.,), parent_alive=True, fail=False):
        polls = iter(offsets)
        def wait(period):
            self.assertEqual(period, .005)
            offset = next(polls, None)
            if offset is None:
                return True
            self.now = 100. + offset
            return False
        def stop(bus):
            self.assertTrue(self.lock.held)
            self.assertTrue(self.state.latched.value)
            if fail:
                raise OSError('synthetic')
        self.state.closed = SimpleNamespace(wait=wait)
        bus = Mock()
        with patch.object(node, 'can_socket', return_value=bus), \
                patch.object(node, 'os', SimpleNamespace(getppid=lambda: 7 if parent_alive else 1)), \
                patch.object(node, 'damping_stop', side_effect=stop) as damping, \
                patch.object(node, 'print', side_effect=lambda *a, **kw: self.assertFalse(self.lock.held)):
            node.guard_process(7, 'mock', self.state)
        bus.close.assert_called_once()
        return damping.call_count

    def command(self):
        return node.apply_command(None, self.state, node.FollowClockRecovery(), 'op', self.message)

    def test_gripper_limit_is_local_and_legacy_default_is_preserved(self):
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

    def test_sender_cannot_override_gripper_limit(self):
        data = struct.pack('>iHBB', 54000, 5000, 1, 0)
        self.message.update(frames=[(0x159, data.hex())], gripper_limit=5000)
        with patch.object(node, 'send_can') as send:
            with self.assertRaisesRegex(ValueError, '0x159'):
                self.command()
            send.assert_not_called()
            node.apply_command(None, self.state, node.FollowClockRecovery(), 'op',
                               self.message, gripper_limit=5000)
            send.assert_called_once_with(None, [(0x159, data)])
            self.message['frames'] = [(0x159, struct.pack('>iHBB', 54000, 5001, 1, 0).hex())]
            with self.assertRaisesRegex(ValueError, '0x159'):
                node.apply_command(None, self.state, node.FollowClockRecovery(), 'op',
                                   self.message, gripper_limit=5000)
            self.assertEqual(send.call_count, 1)

    def test_healthy_polls_do_not_acquire_command_lock(self):
        self.assertEqual(self.poll([i * .005 for i in range(18)]), 0)
        self.assertEqual(self.lock.entries, 0)

    def test_near_deadline_rechecks_without_early_latch(self):
        self.state.peer_until.value = self.now + .003
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.lock.entries, 1)
        self.assertFalse(self.state.latched.value)

    def test_new_session_is_not_latched_by_stale_hint(self):
        self.state.peer_until.value = self.now - .01
        self.lock.on_enter = lambda: setattr(self.state.peer_until, 'value', self.now + .1)
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.lock.entries, 1)
        self.assertFalse(self.state.latched.value)

    def test_slow_healthy_sample_rechecks_expiry(self):
        original = node.guard_reason
        def delayed(*args):
            result = original(*args)
            if not self.lock.held:
                self.now += .027
            return result
        self.state.peer_until.value = self.now + .020
        with patch.object(node, 'guard_reason', side_effect=delayed):
            self.assertEqual(self.poll(), 1)

    def test_expired_leases_and_stall_latch_and_retry(self):
        for field, reason in [('peer_until', b'Transport peer heartbeat expired'),
                              ('control_until', b'ARM control loop stalled'),
                              ('ui_until', b'ARM user interface stalled'),
                              ('progress', b'NVIDIA endpoint stalled')]:
            with self.subTest(field=field):
                self.state.latched.value = False
                value = getattr(self.state, field)
                before = value.value
                value.value = 99.
                self.assertEqual(self.poll([0., .025, .051], fail=True), 2)
                self.assertEqual(self.state.stop_reason.value, reason)
                value.value = before

    def test_parent_exit_latches_while_armed(self):
        self.assertEqual(self.poll(parent_alive=False), 1)
        self.assertEqual(self.state.stop_reason.value, b'endpoint process died')

    def test_command_age_is_checked_after_acquiring_lock(self):
        self.lock.on_enter = lambda: setattr(self, 'now', 100.027148)
        with patch.object(node, 'send_can') as send, self.assertRaises(node.RejectedCommandTime) as ctx:
            self.command()
        send.assert_not_called()
        self.assertIn('25.00 ms', str(ctx.exception))
        fields = node.timing_log_fields(self.message, ctx.exception.checked_at,
                                        99.9997, ctx.exception.lock_started)
        self.assertEqual(fields['age_ms'], 27.148)
        self.assertEqual(fields['lock_wait_ms'], 27.148)
        self.assertEqual(fields['receive_to_lock_ms'], .3)

    def test_fresh_command_still_uses_lock_and_respects_latch(self):
        def send(bus, frames):
            self.assertTrue(self.lock.held)
        with patch.object(node, 'send_can', side_effect=send) as tx:
            self.assertTrue(self.command()[0]['ok'])
            self.state.latched.value = True
            with self.assertRaisesRegex(ValueError, 'latched'):
                self.command()
            self.assertEqual(tx.call_count, 1)


if __name__ == '__main__':
    unittest.main()
