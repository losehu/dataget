"""All sockets, service/ntp commands and clock writes are simulated."""
import base64
from contextlib import nullcontext
import fcntl
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import Mock, patch

from deploy import timesync as sync


LOCAL = 1780000000 * 10**9
ARM = LOCAL + 2 * 10**9
TOKEN = b't' * 16
NONCE = b'n' * 16
ARM_PEER = (sync.ARM, sync.PORT)
CAT_PEER = (sync.CAT, 42000)
SECRET = b'x' * 32


class TimeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        lock = patch.object(sync, 'FEED_LOCK', self.home / 'shm/piper-base-command.lock')
        lock.start()
        self.addCleanup(lock.stop)
        self.set_clock = self.mock(sync.time, 'clock_settime_ns', create=True)
        self.sock = self.mock(socket, 'socket', side_effect=AssertionError('real socket'))
        self.cmd = self.mock(sync.subprocess, 'check_output', side_effect=AssertionError('real command'))
        self.mock(sync.secrets, 'token_bytes', return_value=NONCE)

    def mock(self, obj, attr, **kwargs):
        p = patch.object(obj, attr, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def test_units_credentials_and_existing_pair(self):
        keys = []
        for role in ('cat', 'arm'):
            plan = {role + '_user': 'tester', role + '_home': '/home/tester'}
            from_local = sync.files(role, plan, link=SECRET)
            from_plan = sync.files(role, dict(plan, link=base64.b64encode(SECRET)))
            self.assertEqual(from_local, from_plan)
            with self.assertRaises(ValueError):
                sync.files(role, plan, link=b'short')
            files = {p: (value, mode) for p, value, mode in from_local}
            key, mode = files[sync.KEY_PATH]
            self.assertEqual(mode, 0o600)
            self.assertNotEqual(key, SECRET)
            self.assertEqual(len(key), 32)
            keys.append(key)
            self.assertEqual(files[sync.PROGRAM][1], 0o644)
            unit = sync.SERVER_UNIT if role == 'arm' else sync.CLIENT_UNIT
            service = files['/etc/systemd/system/' + unit][0]
            self.assertIn('LoadCredential=clock.key:' + sync.KEY_PATH, service)
            self.assertIn('ExecStart=/usr/bin/python3 -I -S -B /usr/local/libexec/', service)
            self.assertIn('NoNewPrivileges=yes', service)
            self.assertIn('ProtectHome=read-only', service)
            self.assertNotIn('CAP_NET_RAW', service)
            if role == 'arm':
                self.assertNotIn('CAP_SYS_TIME', service)
                self.assertIn('Restart=always', service)
            else:
                self.assertIn('CapabilityBoundingSet=CAP_SYS_TIME\n', service)
                timer = files['/etc/systemd/system/' + sync.TIMER_UNIT][0]
                self.assertIn('OnUnitInactiveSec=30s', timer)
                self.assertNotIn('OnCalendar', timer)
        self.assertEqual(keys[0], keys[1])

    def test_wire_auth_incoming_nic_and_egress_binding(self):
        self.mock(socket, 'if_nametoindex', side_effect={'piperusb0': 4, 'usb0': 6}.__getitem__)
        a, c = Mock(), Mock()
        server = sync.Link(a, 'arm', SECRET)
        client = sync.Link(c, 'cat', SECRET)
        client.send(ARM_PEER, sync.PROBE, NONCE)
        c.bind.assert_called_once_with((sync.CAT, 0))
        a.bind.assert_called_once_with(ARM_PEER)
        packets, ancillary, _, peer = c.sendmsg.call_args.args
        self.assertEqual(peer, ARM_PEER)
        self.assertEqual(sync.IFACE.unpack(ancillary[0][2])[:2], (6, socket.inet_aton(sync.CAT)))
        msg = packets[0]

        def incoming(data, index=4, ip=sync.ARM, source=CAT_PEER, flags=0):
            info = sync.IFACE.pack(index, bytes(4), socket.inet_aton(ip))
            return data, [(socket.IPPROTO_IP, sync.PKTINFO, info)], flags, source

        a.recvmsg.side_effect = [incoming(msg, index=1), incoming(msg, ip='127.0.0.1'),
                                 incoming(msg, source=('10.0.0.9', 42000)), incoming(msg, flags=1),
                                 incoming(msg[:-1]), incoming(msg[:-1] + bytes([msg[-1] ^ 1])),
                                 incoming(msg)]
        self.assertEqual(server.receive(1), (CAT_PEER, sync.PROBE, NONCE, sync.EMPTY, 0))
        self.assertEqual(a.recvmsg.call_count, 7)
        self.set_clock.assert_not_called()

    def test_commit_is_single_use_and_holds_idle_guard(self):
        link = Mock()
        ticket = {}
        commit = (CAT_PEER, sync.COMMIT, TOKEN, NONCE, 0)
        link.receive.side_effect = [(CAT_PEER, sync.PROBE, TOKEN, sync.EMPTY, 0),
                                    commit, (CAT_PEER, sync.DONE, TOKEN, NONCE, 0), commit]
        with patch.object(sync, 'idle', return_value=nullcontext(True)):
            for _ in range(3):
                sync.respond(link, self.home, ticket)
        self.assertEqual([event.args[1] for event in link.send.call_args_list], [sync.OFFER, sync.STAMP])
        self.assertFalse(ticket)
        link.receive.side_effect = [commit]
        ticket[CAT_PEER, TOKEN] = NONCE, sync.time.monotonic()
        with patch.object(sync, 'idle', return_value=nullcontext(False)):
            sync.respond(link, self.home, ticket)
        self.assertEqual(link.send.call_args.args[1], sync.BUSY)

    def simulate(self, *, stamp=ARM, second=ARM, rtt=0, ntp=sync.OK, idle=True,
                 kind=sync.STAMP, echo=NONCE, token=TOKEN, after=None):
        self.link = Mock()
        self.link.receive.side_effect = [(ARM_PEER, sync.OFFER, NONCE, TOKEN, stamp),
                                         (ARM_PEER, kind, echo, token, second)]
        with patch('builtins.print'), patch.object(sync, 'ntp_gate', return_value=ntp), \
                patch.object(sync, 'idle', return_value=nullcontext(idle)), \
                patch.object(sync.time, 'monotonic_ns', side_effect=[0, rtt, 2*rtt, 3*rtt, 3*rtt]), \
                patch.object(sync.time, 'time_ns', side_effect=[
                    LOCAL, LOCAL + rtt, LOCAL + 2*rtt, LOCAL + 3*rtt,
                    LOCAL + 3*rtt, ARM if after is None else after]):
            return sync.align(self.link, self.home)

    def test_correct_utc_only_after_two_consistent_samples(self):
        ms = 10**6
        code = self.simulate(stamp=ARM + ms, second=ARM + 5*ms, rtt=2*ms, after=ARM + 6*ms)
        self.assertEqual(code, sync.SET)
        self.set_clock.assert_called_once_with(sync.time.CLOCK_REALTIME, ARM + 6*ms)
        self.assertEqual(self.link.send.call_args.args[1], sync.DONE)

    def test_defer_without_writing(self):
        for expected, kwargs in [
            (sync.OK, dict(stamp=LOCAL + 20_000_000)), (sync.INVALID, dict(stamp=1)),
            (sync.CAT_BUSY, dict(idle=False)), (sync.NTP, dict(ntp=sync.NTP)),
            (sync.UNKNOWN, dict(ntp=sync.UNKNOWN)), (sync.ARM_BUSY, dict(kind=sync.BUSY)),
            (sync.DELAY, dict(rtt=sync.MAX_RTT + 1)), (sync.DELAY, dict(second=ARM + 10**9)),
            (sync.OFFLINE, dict(echo=b'x' * 16)), (sync.OFFLINE, dict(token=NONCE)),
        ]:
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.simulate(**kwargs), expected)
                self.set_clock.assert_not_called()

    def test_clock_write_denied_or_failed_readback(self):
        self.set_clock.side_effect = PermissionError
        self.assertEqual(self.simulate(), sync.FAILED)
        self.set_clock.side_effect = None
        self.assertEqual(self.simulate(after=LOCAL), sync.FAILED)

    def test_ntp_sync_state_not_daemon_presence(self):
        for replies, expected in [(['yes'], sync.NTP), (['no', ''], sync.OK),
                                  (['no', 'systemd-timesyncd.service loaded active running'], sync.OK),
                                  (['no', 'chrony-wait.service loaded active exited'], sync.OK),
                                  (['no', 'chrony.service loaded active running'], sync.NTP),
                                  (['unknown'], sync.UNKNOWN), ([OSError()], sync.UNKNOWN)]:
            self.cmd.side_effect = replies
            self.assertEqual(sync.ntp_gate(), expected)
        self.assertTrue(all(c.args[0][0] in ('/usr/bin/timedatectl', '/usr/bin/systemctl')
                            for c in self.cmd.call_args_list))
        self.set_clock.assert_not_called()

    def test_window_archive_follow_locks_and_recent_ui_log(self):
        for name in ('piper_teleop_cat/.app.lock', 'piper_calibration/.netcan0.lock',
                     '.cache/piper-live-archive/lock', 'shm/piper-base-command.lock'):
            lock = self.home / name
            lock.parent.mkdir(parents=True)
            with lock.open('w') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                with sync.idle('arm', self.home) as ready:
                    self.assertFalse(ready)
        with sync.idle('arm', self.home) as ready:
            self.assertTrue(ready)
        log = self.home / 'piper_teleop_cat_door/operations.jsonl'
        log.parent.mkdir()
        log.touch()
        with sync.idle('arm', self.home) as ready:
            self.assertFalse(ready)

    def test_cat_recording_preview_and_archive(self):
        data = self.home / 'Piper网线遥操数据'
        for folder in ('raw', 'diagnostics'):
            (data / folder).mkdir(parents=True)
        with patch.object(Path, 'read_text', return_value='header\n') as read:
            with sync.idle('cat', self.home) as ready:
                self.assertTrue(ready)
            for folder in ('raw', 'diagnostics'):
                partial = data / folder / 'episode_000004.partial.hdf5'
                partial.touch()
                with sync.idle('cat', self.home) as ready:
                    self.assertFalse(ready)
                self.assertTrue(partial.exists())
                partial.unlink()
            with (data / '.live-archive.lock').open('w') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                with sync.idle('cat', self.home) as ready:
                    self.assertFalse(ready)
            read.return_value = 'header\n 0: 00000000:%04X 00000000:0400 01' % 45441
            with sync.idle('cat', self.home) as ready:
                self.assertFalse(ready)

    def test_legacy_cat_without_diagnostics_and_closed_quarantine(self):
        data = self.home / 'Piper网线遥操数据'
        raw = data / 'raw'
        raw.mkdir(parents=True)
        with patch.object(Path, 'read_text', return_value='header\n'):
            with sync.idle('cat', self.home) as ready:
                self.assertTrue(ready)
            part = raw / 'episode_000012.partial.hdf5'
            part.write_bytes(b'preserve')
            row = dict(id=12, status='quarantined', file=str(part.relative_to(data)))
            manifest = data / 'manifest.json'
            manifest.write_text(json.dumps(dict(episodes=[row])))
            with sync.idle('cat', self.home) as ready:
                self.assertTrue(ready)
            with part.open('rb') as writer:
                fcntl.flock(writer, fcntl.LOCK_EX)
                with sync.idle('cat', self.home) as ready:
                    self.assertFalse(ready)
            journal = data / 'manifest.jsonl'
            journal.touch()
            with sync.idle('cat', self.home) as ready:
                self.assertFalse(ready)
            journal.unlink()
            for invalid in ([dict(row, status='writing')], [row, row], [dict(row, file='different')]):
                manifest.write_text(json.dumps(dict(episodes=invalid)))
                with sync.idle('cat', self.home) as ready:
                    self.assertFalse(ready)
            self.assertEqual(part.read_bytes(), b'preserve')

    def test_reference_rebinds_after_missing_usb(self):
        self.sock.side_effect = [OSError('link unavailable'), nullcontext(Mock())]
        with patch.object(sync.time, 'sleep') as sleep, \
                patch.object(sync, 'respond', side_effect=RuntimeError('server listening')) as active:
            with self.assertRaisesRegex(RuntimeError, 'server listening'):
                sync.serve(self.home, SECRET)
        sleep.assert_called_once_with(4)
        self.assertEqual(self.sock.call_count, 2)
        self.assertEqual(active.call_args.args[0].dev, 'piperusb0')
        self.set_clock.assert_not_called()

    def test_verification_includes_deferred_reason(self):
        run = Mock(side_effect=['active', '', str(sync.SET)])
        self.assertEqual(sync.verify('cat', run), [])
        self.assertEqual(run.call_args_list[1].args, ('systemctl', 'start', sync.CLIENT_UNIT))
        run.side_effect = ['active', '', str(sync.CAT_BUSY)]
        self.assertIn('未封口', sync.verify('cat', run)[0])
        run.side_effect = ['inactive']
        self.assertIn(sync.SERVER_UNIT, sync.verify('arm', run)[0])
        run.side_effect = RuntimeError('offline')
        self.assertIn('offline', sync.verify('cat', run)[0])


if __name__ == '__main__':
    unittest.main()
