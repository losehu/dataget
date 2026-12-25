"""Offline Cat joystick service tests. No SSH, ROS, actuator or hardware access."""
import json
import math
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import base_local as local


def line(source, value=.25):
    return ('%.6f,%.6f,-0.125,0.5' % (source, value)).encode()


class LocalJoystick(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'feed'
        self.reader = local.Reader(self.path)
        self.addCleanup(self.reader.close)
        self.now = 100.
        fake_time = patch.object(local, 'time', SimpleNamespace(monotonic=lambda: self.now))
        fake_time.start()
        self.addCleanup(fake_time.stop)

    def writer(self):
        self.w = local.Writer(self.path)
        self.addCleanup(self.w.close)
        return self.w

    def put(self, source, arrival, value=.25):
        self.now = arrival
        self.assertTrue(self.w.accept(line(source, value), arrival))

    def start(self):
        self.writer()
        self.put(10., 100.)
        self.put(10.02, 100.02)
        self.put(10.04, 100.04)

    def missing(self, sample):
        u, stamp = sample
        self.assertTrue(all(math.isnan(v) for v in (*u, stamp)))

    def test_startup_without_service_then_warmup(self):
        self.assertEqual(self.reader.status()['state'], 'offline')
        self.assertEqual(self.reader.fresh(), (False, None))
        self.missing(self.reader.sample(self.now))
        self.writer()
        for n in range(5):  # Burst buffered during an SSH handshake.
            self.put(10.+n*.02, 100.)
        self.assertFalse(self.reader.status()['fresh'])
        self.put(10.10, 100.02)
        self.assertEqual(self.reader.status()['state'], 'warming')
        self.put(10.12, 100.04)
        info = self.reader.status()
        self.assertTrue(info['fresh'])
        self.assertEqual(info['u'], [.25, -.125, .5])
        self.assertEqual(info['lines'], 7)
        self.assertEqual(self.reader.fresh(), (True, 0.))
        json.dumps(info, allow_nan=False)

    def test_causal_sample_bound_by_arrival_and_mapped_time(self):
        self.start()
        self.put(10.06, 100.09, -.5)
        self.put(10.08, 100.11, 1.)
        a, b, c, d = self.reader.samples([100.11, 100.07, 100.09, 100.10])
        self.assertEqual(a[0], (1., -.125, .5))
        self.assertAlmostEqual(a[1], 100.08)
        self.assertAlmostEqual(b[1], 100.04)
        self.assertEqual(b[0][0], .25)
        self.assertAlmostEqual(c[1], 100.06)
        self.assertEqual(c[0][0], -.5)
        self.assertEqual(c, d)
        self.missing(self.reader.sample(100.03))
        self.missing(self.reader.sample(float('nan')))
        self.missing(self.reader.sample(float('inf')))
        self.assertAlmostEqual(self.reader.status()['latency_ms'], 30., places=3)

    def test_delay_does_not_move_clock_or_mask_staleness(self):
        self.start()
        self.put(10.06, 100.81)
        info = self.reader.status()
        self.assertEqual(info['state'], 'stale')
        self.assertFalse(info['fresh'])
        self.assertIsNone(info['u'])
        self.assertEqual(info['age_ms'], 750.)
        self.assertAlmostEqual(info['arrival_gap_max_ms'], 770., places=2)
        self.assertAlmostEqual(info['source_gap_max_ms'], 20., places=2)
        self.assertAlmostEqual(info['latency_max_ms'], 750., places=2)
        self.assertEqual(self.reader.fresh(), (False, .75))
        self.assertAlmostEqual(self.reader.sample(self.now)[1], 100.06)
        self.missing(self.reader.sample(101.07))
        json.dumps(info, allow_nan=False)

    def test_bad_input_discontinuity_and_recovery(self):
        self.start()
        for raw in (b'10.04,0,0,0', b'10.07,nan,0,0', b'10.07,0,0,inf',
                    b'10.07,2,0,0', b'0,0,0,0', b'10.08,0,0', b'a,b,c,d'):
            self.now += .02
            self.assertFalse(self.w.accept(raw, self.now))
            self.missing(self.reader.sample(self.now))
            self.assertEqual(self.reader.status()['state'], 'invalid')
        self.assertEqual(self.reader.status()['rejected'], 7)
        for i in range(3):
            self.put(11.+i*.02, 101.+i*.02)
        self.assertTrue(self.reader.status()['fresh'])
        self.now = 101.06
        self.assertFalse(self.w.accept(line(4.), self.now))
        self.missing(self.reader.sample(self.now))
        self.assertEqual(self.reader.sample(101.04)[0][0], .25)

    def test_reconnect_is_a_barrier_and_history_survives(self):
        self.start()
        self.now = 100.05
        self.w.offline()
        self.missing(self.reader.sample(100.05))
        self.assertEqual(self.reader.status()['state'], 'offline')
        for i in range(3):
            self.put(1.+i*.02, 100.2+i*.02, -.5)
        self.assertEqual(self.reader.status()['restarts'], 1)
        self.assertTrue(self.reader.status()['fresh'])
        self.assertEqual(self.reader.sample(100.041)[0][0], .25)
        self.missing(self.reader.sample(100.18))
        self.missing(self.reader.sample(100.22))
        self.assertEqual(self.reader.sample(100.25)[0][0], -.5)

    def test_restart_reopens_replaced_ring(self):
        self.start()
        self.w.close()
        self.assertFalse(self.reader.status()['fresh'])
        self.path.unlink()
        self.missing(self.reader.sample(100.05))
        self.now = 101.
        self.writer()
        for i in range(3):
            self.put(20.+i*.02, 101.+i*.02, .75)
        self.assertTrue(self.reader.status()['fresh'])
        self.assertEqual(self.reader.sample(101.06)[0][0], .75)
        self.missing(self.reader.sample(100.04))

    def test_wrapped_history_and_counter_damage(self):
        self.writer()
        for i in range(local.CAPACITY + 100):
            self.put(10.+i*.02, 100.+i*.02, (.5 if i % 2 else -.5))
        self.assertEqual(self.path.stat().st_size, local.SIZE)
        self.missing(self.reader.sample(101.99))
        self.assertAlmostEqual(self.reader.sample(102.001)[1], 102.)
        self.assertAlmostEqual(self.reader.sample(self.now-60.+.001)[1], self.now-60.)
        self.assertTrue(self.reader.status()['fresh'])
        pos = (1+(self.w.seq-1) % local.CAPACITY)*local.SLOT
        self.w.buf[pos+8] ^= 1  # Simulate a torn timestamp.
        self.missing(self.reader.sample(self.now))
        self.w.buf[0] ^= 1
        self.assertFalse(self.reader.status()['fresh'])

    def test_one_writer_and_symlink_rejection(self):
        self.writer()
        with self.assertRaises(OSError):
            local.Writer(self.path)
        link = self.path.with_name('link')
        link.symlink_to(self.path)
        self.missing(local.Reader(link).sample(100.))
        with self.assertRaises(OSError):
            local.Writer(link)

    def test_worker_killed_without_shutdown_is_not_live(self):
        self.start()
        with patch.object(local.os, 'kill', side_effect=ProcessLookupError):
            self.assertFalse(self.reader.status()['fresh'])
            self.missing(self.reader.sample(self.now))

    def test_age_limit_cannot_be_relaxed(self):
        self.start()
        stamp = self.reader.sample(self.now)[1]
        self.assertTrue(self.reader.fresh(stamp+.3)[0])
        self.assertFalse(self.reader.fresh(100.341, max_age=5.)[0])
        self.assertFalse(self.reader.fresh(100.24, max_age=.1)[0])
        self.assertTrue(self.reader.fresh(stamp+.1, max_age=.1)[0])
        self.assertFalse(self.w.accept(line(10.50), 100.06))
        self.missing(self.reader.sample(100.06))

    def test_wait_for_slow_sdk_but_not_for_silent_live_stream(self):
        self.writer()
        child = Mock()
        child.poll.return_value = 0
        def poll(*args):
            self.now += 1
            return ([child.stdout] if self.now == 141. else [], [], [])
        with patch.object(local.subprocess, 'Popen', return_value=child), \
                patch.object(local.os, 'set_blocking'), patch.object(local.os, 'write') as write, \
                patch.object(local.os, 'read', return_value=b'1,.1,.2,.3\n'), \
                patch.object(local.select, 'select', side_effect=poll):
            local.pump(self.w, ['offline'], threading.Event())
        self.assertEqual(self.w.lines, 1)
        self.assertEqual(self.now, 146.)
        self.assertGreater(write.call_count, 20)

    def test_real_pipe_heartbeat_and_disconnect(self):
        self.writer()
        command = [sys.executable, '-B', '-u', '-c',
                   "import sys; assert sys.stdin.readline()=='B\\n'; "
                   "print('5,.1,-.2,.3'); print('5.02,0,0,0'); print('5.04,1,0,0')"]
        local.pump(self.w, command, threading.Event())
        info = self.reader.status()
        self.assertEqual(info['state'], 'offline')
        self.assertEqual(info['lines'], 3)
        self.assertEqual(info['restarts'], 1)
        self.missing(self.reader.sample(self.now))

    def test_battery_lines_never_disturb_the_joystick(self):
        self.writer()
        self.assertEqual(self.reader.battery(self.now), (None, None))
        command = [sys.executable, '-B', '-u', '-c',
                   "import sys; sys.stdin.readline(); print('5,.1,-.2,.3'); print('battery,5.01,41.6'); "
                   "print('5.02,0,0,0'); print('battery,5.03,nan'); print('battery,5.03,900'); print('battery,x'); "
                   "print('5.04,1,0,0')"]
        with patch.object(self.w, '_event', wraps=self.w._event) as event:
            local.pump(self.w, command, threading.Event())
        self.assertEqual([c.args[0] for c in event.call_args_list], ['offline'])
        self.assertEqual((self.w.lines, self.w.rejected), (3, 0))
        saved = json.loads(Path(str(self.path)+'.battery').read_text())
        self.assertEqual(saved['percent'], 41.6)
        self.assertEqual(self.reader.battery(saved['t'] + 12), (41.6, 12.))
        self.assertEqual(self.reader.battery(saved['t'] + 61), (None, None))
        self.assertEqual(self.reader.battery(saved['t'] - 1), (None, None))
        Path(str(self.path)+'.battery').write_text('{')
        self.assertEqual(self.reader.battery(saved['t']), (None, None))

    def test_no_authentication_or_robot_options_in_cli(self):
        with patch.object(sys, 'argv', ['base_local.py', '--ring', str(self.path),
                                       '--ssh-config', '/home/cat/.config/piper-x1w/ssh_config']), \
                patch.object(local.signal, 'signal'), \
                patch.object(local, 'pump', side_effect=lambda w, command, stop: stop.set()) as mocked:
            local.main()
        self.assertEqual(mocked.call_args.args[1], ['/usr/bin/ssh', '-F',
                         '/home/cat/.config/piper-x1w/ssh_config', '-T', 'x1w-ipc-feed'])


if __name__ == '__main__':
    unittest.main()
