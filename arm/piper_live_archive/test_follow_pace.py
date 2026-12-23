"""Paced archiving while following. Artificial paths and round trips, no SSH or hardware."""
from collections import deque
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import follow_gate
import follow_pace
import live_archive as client

SERVER = Path(__file__).resolve().parents[2] / 'cat/piper_archive'
sys.path.insert(0, str(SERVER))
import archive_serve as server


def feed(policy, now, values):
    rate = 0
    for ms in values:
        now += .05
        policy.add(now, ms)
        rate = policy.rate(now)
    return now, rate


class PolicyTests(unittest.TestCase):
    def test_waits_for_samples_then_ramps_to_the_limit(self):
        p = follow_pace.Policy(3e6)
        now, rate = feed(p, 100, [2] * 9)
        self.assertEqual(rate, 0)
        now, rate = feed(p, now, [2])
        self.assertEqual(rate, 1e6)
        now, rate = feed(p, now, [4] * 100)
        self.assertEqual(rate, 3e6)

    def test_spike_loss_and_sustained_growth_stop_at_once(self):
        for bad in ([26], [None], [11, 11, 11]):
            with self.subTest(bad=bad):
                p = follow_pace.Policy(3e6)
                now, _ = feed(p, 100, [2] * 200)
                now, rate = feed(p, now, bad)
                self.assertEqual((rate, p.backoffs), (0, 1))
                now, rate = feed(p, now, [2] * 30)
                self.assertEqual(rate, 0)               # still held
                now, rate = feed(p, now, [2] * 32)
                self.assertTrue(1.5e6 <= rate < 2e6, rate)     # resumes at half speed

    def test_a_link_that_is_slow_by_itself_never_opens(self):
        p = follow_pace.Policy(3e6)
        _, rate = feed(p, 100, [14] * 400)
        self.assertEqual((rate, p.backoffs), (0, 0))

    def test_low_limits_and_silence(self):
        p = follow_pace.Policy(.3e6)
        now, rate = feed(p, 100, [2] * 100)
        self.assertEqual(rate, .3e6)
        self.assertEqual(p.rate(now + 1.5), 0)          # no probes at all


class GuardTests(unittest.TestCase):
    def run_guard(self, following, settle=2.05, seconds=.9):
        sent = []
        probe = Mock(waiting={})
        probe.collect.side_effect = lambda: [2.]
        guard = follow_pace.Guard(probe, 3e6, sent.append)
        guard.sending = True
        with patch.object(follow_pace, 'SETTLE_S', settle), patch.object(follow_pace, 'PROBE_S', .01), \
                patch.object(follow_gate, 'active', side_effect=following):
            guard.start()
            time.sleep(seconds)
            rate = guard.rate
            guard.close()
        self.assertFalse(guard.is_alive())
        probe.close.assert_called_once()
        return rate, [json.loads(line) for line in sent], probe

    def test_sends_budget_only_after_homing_had_time_to_finish(self):
        rate, sent, _ = self.run_guard(lambda: True)
        self.assertEqual((rate, sent), (0, []))
        with patch.object(follow_pace, 'HOLD_S', 0):
            rate, sent, _ = self.run_guard(lambda: True, settle=.3)
        self.assertGreaterEqual(rate, 1e6)
        self.assertTrue(all(m['op'] == 'pace' for m in sent))
        self.assertGreater(len(sent), 2)

    def test_silent_without_following(self):
        rate, sent, probe = self.run_guard(lambda: False, settle=0)
        self.assertEqual((rate, sent), (0, []))
        probe.send.assert_not_called()

    def test_broken_session_ends_with_zero(self):
        probe = Mock(waiting={})
        probe.collect.side_effect = lambda: [2.]
        guard = follow_pace.Guard(probe, 3e6, Mock(side_effect=BrokenPipeError('gone')))
        guard.sending = True
        with patch.object(follow_pace, 'SETTLE_S', 0), patch.object(follow_pace, 'PROBE_S', .01), \
                patch.object(follow_gate, 'active', return_value=True):
            guard.start()
            guard.join(3)
        self.assertFalse(guard.is_alive())
        self.assertEqual((guard.rate, guard.events[-1]['event']), (0, 'follow_pace_stopped'))


