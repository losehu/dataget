"""target_history_v1 edge cases: recording-only recovery of lost WiFi targets.

No sockets, CAN, numpy or hardware. The end-to-end packet-loss runs live in
test_async_follow_integration; this file pins down what must be refused.
"""
import struct
import threading
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from cat_side import wired_node as cat
import wired_client as w
from link_timing import WIFI_TIMING

CLOCK = (1000., 1000.)  # Cat (monotonic, raw); host raw maps 1:1 at raw_offset 0


def frames(n):
    joints = [[cid, struct.pack('>ii', n, -n).hex()] for cid in (0x155, 0x156, 0x157)]
    return joints + [[0x159, struct.pack('>iHBB', 1000 + n, 500, 1, 0).hex()]]


class CatRecoveryRules(unittest.TestCase):
    def setUp(self):
        self.targets = cat.LatestTarget()
        self.targets.applied.append((10, 999.900))  # last real CAN write

    def recover(self, history, seq=14, sent=1000.):
        message = dict(target_seq=seq, frames=frames(seq), raw_offset=0., history=history)
        return self.targets.recover_skipped(message, sent, 500, clock=CLOCK)

    def entry(self, n, at):
        return [n, at, frames(n)]

    def test_fills_the_gap_in_order_and_skips_already_written(self):
        got = self.recover([self.entry(10, 999.89), self.entry(11, 999.92), self.entry(12, 999.95)])
        self.assertEqual([(n, stamp) for n, stamp, _ in got], [(11, 999.92), (12, 999.95)])
        self.assertEqual(got[0][2], frames(11))  # exact frames, for the recorder

    def test_stamps_outside_the_neighbouring_writes_are_dropped(self):
        # Not after the previous write, not before this write, or not increasing.
        self.assertEqual(self.recover([self.entry(11, 999.900)]), [])
        self.assertEqual(self.recover([self.entry(11, 1000.)]), [])
        got = self.recover([self.entry(11, 999.95), self.entry(12, 999.93)])
        self.assertEqual([n for n, _, _ in got], [11])

    def test_malformed_history_is_ignored_entirely(self):
        bad = [
            [self.entry(11, 999.92)] * 4,                           # more than carried
            [[11, 999.92]],                                         # missing frames
            [['11', 999.92, frames(11)]],                           # seq type
            [[11, float('nan'), frames(11)]],                       # time
            [self.entry(14, 999.92)],                               # not older than this write
            [[11, 999.92, frames(11)[:3]]],                         # different frame layout
            [[11, 999.92, frames(11)[:3] + [[0x159, 'ff'*8]]]],     # invalid CAN payload
        ]
        for history in bad:
            with self.subTest(history=str(history)[:60]):
                self.assertEqual(self.recover(history), [])
        message = dict(target_seq=14, frames=frames(14), history=[self.entry(11, 999.92)])
        self.assertEqual(self.targets.recover_skipped(message, 1000., 500, clock=CLOCK), [])

    def test_first_write_of_a_session_recovers_nothing(self):
        self.targets.applied.clear()
        self.assertEqual(self.recover([self.entry(11, 999.92)]), [])

    def test_receipt_marks_recovered_entries_and_newest_is_the_write(self):
        got = self.recover([self.entry(11, 999.92)])
        message = dict(target_seq=14, frames=frames(14))
        reply = dict(sent=1000.)
        self.targets.confirm(message, reply, False, got)
        self.assertEqual(reply['applied'][-2:], [(11, 999.92, cat.RECOVERED), (14, 1000.)])
        # The next packet carries #11 again: it must not be recorded twice.
        self.assertEqual(self.recover([self.entry(11, 999.92)], seq=15, sent=1000.01), [])


class HostReceiptRules(unittest.TestCase):
    def setUp(self):
        self.now = 10.
        self.link = l = w.Link.__new__(w.Link)
        l.lock = threading.RLock()
        l.cfg = dict(connection_profile='wifi')
        l.metadata = dict(async_follow_v1=True, follow_mode_with_target=True, target_history_v1=True)
        l.timing, l.operation, l.clock_recovery = WIFI_TIMING, 'op', None
        l.actor = (None, None, None, threading.Event())
        l.clock = NS(uncertainty=.0001)
        l.send = Mock(side_effect=lambda *a, **kw: (
            self.now, dict(target_offset=100., target_uncertainty=.0001, raw_sent=self.now)))
        changes = patch.object(w, 'time', NS(monotonic=lambda: self.now))
        changes.start()
        self.addCleanup(changes.stop)
        l.start_async_follow()

    def submit(self, n):
        self.now = 10 + n / 120
        self.assertEqual(self.link.submit_target([(0x155, bytes(8))]), n)
        return self.link.send.call_args.kwargs

    def ack(self, n, tail):
        request = self.link.stream.pending[n].request
        return dict(target_seq=n, request=request, operation='op', ok=True,
                    sent=tail[-1][1], applied=tail)

    def test_carried_history_is_sent_only_when_negotiated(self):
        self.assertNotIn('history', self.submit(1))
        self.assertEqual([e[0] for e in self.submit(2)['history']], [1])
        self.link.metadata.pop('target_history_v1')
        self.assertNotIn('history', self.submit(3))

    def test_recovered_receipt_is_flagged(self):
        for n in (1, 2, 3):
            self.submit(n)
        tail = [[1, 110.], [2, 110.01, 'history'], [3, 110.02]]
        self.link.stream.acknowledge(self.link, self.ack(3, tail), 10.03)
        self.assertEqual([(r.seq, r.recovered) for r in self.link.drain_targets()],
                         [(1, False), (2, True), (3, False)])

    def test_history_entry_as_newest_or_without_negotiation_is_refused(self):
        for n in (1, 2):
            self.submit(n)
        with self.assertRaisesRegex(RuntimeError, '缺少实际下发时间'):
            self.link.stream.acknowledge(self.link, self.ack(2, [[1, 110.], [2, 110.01, 'history']]), 10.02)
        self.link.metadata.pop('target_history_v1')
        with self.assertRaisesRegex(RuntimeError, '顺序异常'):
            self.link.stream.acknowledge(self.link, self.ack(2, [[1, 110., 'history'], [2, 110.01]]), 10.02)
        self.assertFalse(self.link.drain_targets())


if __name__ == '__main__':
    unittest.main()
