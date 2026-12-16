"""Offline ACK and recording checks. No network, CAN or camera access."""
import json
from pathlib import Path
import queue
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import control
import remote_recorder
from remote_recorder import RemoteEpisode
import wired_client


class CatSampleKeyTests(unittest.TestCase):
    def setUp(self):
        self.clock = SimpleNamespace(offset=-1234567.125, uncertainty=.0005)
        self.clock.local = lambda stamp: stamp - self.clock.offset
        self.link = SimpleNamespace(clock=self.clock, last_rpc_rtt_ms=2.5,
                                    healthy=Mock(return_value=True), rpc=Mock())
        link = patch.object(wired_client, 'get_link', return_value=self.link)
        link.start()
        self.addCleanup(link.stop)
        self.bus = wired_client.RemoteBus()
        self.episode = object.__new__(RemoteEpisode)
        self.episode.raw = queue.Queue()
        self.episode.stop = threading.Event()
        self.episode.link = self.link
        self.sent = 123.12345678901234

    def ack(self):
        self.link.rpc.return_value = dict(ok=True, sent=self.sent)
        self.assertTrue(self.bus.send_batch([], follow=True))
        self.assertEqual(self.bus.last_send_monotonic, self.sent - self.clock.offset)
        self.assertEqual(self.bus.last_cat_sent, self.sent)

    def test_exact_stamp_survives_clock_updates_for_history_and_live_samples(self):
        self.ack()
        local = self.bus.last_send_monotonic
        self.assertNotEqual(local + self.clock.offset, self.sent)  # Rounding alone can break the key.
        self.clock.offset += .003
        frozen = self.clock.offset
        sample = dict(t=local - .01, t_send=local, base_cmd_t=local - .02,
                      leader_times=[local - .015], leader=[.25], base_cmd=[.1, .2, .3])
        control.freeze_remote_timing(sample, self.bus, self.link)
        self.assertEqual(sample['t_send'], local)
        self.episode.append_raw(sample)
        self.clock.offset += .1
        self.link.rpc.return_value = dict(ok=True, sent=self.sent + .01)
        self.bus.send_batch([], follow=True)
        history = self.episode.mapped(sample, self.clock.offset)
        live = self.episode.mapped(*self.episode.raw.get_nowait())
        self.assertEqual(history, live)
        row = json.loads(json.dumps(live, separators=(',', ':')))
        self.assertIs(type(row['cat_sent']), float)
        self.assertEqual(row['cat_sent'].hex(), self.sent.hex())
        for key in ('t', 't_send', 'base_cmd_t'):
            self.assertEqual(row[key], sample[key] + frozen)
        self.assertEqual(row['leader_times'], [sample['leader_times'][0] + frozen])
        self.assertEqual(row['network_clock_uncertainty_ms'], .5)
        self.assertEqual(row['network_rtt_ms'], 2.5)
        self.assertNotIn('_cat_mono_offset', row)

    def test_skips_and_failures_clear_previous_ack(self):
        self.assertIsNone(self.bus.last_cat_sent)
        self.ack()
        self.link.rpc.return_value = None
        self.assertFalse(self.bus.send_batch([], follow=True))
        self.assertIsNone(self.bus.last_send_monotonic)
        self.assertIsNone(self.bus.last_cat_sent)
        self.ack()
        self.link.healthy.return_value = False
        with self.assertRaises(RuntimeError):
            self.bus.send_batch([], follow=True)
        self.assertIsNone(self.bus.last_cat_sent)
        self.link.healthy.return_value = True
        self.ack()
        self.link.rpc.side_effect = RuntimeError('rejected')
        with self.assertRaisesRegex(RuntimeError, 'rejected'):
            self.bus.send_batch([], follow=True)
        self.assertIsNone(self.bus.last_cat_sent)

    def test_legacy_and_diagnostic_rows_do_not_get_a_synthetic_key(self):
        sample = dict(t=10., t_send=10.01)
        self.assertEqual(self.episode.mapped(sample, 2.), dict(t=12., t_send=12.01))
        for bus in (self.bus, SimpleNamespace(last_send_monotonic=10.01)):
            row = sample.copy()
            control.freeze_remote_timing(row, bus, self.link)
            self.assertNotIn('cat_sent', self.episode.mapped(row, 2.))