class PacerTests(unittest.TestCase):
    def setUp(self):
        read, self.write = os.pipe()
        self.addCleanup(os.close, read)
        self.addCleanup(os.close, self.write)
        self.requests = server.Requests(read)
        self.replies = []
        self.follow, self.rec = True, False
        for name, value in (('requests', self.requests), ('reply', self.replies.append),
                            ('following', lambda: self.follow), ('recording', lambda: self.rec),
                            ('free_bytes', lambda: 1)):
            active = patch.object(server, name, value)
            active.start()
            self.addCleanup(active.stop)

    def pace(self, rate):
        os.write(self.write, json.dumps(dict(op='pace', rate=rate)).encode() + b'\n')

    def blocked(self, pacer, seconds=.35):
        """True if one block is held for this long. Releases it afterwards."""
        t = threading.Thread(target=pacer.before, args=(1000,))
        t.start()
        t.join(seconds)
        held = t.is_alive()
        self.follow, self.rec, pacer.quiet, pacer.quiet_until = False, False, 0, 0
        end = time.monotonic() + 3
        while t.is_alive() and time.monotonic() < end:
            pacer.quiet_until = 0
            t.join(.02)
        self.assertFalse(t.is_alive())
        return held

    def test_following_pauses_without_a_fresh_budget(self):
        self.assertTrue(self.blocked(server.Pacer(dict(rate=5e6))))
        self.assertTrue(self.replies[0]['following'])

    def test_expired_zero_and_invalid_budgets_pause(self):
        for rate in (0, -1, 'fast', None, True, 1e-3):
            self.follow = True
            self.pace(rate)
            with self.subTest(rate=rate):
                self.assertTrue(self.blocked(server.Pacer(dict(rate=5e6)), .15))
        self.follow = True
        self.pace(3e6)
        self.requests.poll()
        time.sleep(server.PACE_TTL + .05)
        self.assertTrue(self.blocked(server.Pacer(dict(rate=5e6)), .15))

    def test_budget_limits_the_rate_and_never_overrides_recording(self):
        with patch.dict(os.environ, SSH_CONNECTION='192.168.57.1 1 192.168.57.2 22'):
            pacer = server.Pacer(dict(rate=5e6))
        self.pace(9e6)
        pacer.before(1000)
        self.assertEqual(pacer.used, server.WIFI_RATE)
        self.pace(1e6)
        pacer.before(1000)
        self.assertEqual(pacer.used, 1e6)
        t0 = time.monotonic()
        for _ in range(20):
            self.pace(1e6)
            pacer.before(20000)
        self.assertGreater(time.monotonic() - t0, .3)
        self.rec, pacer.next_check = True, 0
        self.pace(1e6)
        self.assertTrue(self.blocked(pacer, .15))
        self.assertTrue(self.replies[-1]['recording'] or self.replies[0]['recording'])

    def test_a_climbing_budget_does_not_starve_large_blocks(self):
        pacer = server.Pacer(dict(rate=12e6))
        stopped = threading.Event()

        def climb():
            rate = 1e6
            while not stopped.wait(.02):
                rate += 1e4
                self.pace(rate)
        t = threading.Thread(target=climb)
        t.start()
        t0 = time.monotonic()
        try:
            for _ in range(4):
                pacer.before(server.CHUNK)
        finally:
            stopped.set()
            t.join()
        self.assertTrue(.5 < time.monotonic() - t0 < 1.5, time.monotonic() - t0)

    def test_recording_allowance_does_not_apply_while_following(self):
        self.rec = True
        self.pace(3e6)
        self.assertTrue(self.blocked(server.Pacer(dict(rate=5e6, rate_recording=3e6)), .15))

    def test_requests_keep_order_around_pace_messages(self):
        os.write(self.write, b'{"op":"snapshot"}\n\n{"op": "pace", "rate": 2000000.0}\n{"op":"de')
        self.assertEqual(self.requests.pace(), 2e6)
        os.write(self.write, b'lete"}\n')
        lines = iter(self.requests)
        self.assertEqual([next(lines), next(lines)], [b'{"op":"snapshot"}', b'{"op":"delete"}'])


