"""Archive transactions with a synthetic Cat and a stub encoder. No SSH or CAN."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import sys
from pathlib import Path
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import av
import h5py
import numpy as np

import video_archive as packer
import video_episode as codec
import live_archive as live


def sha(data):
    return hashlib.sha256(data).hexdigest()


def cat_payload(*, video_frames=3, corrupt=False, offset=0):
    video = io.BytesIO()
    with av.open(video, 'w', format='mp4') as mux:
        stream = mux.add_stream('libx265', rate=30)
        stream.width, stream.height, stream.pix_fmt = 128, 72, 'yuv420p'
        stream.options = {'g': '15', 'x265-params': 'pools=none:frame-threads=1:log-level=error'}
        for i in range(video_frames):
            frame = av.VideoFrame.from_ndarray(np.full((72, 128, 3), i * 12, 'u1'), format='rgb24')
            frame.pts = i + offset
            mux.mux(stream.encode(frame))
        mux.mux(stream.encode())
    mp4 = video.getvalue()
    payload = io.BytesIO()
    names = ['cam0', 'cam1', 'cam2']
    cfg = dict(width=128, height=72, fps=30, cameras=[dict(name=c) for c in names])
    with h5py.File(payload, 'w') as f:
        f.attrs.update(episode_id=1, review_status='accepted', complete=True, quality_checked=True,
                       archive_format=codec.FORMAT, archive_encoder='rk3588_mpp',
                       config_json=json.dumps(cfg), fps=30)
        for key in ('action', 'leader/qpos', 'observations/qpos'):
            f.create_dataset(key, shape=(3, 7))
        for key in ('timestamp', 'timing/anchor_monotonic'):
            f.create_dataset(key, data=np.arange(3)/30)
        for cam in names:
            f.create_dataset('timing/'+cam+'/capture_monotonic', data=np.arange(3)/30)
            ds = f.create_dataset('observations/images/'+cam, data=np.frombuffer(mp4, 'u1'))
            ds.attrs.update(video_codec='hevc', video_container='mp4', video_frames=3,
                            video_sha256='0'*64 if corrupt and cam == 'cam2' else sha(mp4),
                            video_pix_fmt='yuv420p', video_gop=15)
    return payload.getvalue()


def interrupted_payload(i, *, status='discarded', legacy=False, finalized=False, corrupt=False):
    buf = io.BytesIO(cat_payload(corrupt=corrupt))
    with h5py.File(buf, 'r+') as f:
        f.attrs.update(episode_id=i, complete=False, error='控制停止',
                       review_status='accepted' if status == 'retained_issues' else status,
                       retained_with_issues=status == 'retained_issues')
        if status == 'pending':
            del f.attrs['episode_id']
        if not legacy:
            f.attrs.update(recording_aborted=True, video_finalized=finalized)
        if not finalized:
            for ds in f['observations/images'].values():
                for k in list(ds.attrs):
                    del ds.attrs[k]
    return buf.getvalue()


def unjoined_payload(*, aborted=False, corrupt=False):
    """The RK3588 has sealed the MP4s but never reached join_host()."""
    data = (interrupted_payload(1, finalized=True, corrupt=corrupt) if aborted
            else cat_payload(corrupt=corrupt))
    buf = io.BytesIO(data)
    with h5py.File(buf, 'r+') as f:
        del f['leader']
        f.attrs.update(recording_host='cat', local_can_version=1, complete=False,
                       review_status='discarded', operator_discarded=not aborted,
                       recording_aborted=aborted, video_finalized=True,
                       quality_checked=not aborted, quality_json=json.dumps(dict(
                           operator_discarded=not aborted, recording_aborted=aborted,
                           local_can=dict(version=1, host_metadata_matched_frames=0))))
    return buf.getvalue()


class ArchivePackingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        state = patch.object(live, 'STATE', root / 'state')
        state.start()
        self.addCleanup(state.stop)
        python = patch.object(live, 'VIDEO_PYTHON', Path(sys.executable))
        python.start()
        self.addCleanup(python.stop)
        opts = SimpleNamespace(archive_root=root/'archive', compress_hevc=True,
                               rate_mb_s=12, rate_recording_mb_s=0, quiet_s=5)
        self.client = live.Archiver(opts)
        self.addCleanup(self.client.log.close)
        self.batch = self.client.ensure_dest()
        self.sums = self.batch/'SHA256.json'
        self.jobs = self.batch/'.hevc'
        encoder = patch.object(codec, 'convert', side_effect=self.encode)
        self.convert = encoder.start()
        self.addCleanup(encoder.stop)

    @staticmethod
    def encode(source, candidate, original):
        # The actual video validation is exercised in test_video_episode.py.
        with candidate.open('xb') as output:
            output.write(b'encoded-' + original.encode())
        return dict(frames=3, cameras=['cam0'], fps=30, width=1280, height=720)

    def move(self, i, status='accepted', reply=None, *, payload=None, report=None, diagnostic=False):
        stem = 'episode_%06d' % i
        folder = 'discarded' if status == 'discarded' else 'raw'
        name = stem + ('.aborted.hdf5' if status == 'pending' else '.hdf5')
        rel = folder + '/' + name
        entry = dict(file=rel, id=i, status=status, frames=3)
        buf = io.BytesIO()
        with h5py.File(buf, 'w') as f:
            retained = status == 'retained_issues'
            f.attrs.update(episode_id=i, review_status='accepted' if retained else status,
                           retained_with_issues=retained)
            f.create_dataset('action', shape=(3, 7))
        data = buf.getvalue() if payload is None else payload
        payloads = {rel: data, folder + '/' + stem + '.quality.json': b'{}'}
        if report is not None:
            payloads['raw/' + stem + '.aborted.status.json'] = json.dumps(report).encode()
        files = {k: [1, 2, len(v), 1000000000] for k, v in payloads.items()}
        sums = {k: sha(v) for k, v in payloads.items()}
        job = self.jobs/(stem + '.job')

        def acknowledge(**req):
            self.assertEqual(req, dict(op='delete', entry=entry, files=files, sha=sums))
            self.assertFalse(job.exists())
            self.assertEqual((self.batch/rel).read_bytes(), data)
            self.assertEqual(packer.read(self.sums)[rel], sums[rel])
            if isinstance(reply, Exception):
                raise reply
            if reply is not None:
                return reply
            return dict(t='deleted', id=i, removed=list(files), free=1000)

        peer = Mock()
        self.peer = peer
        peer.rpc.side_effect = acknowledge
        ordered = [payloads[k] for k in sorted(files)]
        peer.read_exact.side_effect = ordered
        peer.read.side_effect = [head for block in ordered for head in (
            dict(t='d', n=len(block)), dict(t='end', sha=sha(block), size=len(block)))]
        snap = dict(groups={str(i): files}, entries={str(i): entry})
        self.snapshot = snap
        work, _ = self.client.eligible(snap)
        self.assertEqual(len(work), 1)
        self.client.move_episode(peer, *work[0])
        self.assertEqual(peer.rpc.call_count, int(status != 'pending' and not diagnostic))
        return self.batch/rel, job

    def check_packed(self, source, job):
        self.assertFalse(job.exists())
        self.assertFalse(job.with_suffix('.original').exists())
        self.assertFalse(job.with_suffix('.building').exists())
        row = packer.read(job.with_suffix('.done'))
        self.assertEqual(row['sha256'], packer.digest(source))
        self.assertEqual(packer.read(self.sums)[row['file']], row['sha256'])
        self.assertEqual(source.read_bytes(), b'encoded-' + row['original_sha256'].encode())
        self.assertEqual(row['crf'], 21)

    def test_only_confirmed_moves_are_queued(self):
        for i, status in enumerate(('accepted', 'retained_issues', 'discarded'), start=1):
            source, job = self.move(i, status)
            self.assertEqual(packer.read(job)['original_sha256'], packer.digest(source))
        source, job = self.move(4, 'pending')
        self.assertTrue(source.exists())
        self.assertFalse(job.exists())
        self.assertEqual(self.client.status['copied_only'], 1)
        responses = [
            dict(t='deleted', id=5, incomplete=True, error='partial delete'),
            live.RemoteError(dict(error='unknown delete outcome')),
            dict(t='deleted', id=999, removed=['raw/episode_000007.hdf5', 'raw/episode_000007.quality.json']),
            dict(t='deleted', id=8, removed=['raw/episode_000008.hdf5']),
            {},
        ]
        for i, reply in enumerate(responses, start=5):
            source, job = self.move(i, reply=reply)
            self.assertTrue(source.exists())
            self.assertFalse(job.exists())
            self.assertIn(i, self.client.status['unconfirmed'])
        with self.assertRaises(ConnectionError):
            self.move(10, reply=ConnectionError('lost ACK'))
        self.assertIn(10, self.client.status['unconfirmed'])
        self.assertEqual(self.client.status['moved'], 3)
        self.assertEqual(len(list(self.jobs.glob('*.job'))), 3)
        self.convert.assert_not_called()

    def test_enqueue_error_does_not_rollback_confirmed_move(self):
        with patch.object(packer, 'enqueue', side_effect=OSError('disk full')):
            source, job = self.move(1)
        self.assertTrue(source.exists())
        self.assertFalse(job.exists())
        self.assertEqual(packer.read(self.sums)[str(source.relative_to(self.batch))], packer.digest(source))
        self.assertIn('disk full', self.client.status['compression_error'])

    def test_cat_hevc_checks_before_delete_and_never_encodes_again(self):
        data = cat_payload()
        source, job = self.move(1, payload=data)
        self.assertEqual(self.client.status['cat_hevc_verified'], 1)
        self.assertEqual(source.read_bytes(), data)
        self.assertEqual(packer.read(self.sums)['raw/'+source.name], sha(data))
        self.assertFalse(job.exists())
        self.client.publish(force=True, state='stopped')
        packer.import_batch(self.batch, live.STATE)
        self.assertFalse(job.exists())
        self.convert.assert_not_called()

    def test_legacy_abort_survives_review_isolated_and_deduplicated(self):
        data = interrupted_payload(1768, legacy=True)
        report = dict(recording_host='cat', path='/data/raw/episode_001768.aborted.hdf5',
                      frames=3, error='控制停止')
        self.client.publish(force=True, peer='192.168.56.1')
        src, job = self.move(1768, 'discarded', payload=data, report=report, diagnostic=True)
        self.assertFalse(src.exists() or job.exists())
        self.assertFalse(list(self.batch.rglob('episode_*')))
        self.assertFalse(self.client.rows)
        self.assertFalse(self.client.status.get('video_verify_errors'))
        self.assertEqual(self.client.status['moved'], 0)
        self.assertEqual(self.client.status['diagnostic_ids'], [1768])
        folder, = (self.client.root/'diagnostics').iterdir()
        receipt = packer.read(folder/'receipt.json')
        self.assertTrue(receipt['diagnostic_only'])
        for rel, digest in receipt['sha256'].items():
            self.assertEqual(packer.digest(folder/rel), digest)
        local = folder/receipt['entry']['file']
        self.assertEqual(local.read_bytes(), data)
        self.assertEqual(packer.read(folder/'raw/episode_001768.aborted.status.json'), report)

        snap = self.snapshot
        self.assertEqual(self.client.eligible(snap), ([], 0))
        restart = live.Archiver(self.client.o)
        self.addCleanup(restart.log.close)
        restart.publish(force=True, peer='192.168.56.1')
        self.assertEqual(restart.eligible(snap), ([], 0))
        self.assertEqual(restart.status['diagnostic_ids'], [1768])
        restart.publish(force=True, peer='192.168.1.3')
        self.assertTrue(restart.eligible(snap)[0])
        restart.publish(force=True, peer='192.168.56.1')
        signature = snap['groups']['1768'][receipt['entry']['file']]
        signature[3] += 1
        self.assertTrue(restart.eligible(snap)[0])
        signature[3] -= 1
        local.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        self.assertTrue(restart.eligible(snap)[0])
        self.move(1770)
        self.assertEqual([row['id'] for row in self.client.rows], [1770])

    def test_new_abort_including_sealed_video_never_moves_or_compresses(self):
        for i, status, finalized in ((8, 'pending', False), (9, 'retained_issues', True),
                                      (10, 'discarded', False)):
            data = interrupted_payload(i, status=status, finalized=finalized)
            self.move(i, status, payload=data, diagnostic=True)
            self.assertEqual(self.client.eligible(self.snapshot), ([], 0))
        self.assertFalse(self.client.rows)
        self.assertFalse(self.jobs.exists())
        self.assertEqual(self.client.status['copied_only'], 3)
        self.assertEqual(self.client.status['cat_hevc_verified'], 0)
        self.convert.assert_not_called()

    def test_ambiguous_abort_and_corrupt_finalized_stream_stay_errors(self):
        data = interrupted_payload(1, legacy=True)
        wrong = dict(recording_host='cat', path='/raw/episode_000001.aborted.hdf5',
                     frames=3, error='另一条')
        for payload, report in ((data, None), (data, wrong),
                                (interrupted_payload(1, finalized=True, corrupt=True), None)):
            with self.assertRaises(live.RemoteError):
                self.move(1, 'discarded', payload=payload, report=report)
            self.peer.rpc.assert_not_called()
            self.assertIn('1', self.client.status['video_verify_errors'])
        self.assertFalse((self.client.root/'diagnostics').exists())

    def test_normal_discard_still_checks_video_and_moves(self):
        buf = io.BytesIO(cat_payload())
        with h5py.File(buf, 'r+') as f:
            f.attrs.update(review_status='discarded', complete=False, operator_discarded=True,
                           recording_aborted=False, video_finalized=True)
        self.move(1, 'discarded', payload=buf.getvalue())
        self.assertEqual(self.client.status['cat_hevc_verified'], 1)
        self.assertFalse(self.client.status['diagnostic_ids'])

    def test_local_can_backspace_without_leader_moves_after_verification(self):
        self.client.verify_errors['1'] = 'previous verification failure'
        data = unjoined_payload()
        source, job = self.move(1, 'discarded', payload=data)
        self.assertEqual(source.read_bytes(), data)
        self.assertFalse(job.exists())
        self.assertEqual(self.client.status['cat_hevc_verified'], 1)
        self.assertFalse(self.client.status['video_verify_errors'])
        self.assertEqual(self.client.status['by_status'], {'discarded': 1})

    def test_local_can_sealed_abort_without_leader_keeps_source_once(self):
        report = dict(recording_host='cat', path='/raw/episode_000001.aborted.hdf5',
                      frames=3, error='控制停止')
        self.move(1, 'discarded', payload=unjoined_payload(aborted=True),
                  report=report, diagnostic=True)
        self.peer.rpc.assert_not_called()
        self.assertEqual(self.client.eligible(self.snapshot), ([], 0))
        self.assertEqual(self.client.status['diagnostic_ids'], [1])
        self.assertFalse(self.client.rows)

    def test_unjoined_video_still_requires_all_camera_streams(self):
        for aborted in (False, True):
            with self.subTest(aborted=aborted), self.assertRaisesRegex(live.RemoteError, 'SHA-256'):
                self.move(1, 'discarded', payload=unjoined_payload(aborted=aborted, corrupt=True))
            self.peer.rpc.assert_not_called()
        self.assertFalse((self.client.root/'diagnostics').exists())

    def test_unjoined_exception_requires_matching_discard_or_abort(self):
        path = self.batch/'discarded'/'episode_000001.hdf5'
        data = unjoined_payload()
        for changes in (dict(review_status='accepted'), dict(operator_discarded=False),
                        dict(complete=True), dict(quality_checked=False),
                        dict(host_metadata_matched_frames=3), dict(local_can_version=2),
                        dict(recording_host='arm'), dict(quality_json='{"operator_discarded":false}')):
            with self.subTest(changes=changes):
                path.write_bytes(data)
                with h5py.File(path, 'r+') as f:
                    f.attrs.update(changes)
                with self.assertRaisesRegex(ValueError, 'leader/qpos'):
                    codec.verify_cat(path, 1, 3, changes.get('review_status', 'discarded'))
        for field in ('leader/qpos', 'timestamp', 'observations/qpos',
                      'timing/anchor_monotonic', 'timing/cam2/capture_monotonic'):
            with self.subTest(field=field):
                path.write_bytes(data)
                with h5py.File(path, 'r+') as f:
                    if field in f:
                        del f[field]
                    f.create_dataset(field, shape=(2,))
                with self.assertRaisesRegex(ValueError, 'unaligned ' + field):
                    codec.verify_cat(path, 1, 3, 'discarded')

    def test_verification_backoff_is_not_a_drained_queue(self):
        opts = self.client.o
        opts.once = False
        opts.drain_when_parent_gone = True
        rel = 'raw/episode_000001.hdf5'
        peer = Mock()
        peer.hello = {}
        peer.rpc.return_value = dict(free=200, total=500, recording=False,
                                     groups={'1': {rel: [1, 2, 100, 0]}},
                                     entries={'1': dict(id=1, status='accepted', file=rel)})
        with (patch.object(live, 'mounted_peer', return_value=next(iter(live.LOCAL_FOR_PEER))),
              patch.object(live, 'Remote', return_value=peer),
              patch.object(self.client, 'maintain_compressor'),
              patch.object(self.client, 'parent_gone', return_value=True),
              patch.object(self.client, 'move_episode',
                           side_effect=live.RemoteError(dict(error='视频校验失败'))) as move):
            self.assertEqual(self.client.run(), 1)
        move.assert_called_once()
        status = self.client.status
        self.assertEqual((status['backlog_episodes'], status['backlog_bytes']), (1, 100))
        self.assertIn('暂缓', status['error'])
        events = [json.loads(line)['event'] for line in (live.STATE/'log.jsonl').read_text().splitlines()]
        self.assertIn('incomplete_exit', events)
        self.assertNotIn('drained_exit', events)

    def test_bad_cat_hevc_retained_and_later_episodes_can_move(self):
        # The transfer checksum itself is correct in all three cases.
        for changes in (dict(corrupt=True), dict(video_frames=2), dict(offset=2)):
            with self.subTest(changes=changes), self.assertRaises(live.RemoteError):
                self.move(1, payload=cat_payload(**changes))
            self.peer.rpc.assert_not_called()
            self.assertFalse(list(self.batch.rglob('episode_*')))
            self.assertIn('1', self.client.status['video_verify_errors'])
            self.assertEqual(self.client.status['moved'], 0)
        self.move(2)
        self.assertIn('1', self.client.status['video_verify_errors'])
        self.move(1, payload=cat_payload())
        self.assertFalse(self.client.status['video_verify_errors'])
        self.assertEqual(self.client.status['moved'], 2)
        self.assertEqual(self.client.status['cat_hevc_verified'], 1)

    def test_compression_opt_out_still_requires_verification(self):
        self.client.o.compress_hevc = False
        with patch.object(live, 'VIDEO_PYTHON', self.batch/'no-python'), self.assertRaises(live.RemoteError):
            self.move(1, payload=cat_payload())
        self.peer.rpc.assert_not_called()
        self.assertEqual(self.client.status['moved'], 0)
        self.assertFalse(list(self.batch.rglob('episode_*')))

    def test_explicit_import_requires_closed_batch_and_is_idempotent(self):
        self.client.o.compress_hevc = False
        source, job = self.move(1)
        self.assertFalse(job.exists())
        with self.assertRaisesRegex(ValueError, 'current transfer'):
            packer.import_batch(self.batch, live.STATE)
        self.client.publish(force=True, state='stopped')
        copying = self.batch/'raw/episode_000002.hdf5.copying'
        copying.touch()
        with self.assertRaises(ValueError):
            packer.import_batch(self.batch, live.STATE)
        self.assertFalse(job.exists())
        copying.unlink()
        packer.import_batch(self.batch, live.STATE)
        packer.pack(job)
        packer.import_batch(self.batch, live.STATE)
        self.check_packed(source, job)
        self.assertEqual(self.convert.call_count, 1)

    def test_incomplete_build_and_encoder_failure_are_retryable(self):
        source, job = self.move(1, 'retained_issues')
        original = source.read_bytes()
        candidate = job.with_suffix('.building')
        candidate.write_bytes(b'unverified, left by a crash')

        def failed(_src, path, _digest):
            self.assertFalse(path.exists())
            path.write_bytes(b'incomplete')
            raise ValueError('decode failure')

        self.convert.side_effect = failed
        with self.assertRaisesRegex(ValueError, 'decode failure'):
            packer.pack(job)
        self.assertFalse(candidate.exists())
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(packer.read(self.sums)[packer.read(job)['file']], sha(original))
        self.convert.side_effect = self.encode
        packer.pack(job)
        self.check_packed(source, job)

    def test_archive_changed_during_encoding_refuses_publication(self):
        source, job = self.move(1)
        original = source.read_bytes()

        def changed(*args):
            result = self.encode(*args)
            rows = packer.read(self.batch / 'manifest.json')
            rows['episodes'][0]['status'] = 'pending'
            live.write_json(self.batch / 'manifest.json', rows)
            return result

        self.convert.side_effect = changed
        with self.assertRaisesRegex(ValueError, 'review'):
            packer.pack(job)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(packer.read(self.sums)[packer.read(job)['file']], sha(original))

    def test_source_or_index_corruption_rejected_before_conversion(self):
        first, job1 = self.move(1)
        second, job2 = self.move(2)
        with first.open('ab') as out:
            out.write(b'changed')
        sums = packer.read(self.sums)
        sums[packer.read(job2)['file']] = 'f' * 64
        live.write_json(self.sums, sums)
        for source, job in ((first, job1), (second, job2)):
            before = source.read_bytes()
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                packer.pack(job)
            self.assertEqual(source.read_bytes(), before)
            self.assertTrue(job.exists())
        self.convert.assert_not_called()

    def test_candidate_corruption_after_preparation_preserves_source(self):
        source, job = self.move(1)
        original = source.read_bytes()
        with patch.object(packer.os, 'link', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                packer.pack(job)
        candidate = job.with_suffix('.building')
        candidate.write_bytes(b'X' * candidate.stat().st_size)
        with self.assertRaisesRegex(ValueError, 'candidate'):
            packer.pack(job)
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(packer.read(self.sums)[packer.read(job)['file']], sha(original))
        self.assertEqual(self.convert.call_count, 1)

    def test_resume_between_rename_and_digest_publication(self):
        source, job = self.move(1)
        original = source.read_bytes()
        def interrupted(path, value):
            if path == self.sums:
                raise OSError('interrupted after rename')
            live.write_json(path, value)
        with patch.object(packer, 'write_json', side_effect=interrupted):
            with self.assertRaisesRegex(OSError, 'after rename'):
                packer.pack(job)
        self.assertEqual(job.with_suffix('.original').read_bytes(), original)
        self.assertNotEqual(source.read_bytes(), original)
        self.assertEqual(packer.read(self.sums)[packer.read(job)['file']], sha(original))
        packer.pack(job)
        self.check_packed(source, job)
        self.assertEqual(self.convert.call_count, 1)

    def test_resume_after_digest_before_done(self):
        source, job = self.move(1)
        replace = Path.replace
        def interrupted(path, target):
            if path == job:
                raise OSError('interrupted before done')
            return replace(path, target)
        with patch.object(Path, 'replace', interrupted):
            with self.assertRaisesRegex(OSError, 'before done'):
                packer.pack(job)
        self.assertEqual(packer.read(self.sums)[packer.read(job)['file']], packer.digest(source))
        packer.pack(job)
        self.check_packed(source, job)
        self.assertEqual(self.convert.call_count, 1)

    def test_concurrent_move_and_rollback_preserve_previous_video_digest(self):
        source, job = self.move(1)
        started, resume = Event(), Event()
        def paused(*args):
            started.set()
            self.assertTrue(resume.wait(5))
            return self.encode(*args)
        self.convert.side_effect = paused
        with ThreadPoolExecutor(max_workers=1) as worker:
            future = worker.submit(packer.pack, job)
            try:
                self.assertTrue(started.wait(5))
                second, _ = self.move(2)
            finally:
                resume.set()
            future.result(timeout=5)
        third, _ = self.move(3)
        with self.assertRaises(live.RemoteError):
            self.move(4, reply=live.RemoteError(dict(phase='precheck', error='changed')))
        self.check_packed(source, job)
        sums = packer.read(self.sums)
        self.assertEqual(len(sums), 6)
        for path in (source, second, third):
            self.assertEqual(sums[str(path.relative_to(self.batch))], packer.digest(path))
            self.assertEqual(sums[str(path.with_suffix('.quality.json').relative_to(self.batch))], sha(b'{}'))
        rows = packer.read(self.batch/'manifest.json')['episodes']
        self.assertEqual([r['id'] for r in rows], [1, 2, 3])


if __name__ == '__main__':
    unittest.main()
