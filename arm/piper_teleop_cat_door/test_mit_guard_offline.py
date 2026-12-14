"""Offline MIT regression checks. Only fake readers, fake buses and temporary files."""
import io
import json
import math
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock

import numpy as np

from analyze_mit_telemetry import speed_rad_s, summarize
from mit_assist import (GainWatcher, MitAssist, MitTelemetry, OscillationGuard,
                        decode_mit, read_efforts)


CFG = dict(kp=4, kd=.4, gain_nm_per_deg=.1, deadband_deg=1, max_torque_nm=2,
           enabled=True, telemetry=True, engage_window_s=.5, engage_max_error_deg=4.)
ZERO = np.zeros(7)


def target(degrees):
    a = ZERO.copy()
    a[0] = math.radians(degrees)
    return a


def settings(**changes):
    return {'mit_assist': dict(CFG, **changes)}


def wait_for(poll, seconds=2):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        result = poll()
        if result:
            return result
        time.sleep(.01)
    raise AssertionError('timed out waiting for watcher')


class TestGuard(unittest.TestCase):
    def test_new_window_after_reconfiguration(self):
        m = MitAssist(settings())
        m.step(ZERO, ZERO, 1.)
        m.step(target(3), ZERO, 2.)
        m.retune(MitAssist(settings(kp=5, engage_max_error_deg=3.,
                                    engage_window_s=.4, dh_is_offset=0)), 2.01)
        self.assertEqual(m.dh, 0)
        self.assertEqual(m.engage_window, .4)
        self.assertAlmostEqual(math.degrees(m.engage_max), 3.)
        m.step(target(3), ZERO, 2.01)
        self.assertAlmostEqual(m.kp[0], 4.)
        m.step(target(4), ZERO, 2.16)
        self.assertAlmostEqual(m.kp[0], 4.5)
        with self.assertRaisesRegex(RuntimeError, 'MIT 接管.*J1'):
            m.step(target(6.5), ZERO, 2.32)

    def test_repeated_sliding_cannot_erase_old_protection(self):
        m = MitAssist(settings())
        m.step(ZERO, ZERO, 0.)
        for n in (1, 2, 3):
            m.retune(MitAssist(settings(kp=4+n, engage_max_error_deg=6.)), n/10)
            m.step(target(n), ZERO, n/10)
        with self.assertRaisesRegex(RuntimeError, 'MIT 接管.*J1'):
            m.step(target(5), ZERO, .4)
        m.step(target(5), ZERO, 1.)
        self.assertFalse(m._prior_checks)

    def test_missing_effort_and_stale_window(self):
        reader = Mock()
        reader.get.side_effect = RuntimeError('测试反馈超时')
        self.assertTrue(np.isnan(read_efforts(reader)).all())
        with self.assertRaisesRegex(RuntimeError, '100 ms.*测试反馈超时'):
            read_efforts(reader, strict=True)
        self.assertEqual(reader.get.call_args.kwargs['max_age'], .1)
        reader.get.side_effect = None
        reader.get.return_value = [(b'bad', 1.)] * 6
        with self.assertRaisesRegex(RuntimeError, '不完整'):
            read_efforts(reader, strict=True)
        reader.get.return_value = [(bytes(8), 1.)] * 6
        np.testing.assert_equal(read_efforts(reader, strict=True), np.zeros(6))
        g = OscillationGuard()
        g.update(1., np.zeros(6))
        with self.assertRaisesRegex(RuntimeError, '力矩反馈无效'):
            g.update(1.01, np.full(6, np.nan))
        self.assertFalse(g.t)
        self.assertFalse(g.f)

    def test_ack_requires_full_ramp_and_successful_send(self):
        with tempfile.TemporaryDirectory() as folder:
            p, ack = Path(folder)/'params.json', Path(folder)/'mit_live_ack.json'
            p.write_text(json.dumps(CFG))
            watcher = GainWatcher(p, settings(), folder, period=.02)
            try:
                m = MitAssist(settings())
                bus = Mock()
                bus.send_batch.return_value = True
                cmd = lambda stamp: m.command(bus, target(2), ZERO, stamp, {'gripper_effort': 500})
                tmp = p.with_suffix('.tmp')
                time.sleep(.01)
                tmp.write_text(json.dumps(dict(CFG, kp=5)))
                tmp.replace(p)
                revision = p.stat().st_mtime_ns
                m.retune(wait_for(watcher.take), 1.)
                cmd(1.01)
                self.assertFalse(ack.exists())
                bus.send_batch.return_value = False
                self.assertIsNone(cmd(1.31))
                self.assertNotIn('sent_tau', m.last)
                self.assertFalse(ack.exists())
                bus.send_batch.return_value = True
                applied = cmd(1.32)
                self.assertIsNotNone(applied)
                decoded = np.array([decode_mit(b) for _, b in bus.send_batch.call_args.args[0][:6]])
                np.testing.assert_equal(m.last['sent_tau'], decoded[:, 4])
                np.testing.assert_equal(applied[:6], decoded[:, 0])
                wait_for(ack.exists)
                reply = json.loads(ack.read_text())
                self.assertTrue(reply['ok'])
                self.assertEqual(reply['mtime_ns'], revision)
                self.assertEqual(reply['kp'], [5.] * 6)
                tmp.write_text(json.dumps(dict(CFG, enabled=False)))
                tmp.replace(p)
                wait_for(lambda: not json.loads(ack.read_text())['ok'])
                self.assertIsNone(watcher.take())
            finally:
                watcher.close()

    def test_time_precision_ring_and_legacy_analysis(self):
        with tempfile.TemporaryDirectory() as folder:
            telemetry = MitTelemetry(folder, rows=4)
            for i in range(7):
                now = 150000. + i/120
                telemetry.add(now, ZERO, ZERO, ZERO[:6], np.full(6, i), True, sent_at=now+.001)
            worker = telemetry.flush('offline', {})
            worker.join(3)
            self.assertFalse(worker.is_alive())
            path = next(Path(folder).glob('*.npz'))
            with np.load(path, allow_pickle=False) as z:
                data = z['data']
                self.assertEqual(data.dtype, np.float64)
                np.testing.assert_allclose(np.diff(data[:, 0]), 1./120, rtol=1e-8)
                np.testing.assert_allclose(data[:, 26] - data[:, 0], .001)
                np.testing.assert_equal(data[:, 19], np.arange(3, 7))
                self.assertEqual(z['columns'][-1], 't_send')
            t = data[:, 0]
            np.testing.assert_allclose(speed_rad_s((t - t[0])[:, None], t), 1.)
            legacy = Path(folder) / 'legacy.npz'
            np.savez(legacy, data=data[:, :26].astype(np.float32), stop_reason='test')
            out = io.StringIO()
            with np.errstate(all='raise'), redirect_stdout(out):
                summarize(path)
                summarize(legacy)
            self.assertIn('时间戳重复', out.getvalue())
            self.assertIn('指令发送', out.getvalue())


if __name__ == '__main__':
    unittest.main()