class SealTailTests(unittest.TestCase):
    @staticmethod
    def row(key):
        return dict(t=key - 5., t_send=key - 4., cat_sent=key, _cat_mono_offset=4.)

    def run_finish(self, history, cutoff, *, live=(), reason=None, discard=False,
                   diagnostic=False, local_can=1, request='current', on_wait=None):
        ep = object.__new__(RemoteEpisode)
        ep.request = 'current'
        ep.start_command = dict(type='START', request=ep.request)
        ep.controller = SimpleNamespace(lock=threading.Lock(), history=list(map(self.row, history)),
                                        request_stop=Mock())
        ep.sent_samples = ep.dropped_samples = 0
        ep.diagnostic, ep.discard_requested, ep.abort_reason = diagnostic, False, None
        ep.stop, ep.done, ep.raw, ep.pending = threading.Event(), threading.Event(), queue.Queue(), queue.Queue()
        ep.error, ep.quality = None, dict(issues=[])
        ep._complete = Mock()
        ep.arm_side_summary = Mock(return_value='test')
        status = dict(request=request, frames=2, started=0., local_can=local_can)
        clock = SimpleNamespace(local=float, offset=400.)
        ep.link = SimpleNamespace(last_status=dict(acquisition=dict(record=status)),
                                  healthy=lambda: True, clock=clock)
        messages = []
        now = [0.]

        def send(msg):
            self.assertFalse(ep.controller.lock.locked())
            messages.append(msg)
            if msg['type'] == 'SEAL':
                status['sealed_key'] = cutoff
                # A control cycle passed append_raw's stop check just before
                # UI detachment and only reaches the queue during SEAL.
                ep.raw.put((self.row(999.), 4.))
            if msg['type'] in ('FINISH', 'DISCARD'):
                status.update(request=ep.request)

        def wait(seconds):
            self.assertFalse(ep.controller.lock.locked())
            now[0] += seconds
            if messages[-1]['type'] in ('FINISH', 'DISCARD'):
                status['done'] = True
            elif on_wait:
                on_wait(status, ep.controller.history)

        ep.cameras = SimpleNamespace(errors={}, send_record=send)
        for key in live:
            ep.append_raw(self.row(key))
        if discard:
            ep.discard()
        else:
            ep.finish(reason)
        with patch.object(remote_recorder, 'time', SimpleNamespace(monotonic=lambda: now[0], sleep=wait)):
            ep.run([self.row(1.)])
        self.assertIsNone(ep.error)
        ep._complete.assert_called_once()
        ep.controller.request_stop.assert_not_called()
        self.assertEqual(ep.sent_samples, sum(len(m.get('samples', [])) for m in messages))
        return messages, now[0] - .008  # Last sleep was waiting for DONE after FINISH.

    def test_late_ack_is_sent_once_with_frozen_conversion(self):
        final = 4.12345678901234
        def ack(status, history):
            history.extend([self.row(final), self.row(final + .01)])
        messages, elapsed = self.run_finish([1., 2., 3., 3.], final, live=[2.], on_wait=ack)
        self.assertEqual([m['type'] for m in messages],
                         ['START', 'SAMPLES', 'SEAL', 'SAMPLES', 'SAMPLES', 'FINISH'])
        self.assertEqual(messages[2], dict(type='SEAL', request='current'))
        rows = [s for m in messages for s in m.get('samples', [])]
        self.assertEqual([s['cat_sent'] for s in rows], [2., 3., final])
        self.assertEqual(rows[-1]['t_send'], final)
        self.assertLess(elapsed, 1.)

    def test_history_only_is_batched_without_replaying_start_or_crossing_cutoff(self):
        messages, _ = self.run_finish(range(1, 265), 260.)
        batches = [m['samples'] for m in messages if m['type'] == 'SAMPLES']
        self.assertEqual([len(b) for b in batches], [120, 120, 19])
        self.assertEqual([s['cat_sent'] for b in batches for s in b], list(range(2, 261)))

    def test_waits_for_this_request_and_never_substitutes_a_later_ack(self):
        replies = iter([('previous', 4.), ('current', 3.)])
        def status_update(status, history):
            status['request'], status['sealed_key'] = next(replies)
        messages, elapsed = self.run_finish([1., 2., 4.], None, on_wait=status_update)
        self.assertAlmostEqual(elapsed, .016)
        self.assertEqual([s['cat_sent'] for m in messages for s in m.get('samples', [])], [2.])

    def test_timeout_still_finishes_without_faking_missing_key(self):
        for cutoff in (None, 3.):
            with self.subTest(cutoff=cutoff):
                messages, elapsed = self.run_finish([1., 2.], cutoff)
                self.assertAlmostEqual(elapsed, 1.)
                self.assertEqual(messages[-1]['type'], 'FINISH')
                keys = [s['cat_sent'] for m in messages for s in m.get('samples', [])]
                self.assertEqual(keys, [] if cutoff is None else [2.])

    def test_empty_or_already_sent_cutoff_finishes_immediately(self):
        for cutoff in (0., 1.):
            messages, elapsed = self.run_finish([1., 2.], cutoff)
            self.assertEqual([m['type'] for m in messages], ['START', 'SEAL', 'FINISH'])
            self.assertEqual(elapsed, 0.)

    def test_old_peer_wrong_request_diagnostics_and_cancellation_do_not_seal(self):
        for opts in (dict(local_can=None), dict(request='previous'), dict(diagnostic=True),
                     dict(reason='abort'), dict(discard=True)):
            with self.subTest(opts=opts):
                messages, elapsed = self.run_finish([1., 2.], 2., **opts)
                self.assertEqual([m['type'] for m in messages],
                                 ['START', 'DISCARD' if opts.get('discard') else 'FINISH'])
                self.assertEqual(elapsed, 0.)


if __name__ == '__main__':
    unittest.main()
