"""Exercise endpoint restarts with fake CAN, netlink and transport sockets."""
from contextlib import ExitStack
import errno
import json
import tempfile
import unittest
from unittest.mock import Mock, patch

import can_record_feed
import wired_node as node


class ReplugTests(unittest.TestCase):
    def test_preflight_identifies_exact_device_and_generation(self):
        cfg = dict(can_channel='piper_can', can_serial='bound', interface='eth0', local_ip='local')
        data = dict(ifindex=7, flags=['UP'], linkinfo=dict(info_data=dict(bittiming=dict(bitrate=1000000))))
        with patch('subprocess.check_output', side_effect=[
                json.dumps([data]), 'ID_SERIAL_SHORT=wrong',
                json.dumps([data]), 'ID_SERIAL_SHORT=bound']):
            with self.assertRaisesRegex(RuntimeError, 'identity'):
                node.interface_metadata(cfg)
            self.assertEqual(node.interface_metadata(cfg)['ifindex'], 7)

    def test_socket_bind_race_does_not_activate_guard_on_new_adapter(self):
        bus, state = Mock(), Mock()
        with patch.object(node, 'can_socket', return_value=bus), patch.object(node, 'socket') as sock:
            sock.if_nametoindex.return_value = 9
            with self.assertRaises(node.CanDetached):
                node.watch_can_link('piper_can', 7)
            events = sock.socket.return_value
            events.bind.assert_called_once_with((0, 1))
            events.setblocking.assert_called_once_with(False)
            events.close.assert_called_once_with()
            with self.assertRaises(node.CanDetached):
                node.guard_process(1, 'piper_can', state, 7)
            bus.close.assert_called_once_with()
            bus.send.assert_not_called()

    def test_unrelated_events_and_lost_notifications(self):
        events = Mock()
        events.recv.side_effect = [b'x', BlockingIOError(), OSError(errno.ENOBUFS, 'lost'),
                                   OSError(errno.ENOBUFS, 'lost'), b'x']
        with patch.object(node.socket, 'if_nametoindex', side_effect=[7, 7, 8, OSError('gone')]):
            for _ in range(3):
                node.check_can_event(events, 'piper_can', 7)
            for _ in range(2):
                with self.assertRaises(node.CanDetached):
                    node.check_can_event(events, 'piper_can', 7)

    def endpoint(self, boot, first_index, *, arm=False, device_error=False):
        route = dict(connection_profile='ethernet', interface='eth0', local_ip='local')
        state = node.GuardState(node.mp.get_context('spawn'))
        state.armed.value = arm
        key, peer = b'offline', ('peer', 1234)
        bus, net, events, ctx = Mock(), Mock(), Mock(), Mock()
        bus.recvmsg.side_effect = OSError(errno.ENODEV, 'unplugged')
        ctx.Process.return_value.is_alive.return_value = False
        replies = []

        def request(kind, seq, session):
            packet = dict(type=kind, seq=seq, request=seq, boot=session, client='client',
                          operation='old', sent=100., offset=0., uncertainty=.001,
                          frames=[(0x151, node.FOLLOW_MODE_FRAME[1].hex())])
            return node.encode(packet, key), peer, route

        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            def stub(name, **kwargs):
                return stack.enter_context(patch.object(node, name, **kwargs))

            stub('config', return_value=dict(lock_file=tmp+'/lock', local_events_socket=tmp+'/events',
                                            can_channel='piper_can', control_port=1234))
            stub('configured_gripper_limit', return_value=5000)
            stub('endpoint_profiles', return_value=[route])
            stub('assert_wired')
            stub('interface_metadata', return_value=dict(ifindex=first_index))
            stub('can_socket', return_value=bus)
            stub('endpoint_socket', return_value=net)
            stub('key_bytes', return_value=key)
            stub('GuardState', return_value=state)
            stub('mp').get_context.return_value = ctx
            stub('uuid').uuid4.return_value.hex = boot
            stub('time').monotonic.return_value = 100.
            stub('signal')
            stub('print')
            socket = stub('socket')
            socket.socket.side_effect = [events, Mock()]
            socket.if_nametoindex.side_effect = [first_index, first_index + 1]
            stack.enter_context(patch.object(node.os, 'chmod'))
            feed = stack.enter_context(patch.object(can_record_feed, 'RecorderFeed')).return_value
            feed.batch = None
            feed.next_accept = float('inf')
            send, stop = stub('send_can'), stub('damping_stop')
            udp = stub('receive_endpoint', side_effect=[
                request('HELLO', 1, 'previous'), request('CLAIM', 2, 'previous'),
                request('CMD', 3, 'previous'), request('CMD', 4, boot), BlockingIOError()])
            stub('udp_send', side_effect=lambda _, p, *args: replies.append(node.decode(p, key)))
            poll = stub('select').select
            rounds = [] if arm else [([net], [], [])]
            rounds.append(([bus if device_error else events, net], [], []))
            poll.side_effect = rounds
            node.main()
            self.assertIn(events, poll.call_args.args[0])
            self.assertEqual(ctx.Process.call_args.kwargs['args'][-1], first_index)
            ctx.Process.return_value.join.assert_called_once()
            self.assertTrue(state.closed.is_set())
            bus.close.assert_called_once_with()
            events.close.assert_called_once_with()
            feed.close.assert_called_once_with()
            send.assert_not_called()
            if arm:
                udp.assert_not_called()  # Loss takes precedence over an already readable command.
                self.assertTrue(state.latched.value)
                self.assertIn('piper_can', state.stop_reason.value.decode())
                stop.assert_called_once_with(bus)
            else:
                stop.assert_not_called()
            return replies

    def test_unplug_before_command_and_replacement_is_passive(self):
        self.endpoint('previous', 7, arm=True)
        replies = self.endpoint('replacement', 9)
        hello = next(r for r in replies if r['type'] == 'HELLO')
        self.assertEqual(hello['boot'], 'replacement')
        self.assertNotIn('ifindex', hello['metadata'])
        self.assertEqual([(r['request'], r['ok']) for r in replies if r['type'] == 'ACK'], [(4, False)])

    def test_removal_reported_by_recvmsg_before_netlink(self):
        self.endpoint('previous', 7, arm=True, device_error=True)


if __name__ == '__main__':
    unittest.main()
