"""Synthetic timing traces. No network, devices, credentials or system clocks."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from . import wifi_trace_report as report
else:
    import wifi_trace_report as report


def row(n, seq, mono, *, direction='rx', lag=1, result=0, drops=0, offset=10_000,
        session=100, kernel=True):
    wall = (mono+offset)*report.MS
    return dict(n=n, session=session, seq=seq, mono_ns=mono*report.MS, wall_ns=wall,
                kernel_ns=wall-lag*report.MS if direction == 'rx' and kernel else 0,
                direction=direction, result=result, drops=drops, size=500,
                kind='LINK_STOP' if direction == 'event' else 'ACK')


def tx(n, seq, mono, **kwargs):
    # The two computers have deliberately incompatible wall clocks.
    return row(n, seq, mono, direction='tx', offset=999_999, **kwargs)


def down(host, cat):
    return report.analyse(host, cat)['sessions'][0]['cat_to_host']


class TraceTests(unittest.TestCase):
    def test_late_valid_ack_separate_from_lease_progress(self):
        host = [row(1, 1, 0), row(2, 3, 3), row(3, 2, 50, result=1), row(4, 4, 125)]
        d = down(host, [tx(i, i, i) for i in range(1, 5)])
        self.assertEqual(d['accepted_out_of_order'], 1)
        self.assertEqual(d['rejected'], {})
        self.assertEqual(d['accepted_gap']['max_ms'], 122)

    def test_concentration_at_kernel(self):
        host = [row(i+1, i, t) for i, t in enumerate([0, 132, 133, 134, 135])]
        cat = [tx(i+1, i, 5000+30*i) for i in range(5)]
        d = down(host, cat)
        self.assertEqual(d['worst_burst'], dict(count=4, first_seq=1, last_seq=4,
                                                tx_span_ms=90, kernel_span_ms=3))
        self.assertEqual(d['kernel_gap']['max_ms'], 132)
        self.assertEqual(d['accepted_gap']['over_120ms'], 1)
        self.assertEqual(d['longest_accepted_gaps'][0]['tx_span_ms'], 30)

    def test_stall_after_kernel_and_socket_drop_count(self):
        host = [row(1, 1, 1, drops=5), row(2, 2, 150, lag=146, drops=8)]
        d = down(host, [tx(1, 1, 10), tx(2, 2, 14)])
        self.assertEqual(d['kernel_gap']['max_ms'], 4)
        self.assertEqual(d['kernel_to_app']['max_ms'], 146)
        self.assertEqual(d['socket_drops_delta'], 3)
        self.assertEqual(d['accepted_gap']['max_ms'], 149)
        self.assertEqual(d['missing_in_overlap'], 0)

    def test_edges_retry_failure_and_late_receipt(self):
        seqs = [1, 2, 3, 4, 5, 6, 7, 8, 9, 9]
        cat = [tx(i+1, s, 3*i, result=105 if i in (4, 8) else 0)
               for i, s in enumerate(seqs)]
        host = [row(1, 2, 1), row(2, 4, 2), row(3, 3, 3, result=-2),
                row(4, 4, 4, result=-2), row(5, 7, 8)]
        d = down(host, cat)
        self.assertEqual(d['edge_tx'], 3)  # 1, 8, 9
        self.assertEqual(d['missing_in_overlap'], 1)  # 6
        self.assertEqual(sum(d['send_errors'].values()), 2)
        self.assertEqual(d['reordered'], 1)
        self.assertEqual(d['duplicate'], 1)
        self.assertEqual(d['matched'], 4)

    def test_holes_do_not_count_as_loss(self):
        host = [row(15, 3, 8), row(18, 6, 309)]
        cat = [tx(i, i, i*3) for i in range(1, 9)]
        info = report.analyse(host, cat)
        self.assertTrue(info['host']['wrapped'])
        self.assertEqual(info['host']['discontinuities'], 1)
        d = info['sessions'][0]['cat_to_host']
        self.assertEqual(d['missing_in_overlap'], 0)
        self.assertEqual(d['unknown_tx'], 2)
        self.assertEqual(d['accepted_gap']['count'], 0)

    def test_clock_step_and_missing_kernel_metadata(self):
        host = [row(1, 1, 100, drops=-1), row(2, 2, 101, offset=20000, lag=10001, drops=-1),
                row(3, 3, 103, offset=20000, kernel=False, drops=-1),
                row(4, 4, 104, offset=20000, lag=10003, drops=-1)]
        info = report.analyse(host, [])
        self.assertEqual(info['host']['clock_discontinuities'], 1)
        d = info['sessions'][0]['cat_to_host']
        self.assertEqual(d['kernel_to_app']['max_ms'], 1)
        self.assertEqual(d['kernel_gap']['count'], 0)
        self.assertEqual(d['app_gap']['max_ms'], 2)
        self.assertEqual(d['missing_kernel_samples'], 3)
        self.assertIsNone(d['socket_drops_delta'])

    def test_sessions_event_context_and_invalid_rows(self):
        host = [row(1, 0, 0, session=0), row(2, 5, 1), tx(3, 10, 54),
                row(4, 0, 121, result=-1), row(5, 0, 125, direction='event'),
                row(6, 5, 130, session=200)]
        host[2]['wall_ns'] = 10054*report.MS
        cat = [tx(1, 5, 30, session=200), row(2, 10, 55)]
        info = report.analyse(host, cat)
        self.assertEqual(info['host']['unpaired_rows'], 1)
        s1, s2 = info['sessions']
        self.assertEqual(s1['cat_to_host']['matched'], 0)
        self.assertEqual(s1['host_to_cat']['matched'], 1)
        self.assertEqual(s2['cat_to_host']['matched'], 1)
        event = s1['host_events'][0]
        self.assertEqual(event['valid_rx_age_ms'], 124)
        self.assertEqual(event['rx_age_ms'], 4)
        self.assertEqual(event['tx_age_ms'], 71)
        self.assertIn('LINK_STOP', report.render(info))
        self.assertIn('没有已配对', report.render(report.analyse([], [])))

    def test_kernel_arrival_before_protection_event(self):
        host = [row(1, 9, 0), row(2, 0, 130, direction='event'), row(3, 10, 140, lag=130)]
        cat = [tx(10, 9, 0), tx(11, 10, 10)]
        result = report.analyse(host, cat)
        event = result['sessions'][0]['host_events'][0]
        self.assertEqual(event['queued_before_event_ms'], 120)
        self.assertEqual(event['queued_seq'], 10)
        self.assertIn('事件后记入接收日志', report.render(result))
        self.assertEqual(result['sessions'][0]['cat_to_host']['mean_ack_bytes'], 500)

    def test_cli_reads_real_ring_format(self):
        with tempfile.TemporaryDirectory() as td, patch.object(sys, 'path', sys.path.copy()):
            src = Path(__file__).resolve().parents[1]/'arm/piper_teleop_cat_door'
            sys.path.insert(0, str(src))
            import wifi_trace as wt
            files = [Path(td)/name for name in ('host.bin', 'cat.bin')]
            for path, dr in zip(files, [1, 0]):
                path.write_bytes(wt.HEADER.pack(wt.MAGIC, 1, wt.ROW.size) +
                                 wt.ROW.pack(1, 123, 9, 100, 200, 0, -1, 96, 0, dr,
                                             wt.KIND_ID['FRAMES'], 1))
            args = ['report', '--host', str(files[0]), '--cat', str(files[1]), '--json']
            with patch.object(sys, 'argv', args), redirect_stdout(io.StringIO()) as buf:
                report.main()
            self.assertEqual(json.loads(buf.getvalue())['sessions'][0]['cat_to_host']['matched'], 1)


if __name__ == '__main__':
    unittest.main()