class ClientTests(unittest.TestCase):
    def test_program_starts_with_the_shipped_settings(self):
        shipped = Path(client.__file__).parents[1] / 'piper_teleop_cat_door/live_archive.json'
        settings = json.loads(shipped.read_text()) if shipped.exists() else dict(enabled=True, rate_mb_s=12.0)
        settings['rate_follow_mb_s'] = 2.5
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'live_archive.json'
            path.write_text(json.dumps(settings))
            for extra, expected in (([], 2.5), (['--rate-follow-mb-s', '1'], 1)):
                with patch.object(sys, 'argv', ['live_archive.py', '--settings', str(path), '--state-dir', d,
                                                '--key', d, '--archive-root', d]), \
                        patch.object(client, 'KNOWN', Path(d)), \
                        patch.object(client, 'STATE', Path(d)), patch.object(client, 'KEY', Path(d)), \
                        patch.object(client, 'lower_self'), patch.object(client.signal, 'signal'), \
                        patch.object(client, 'Archiver') as archiver:
                    sys.argv += extra
                    client.main()
                    options = archiver.call_args.args[0]
                self.assertEqual(options.rate_follow_mb_s, expected)
                self.assertEqual(options.rate_mb_s, 12.0)

    def test_limits(self):
        base = dict(rate_mb_s=12, rate_recording_mb_s=0)
        wifi, wired = client.WIFI_PEER, '192.168.1.3'
        with patch.object(client, 'wifi_rate_mb_s', return_value=5.0):
            for value, peer, expected in ((0, wifi, 0), (3, wifi, 3), (9, wifi, 3), (9, wired, 9),
                                          (20, wired, 12)):
                self.assertEqual(client.follow_rate(Mock(rate_follow_mb_s=value, **base), peer), expected)
            self.assertEqual(client.follow_rate(Mock(**base), wifi), 0)
            for value in (None, True, '3', -1, float('nan'), float('inf')):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'rate_follow_mb_s'):
                    client.follow_rate(Mock(rate_follow_mb_s=value, **base), wifi)

    def test_disabled_setting_or_missing_ping_never_starts_a_guard(self):
        for limit, error, text in ((0, AssertionError, None), (3, PermissionError('no ping'), 'no ping')):
            remote = client.Remote.__new__(client.Remote)
            remote.peer = client.WIFI_PEER
            with patch.object(client.follow_pace, 'Probe', side_effect=error):
                warning = remote.watch_follow(limit)
            self.assertIn(text, warning) if text else self.assertIsNone(warning)
            self.assertIsNone(remote.guard)

    def test_older_cat_stays_paused_while_following(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        root = Path(d.name)
        archiver = self.archiver(root)
        remote = Mock(peer='192.168.1.3', hello={})
        remote.rpc.return_value = dict(recording=False, groups={}, entries={}, free=1, total=2)
        with patch.object(client, 'STATE', root), patch.object(client, 'mounted_peer', return_value='192.168.1.3'), \
                patch.object(client, 'Remote', return_value=remote), \
                patch.object(client.follow_gate, 'active', side_effect=[False, True, True]), \
                patch.object(client.time, 'sleep', side_effect=[None, None, KeyboardInterrupt]), \
                patch.object(archiver, 'maintain_compressor'):
            archiver.run()
        remote.watch_follow.assert_not_called()
        remote.rpc.assert_called_once_with(op='snapshot')

    def archiver(self, root):
        opts = Mock(archive_root=root / 'archive', once=False, drain_when_parent_gone=False, poll_s=1,
                    rate_mb_s=12, rate_recording_mb_s=0)
        with patch.object(client, 'STATE', root):
            archiver = client.Archiver(opts)
        self.addCleanup(archiver.log.close)
        return archiver

    def test_queue_is_reused_and_recording_is_respected_while_following(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        root = Path(d.name)
        archiver = self.archiver(root)
        job = lambda i: (str(i), dict(id=i, status='accepted'), {'raw/x': [0, 0, 10, 0, 0]}, True)
        calls, moved, recording = [], [], deque([True, False, False, False])
        guard = Mock(rate=1e6, events=deque())
        remote = Mock(peer='192.168.1.3', hello=dict(follow_pace=1), guard=guard)
        remote.watch_follow.return_value = None

        def rpc(op):
            calls.append(op)
            if op == 'recording':
                return dict(recording=recording.popleft())
            return dict(recording=False, free=1, total=2)

        def move(_, key, *rest):
            moved.append(key)
            if len(moved) == 3:
                raise KeyboardInterrupt
        remote.rpc.side_effect = rpc
        # The session must already exist: following never opens a new one.
        active = Mock(side_effect=[True, False] + [True] * 20)
        with patch.object(client, 'STATE', root), patch.object(client, 'mounted_peer', return_value='192.168.1.3'), \
                patch.object(client, 'Remote', return_value=remote), \
                patch.object(client.follow_gate, 'active', active), \
                patch.object(client.time, 'sleep'), patch.object(archiver, 'maintain_compressor'), \
                patch.object(archiver, 'eligible', side_effect=[([job(1)], 10), ([job(2), job(3)], 20)]), \
                patch.object(archiver, 'move_episode', side_effect=move):
            self.assertEqual(archiver.run(), 0)
        self.assertEqual(moved, ['1', '2', '3'])
        self.assertEqual(calls, ['snapshot', 'recording', 'recording', 'snapshot', 'recording'])

    def test_delete_waits_for_the_running_recording(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        archiver = self.archiver(Path(d.name))
        archiver.guard = Mock(events=deque())
        remote = Mock()
        remote.rpc.side_effect = [dict(recording=True), dict(recording=True), dict(recording=False)]
        with patch.object(client, 'STATE', Path(d.name)), patch.object(client.time, 'sleep'), \
                patch.object(client.follow_gate, 'active', return_value=True):
            archiver.wait_recording(remote)
        self.assertEqual(remote.rpc.call_count, 3)


@unittest.skipUnless(sys.platform == 'linux', 'O_DIRECT and ICMP datagram sockets')
class LinuxTests(unittest.TestCase):
    def test_probe_on_loopback(self):
        try:
            probe = follow_pace.Probe('127.0.0.1', '127.0.0.1')
        except PermissionError:
            self.skipTest('ping_group_range')
        self.addCleanup(probe.close)
        got = []
        for _ in range(5):
            probe.send()
            time.sleep(.02)
            got += probe.collect()
        self.assertEqual(len(got), 5)
        self.assertTrue(all(ms is not None and ms < 20 for ms in got), got)

    def test_real_server_moves_only_with_a_budget(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as d:
            home, root = Path(d) / 'home', Path(d) / 'data'
            (home / '.cache').mkdir(parents=True)
            (root / 'raw').mkdir(parents=True)
            payload = os.urandom(1_500_000)
            video = root / 'raw/episode_000001.hdf5'
            video.write_bytes(payload)
            with (home / '.cache/piper-follow.lock').open('a') as gate:
                fcntl.flock(gate, fcntl.LOCK_EX)
                env = dict(os.environ, HOME=str(home), PIPER_ARCHIVE_ROOT=str(root))
                env.pop('SSH_CONNECTION', None)
                env.pop('SSH_ORIGINAL_COMMAND', None)
                p = subprocess.Popen([sys.executable, '-B', str(SERVER / 'archive_serve.py')], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                try:
                    self.assertEqual(json.loads(p.stdout.readline())['follow_pace'], 1)
                    p.stdin.write(json.dumps(dict(op='send', rel='raw/episode_000001.hdf5', rate=5e6,
                                                  quiet_s=0, sig=server.sig(video))).encode() + b'\n')
                    p.stdin.flush()
                    for _ in range(3):
                        self.assertEqual(json.loads(p.stdout.readline())['t'], 'pause')
                    stopped = threading.Event()

                    def renew():
                        while not stopped.wait(.05):
                            p.stdin.write(b'{"op": "pace", "rate": 2000000.0}\n')
                            p.stdin.flush()
                    t = threading.Thread(target=renew)
                    t.start()
                    got, t0 = b'', None
                    try:
                        while True:
                            head = json.loads(p.stdout.readline())
                            if head['t'] == 'd':
                                t0 = t0 or time.monotonic()
                                got += p.stdout.read(head['n'])
                            elif head['t'] == 'end':
                                break
                            else:
                                self.assertEqual(head['t'], 'pause')
                    finally:
                        stopped.set()
                        t.join()
                    self.assertEqual(got, payload)
                    self.assertEqual(head['sha'], hashlib.sha256(payload).hexdigest())
                    self.assertGreater(time.monotonic() - t0, .3)       # 2 MB/s, not 5
                    p.stdin.write(b'{"op":"recording"}\n')      # leftovers never get a reply
                    p.stdin.flush()
                    self.assertEqual(json.loads(p.stdout.readline()), dict(t='recording', recording=False))
                finally:
                    p.stdin.close()
                    p.stdout.close()
                    self.assertEqual(p.wait(5), 0)


@unittest.skipUnless(sys.platform == 'linux', 'O_DIRECT and ICMP datagram sockets')
class WholeSessionTest(unittest.TestCase):
    """The real client loop, guard and server on loopback, sharing one artificial follow lock."""

    def test_follow_record_and_stop(self):
        d = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(d.cleanup)
        home, root = Path(d.name) / 'home', Path(d.name) / 'data'
        (home / '.cache').mkdir(parents=True)
        (root / 'raw').mkdir(parents=True)
        entries, videos = [], []
        for i in range(1, 5):
            video = root / ('raw/episode_%06d.hdf5' % i)
            video.write_bytes(os.urandom(3_000_000))
            videos.append((video, video.read_bytes()))
            entries.append(dict(id=i, status='accepted', file='raw/' + video.name))
        (root / 'manifest.json').write_text(json.dumps(dict(next_id=5, episodes=entries)))
        peer, lock = '127.0.0.1', home / '.cache/piper-follow.lock'
        env = dict(os.environ, HOME=str(home), PIPER_ARCHIVE_ROOT=str(root))
        env.pop('SSH_CONNECTION', None)
        env.pop('SSH_ORIGINAL_COMMAND', None)
        real = subprocess.Popen
        opts = Mock(archive_root=home / 'archive', once=False, drain_when_parent_gone=False, poll_s=.2,
                    rate_mb_s=12, rate_recording_mb_s=0, rate_follow_mb_s=3, quiet_s=.5, compress_hevc=False)
        state = home / 'state'
        for obj, name, value in (
                (client, 'STATE', state), (client, 'LOCAL_FOR_PEER', {peer: peer}), (client, 'stop', False),
                (client, 'mounted_peer', lambda: peer), (follow_gate, 'LOCK', lock),
                (follow_pace, 'SETTLE_S', 2.2),
                (client.Archiver, 'verify_video', lambda *a: 'cat_hevc'),
                (client.subprocess, 'Popen', lambda cmd, **kw: real(
                    [sys.executable, '-B', str(SERVER / 'archive_serve.py')], env=env, **kw))):
            active = patch.object(obj, name, value)
            active.start()
            self.addCleanup(active.stop)
        try:
            follow_pace.Probe(peer, peer).close()
        except PermissionError:
            self.skipTest('ping_group_range')
        left = lambda: sum(v.exists() for v, _ in videos)

        def until(test, seconds):
            end = time.monotonic() + seconds
            while not test():
                self.assertLess(time.monotonic(), end, archiver.status)
                time.sleep(.02)
        (root / 'raw/episode_000009.partial.hdf5').touch()      # connect before anything can move
        archiver = client.Archiver(opts)
        self.addCleanup(archiver.log.close)
        t = threading.Thread(target=archiver.run)
        t.start()
        try:
            until(lambda: archiver.guard is not None, 5)
            with lock.open('a') as gate:
                fcntl.flock(gate, fcntl.LOCK_EX)
                (root / 'raw/episode_000009.partial.hdf5').unlink()
                started = time.monotonic()
                until(lambda: left() < 4, 12)
                self.assertGreater(time.monotonic() - started, 2.2)
                partial = root / 'raw/episode_000010.partial.hdf5'
                partial.touch()                                 # recording starts mid-session
                time.sleep(.3)
                count, size = left(), archiver.status['bytes']
                time.sleep(1.5)
                self.assertEqual((left(), archiver.status['bytes']), (count, size))
                self.assertGreater(count, 0)
                partial.unlink()
                until(lambda: left() < count, 8)
            until(lambda: left() == 0, 8)                       # full speed after following
        finally:
            client.stop = True
            t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(archiver.status['moved'], 4)
        self.assertEqual(archiver.status['unconfirmed'], [])
        for video, payload in videos:
            self.assertEqual((archiver.dest / 'raw' / video.name).read_bytes(), payload)


if __name__ == '__main__':
    unittest.main()
