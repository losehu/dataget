"""Authenticated route, deadline and one-owner checks. No hardware or network."""
import socket
import struct
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import wired_common as common
import wired_node as node
from link_timing import WIRED_TIMING, WIFI_TIMING


class EndpointTests(unittest.TestCase):
    def setUp(self):
        self.state = node.GuardState(node.mp.get_context('spawn'))
        self.state.armed.value = True
        self.state.progress.value = 100.
        for lease in (self.state.peer_until, self.state.control_until, self.state.ui_until):
            lease.value = 100.4
        self.recovery = node.FollowClockRecovery(WIFI_TIMING)
        self.frames = [(i, bytes(8).hex()) for i in (0x155, 0x156, 0x157)]
        self.message = dict(clock_domain=common.RAW_CLOCK, operation='op', request='req',
                            sent=100., offset=0., raw_offset=2., uncertainty=.001,
                            follow=True, frames=self.frames)
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.send = stack.enter_context(patch.object(node, 'send_can'))
        stack.enter_context(patch.object(node, 'time', NS(monotonic=lambda: 100.)))
        stack.enter_context(patch.object(node, 'raw_time', return_value=1002.))

    def command(self, profile, age, **extra):
        msg = dict(self.message, raw_sent=1000.-age, **extra)
        return node.apply_command(None, self.state, self.recovery, 'op', msg,
                                  node.route_timing(dict(connection_profile=profile)))[0]

    def test_pong_keeps_ingress_stamps_before_dispatch_delay(self):
        with patch.object(node, 'clock_pair', return_value=(100., 1002.)):
            fields = node.pong_fields(dict(self.message, raw_sent=999.), 99.997, 1001.997)
        self.assertEqual(fields['t1'], 99.997)
        self.assertEqual(fields['raw_t1'], 1001.997)
        self.assertEqual(fields['raw_t2'], 1002.)

    def test_only_paired_route_selects_wireless_timing(self):
        for profile in ('ethernet', 'usb_rndis', None):
            with self.assertRaises(node.RejectedCommandTime):
                self.command(profile, .03, connection_profile='wifi')
            with self.assertRaises(node.RejectedCommandTime):
                self.command(profile, .001, uncertainty=.003)
        self.send.assert_not_called()
        self.assertTrue(self.command('wifi', .055, uncertainty=.006)['ok'])
        self.send.assert_called_once()
        self.assertEqual(self.command('wifi', .065)['retry'], 'stale_skip')
        self.send.assert_called_once()
        self.assertEqual(self.state.peer_until.value, 100.4)

    def test_only_late_follow_targets_can_be_skipped(self):
        for extra in (dict(follow=False), dict(request=None), dict(uncertainty=.0081),
                      dict(uncertainty=-.0001), dict(raw_offset=None), dict(raw_offset=8)):
            with self.subTest(extra=extra), self.assertRaises(node.RejectedCommandTime):
                self.command('wifi', .08, **extra)
        with self.assertRaises(ValueError):
            self.command('wifi', .08, frames=[(0x159, struct.pack('>iHBB', 0, 5001, 1, 0).hex())])
        self.state.latched.value = True
        with self.assertRaisesRegex(ValueError, 'lease'):
            self.command('wifi', .08)
        self.send.assert_not_called()

    def test_clock_recovery_freezes_leases_and_requires_fresh_target(self):
        ack = self.command('wifi', -.0025)
        self.assertEqual(ack['retry'], 'clock_resync')
        self.assertAlmostEqual(self.state.peer_until.value, 100.2)
        node.renew_lease(self.state, self.recovery, 100.1, dict(control_age=0, ui_age=0), WIFI_TIMING)
        self.assertAlmostEqual(self.state.peer_until.value, 100.2)
        with self.assertRaises(node.RejectedCommandTime):
            self.command('wifi', .08, resume_token=ack['resume_token'])
        with self.assertRaises(ValueError):
            self.command('wifi', .01, resume_token='bad')
        self.send.assert_not_called()
        self.assertTrue(self.command('wifi', .01, resume_token=ack['resume_token'])['ok'])
        self.send.assert_called_once()

    def test_wifi_hb_deducts_transit_and_never_advances_target(self):
        msg = dict(self.message, raw_sent=999.96, control_age=.01, ui_age=.02)
        self.state.target_until.value = 100.11
        node.renew_wifi_heartbeat(self.state, self.recovery, msg, WIFI_TIMING)
        self.assertAlmostEqual(self.state.peer_until.value, 100.259)
        self.assertAlmostEqual(self.state.control_until.value, 100.299)
        self.assertAlmostEqual(self.state.ui_until.value, 100.739)
        self.assertEqual(self.state.target_until.value, 100.11)

    def test_wifi_hb_cannot_revive_latch_expired_lease_or_accept_old_stamp(self):
        msg = dict(self.message, raw_sent=999.999, control_age=0., ui_age=0.)
        with patch.object(node, 'renew_lease') as renew:
            for name in ('peer_until','control_until','ui_until','target_until'):
                deadline = getattr(self.state, name)
                deadline.value = 99.999
                node.renew_wifi_heartbeat(self.state, self.recovery, msg, WIFI_TIMING)
                deadline.value = 100.4
            for sent in (999.939, 1000.01):
                node.renew_wifi_heartbeat(self.state, self.recovery, dict(msg, raw_sent=sent), WIFI_TIMING)
            self.state.latched.value = True
            node.renew_wifi_heartbeat(self.state, self.recovery, msg, WIFI_TIMING)
            renew.assert_not_called()

    def test_lease_limits_and_local_guard(self):
        for timing, expected in ((WIRED_TIMING, (.12, .19, .58)), (WIFI_TIMING, (.3, .34, .78))):
            node.renew_lease(self.state, self.recovery, 100., dict(control_age=.01, ui_age=.02), timing)
            for lease, value in zip((self.state.peer_until, self.state.control_until,
                                     self.state.ui_until), expected):
                self.assertAlmostEqual(lease.value, 100.+value)
        self.assertEqual(node.guard_reason(self.state, 100.16), 'NVIDIA endpoint stalled')

    def test_only_idle_hello_can_change_ingress_and_timing(self):
        # Exercise the real authenticated dispatch loop. Simulate a USB
        # route, one unplugged port and a WiFi handover without opening any
        # network, CAN, or local event socket.
        wifi, wired, unplugged = routes = [
            dict(connection_profile=name, interface=name, local_ip=f'192.168.{i}.2',
                 peer_ip=f'192.168.{i}.1') for i, name in enumerate(('wifi','usb_rndis','ethernet'), 1)]
        key, replies = b'fake-key', []
        self.state.armed.value = False
        def packet(route, kind, n, operation='first', **fields):
            message = dict(self.message, client='client', boot='session', seq=n, type=kind,
                           operation=operation, request=str(n), raw_sent=999.96, **fields)
            return common.encode(message, key), (route['peer_ip'], 1111), route
        packets = [packet(unplugged, 'HELLO', 1),
                   packet(wifi, 'HELLO', 2),
                   packet(wifi, 'CLAIM', 3),
                   packet(wifi, 'CMD', 4),              # age 40 ms, valid on WiFi
                   packet(wired, 'HELLO', 5),           # cannot take ownership
                   packet(wired, 'CMD', 6),             # rejected, never reaches CAN
                   packet(wifi, 'CMD', 7),
                   packet(wired, 'STOP', 8),            # authenticated stop on either link
                   packet(wired, 'HELLO', 9),
                   packet(wired, 'CLAIM', 10, 'second'), # 40 ms now exceeds wired limit
                   BlockingIOError()]
        sock, ctx = Mock(), Mock()
        ctx.Process.return_value.is_alive.return_value = False
        def ready(*args):
            terminate()
            return [sock], [], []
        def record(sock, data, addr, route):
            replies.append((route, common.decode(data, key)))
        def validate(route):
            if route is unplugged:
                raise RuntimeError('disconnected')
        def onsignal(signum, callback):
            nonlocal terminate
            terminate = callback
        terminate = None
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            cfg = dict(lock_file=tmp+'/lock', local_events_socket=tmp+'/events',
                       can_channel='can-test', control_port=123)
            def mock(name, **kw):
                return stack.enter_context(patch.object(node, name, **kw))
            mock('config', return_value=cfg)
            mock('configured_gripper_limit', return_value=5000)
            mock('endpoint_profiles', return_value=routes)
            check = mock('assert_wired', side_effect=validate)
            mock('interface_metadata', return_value={})
            mock('can_socket')
            mock('socket')
            mock('os')
            mock('endpoint_socket', return_value=sock)
            mock('key_bytes', return_value=key)
            mock('GuardState', return_value=self.state)
            mock('mp').get_context.return_value = ctx
            mock('uuid').uuid4.return_value.hex = 'session'
            mock('signal').signal.side_effect = onsignal
            mock('select').select.side_effect = ready
            mock('receive_endpoint', side_effect=packets)
            mock('udp_send', side_effect=record)
            damp = mock('damping_stop')
            stack.enter_context(patch('builtins.print'))
            node.main()
        self.assertEqual([c.args[0] for c in check.call_args_list], [unplugged, wifi, wired])
        self.assertEqual([route for route, m in replies if m['type']=='HELLO'], [wifi, wired])
        acks = {m['request']:m['ok'] for _, m in replies if m['type']=='ACK'}
        self.assertEqual(acks, {'3':True, '4':True, '7':True, '8':True, '10':False})
        self.assertEqual(self.send.call_count, 2)
        self.assertTrue(damp.called)
        self.assertTrue(self.state.latched.value)

    def test_pktinfo_must_match_peer_destination_and_interface(self):
        routes = [dict(connection_profile=name, interface=name, local_ip=f'192.168.{i}.2',
                       peer_ip=f'192.168.{i}.1') for i, name in
                  enumerate(('ethernet', 'usb_rndis', 'wifi'), 1)]
        sock = Mock()
        indices = {route['interface']: n for n, route in enumerate(routes, 1)}
        def packet(route, i, ip, flags=0):
            info = struct.pack('=I4s4s', i, bytes(4), socket.inet_aton(ip))
            sock.recvmsg.return_value = b'body', [(socket.IPPROTO_IP, 8, info)], flags, (route['peer_ip'], 1)
            return common.receive_endpoint(sock, routes)
        with patch.object(common.socket, 'if_nametoindex', side_effect=indices.get):
            for n, route in enumerate(routes, 1):
                self.assertIs(packet(route, n, route['local_ip'])[2], route)
                for bad in ((n+1, route['local_ip']), (n, '192.168.9.2'),
                            (n, route['local_ip'], socket.MSG_CTRUNC)):
                    with self.assertRaises(ValueError):
                        packet(route, *bad)


if __name__ == '__main__':
    unittest.main()
