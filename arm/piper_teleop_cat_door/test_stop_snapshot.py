"""Real detached writer, synthetic ring. No hardware, network or production logs."""
import gzip
import json
import os
from pathlib import Path
import socket
import tempfile
import time
import unittest
from unittest.mock import patch

import wifi_trace as wt


class SnapshotTest(unittest.TestCase):
    def test_both_roles_ten_seconds_and_no_payload(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp), \
                patch.object(wt, 'BASE', Path(tmp)), \
                patch.object(os, 'posix_fallocate', lambda fd, offset, size: os.ftruncate(fd, size), create=True):
            traces = []
            folder = Path(tmp)/'.cache'/'piper-stop-traces'
            try:
                for role in ('host', 'cat'):
                    t = wt.Trace(type('Sock', (), {'setsockopt': lambda *a: None})(), role, capacity=64)
                    traces.append(t)
                    t.notifier = wt._start_writer(role)
                    t.pair('not-logged', 'not-logged')
                at = time.monotonic()
                for t in traces:
                    for seq, dt in enumerate([-11., -9., 0., 9., 11.]):
                        with patch.object(wt.time, 'monotonic_ns', return_value=int((at+dt)*1e9)):
                            t.write(1, dict(seq=seq, type='ACK', payload='not-logged'))
                    wt.notify(t.notifier, 'watchdog', at, guard=4)
                saw_partial = set()
                complete = {}
                until = at + 16
                while time.monotonic() < until and len(complete)<2:
                    for name in folder.glob('*.json.gz'):
                        with gzip.open(name, 'rt') as file:
                            text = file.read()
                        self.assertNotIn('not-logged', text)
                        data = json.loads(text)
                        role = data['role']
                        if not data['final']:
                            saw_partial.add(role)
                        else:
                            complete[role] = data
                    time.sleep(.05)
                self.assertEqual(saw_partial, {'cat','host'})
                self.assertEqual(set(complete), saw_partial)
                for path in folder.glob('*.json.gz'):
                    rows = list(wt.read_trace(path))
                    self.assertEqual([r['seq'] for r in rows], [1, 2, 3])
                    self.assertTrue(all(r['kind']=='ACK' and r['direction']=='rx' for r in rows))
                for report in complete.values():
                    self.assertEqual([r[2] for r in report['rows']], [1,2,3])
                    self.assertEqual(report['events'][0]['guard'], 4)
                    self.assertGreaterEqual(report['saved_ns'], report['end_ns'])
                self.assertEqual(complete['cat']['rows'][0][1], complete['host']['rows'][0][1])
            finally:
                for t in traces:
                    t.close()

    def test_watchdog_always_stops_before_reporting(self):
        from types import SimpleNamespace as NS
        from unittest.mock import Mock
        import hardware
        for code, control, ui, peer in [(2, .201, 0, 0), (3, 0, .601, 0), (4, 0, 0, .121)]:
            with self.subTest(code=code):
                calls = []
                armed, stop, closed = Mock(), Mock(), Mock()
                armed.is_set.return_value = True
                stop.is_set.return_value = closed.wait.return_value = False
                reason = NS(value=0)
                with patch.object(hardware.time, 'monotonic', return_value=100.), \
                     patch.object(hardware, 'emergency', side_effect=lambda _: calls.append('stop')), \
                     patch.object(wt, 'notify', side_effect=lambda *a, **kw: calls.append(kw['guard'])):
                    hardware.watchdog(os.getppid(), NS(value=100-control), NS(value=100-ui),
                                      armed, stop, closed, (), NS(value=100-peer), reason, None)
                self.assertEqual(reason.value, code)
                self.assertEqual(calls, ['stop', code] + ['stop']*9)

    def test_unavailable_or_full_notifier_cannot_raise(self):
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        with a, b:
            a.setblocking(False)
            for _ in range(500):
                wt.notify(a, 'watchdog', 123., guard=2)
            b.close()
            wt.notify(a, 'watchdog', 124.)
        wt.notify(None, 'unused', 1.)
