"""Archive transactions with a synthetic Cat and a stub encoder. No SSH or CAN."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
from pathlib import Path
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import h5py

import video_archive as packer
import video_episode as codec
import live_archive as live


def sha(data):
    return hashlib.sha256(data).hexdigest()


class ArchivePackingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        state = patch.object(live, 'STATE', root / 'state')
        state.start()
        self.addCleanup(state.stop)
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

    def move(self, i, status='accepted', reply=None):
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
        data = buf.getvalue()
        payloads = {rel: data, folder + '/' + stem + '.quality.json': b'{}'}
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
        peer.rpc.side_effect = acknowledge
        ordered = [payloads[k] for k in sorted(files)]
        peer.read_exact.side_effect = ordered
        peer.read.side_effect = [head for block in ordered for head in (
            dict(t='d', n=len(block)), dict(t='end', sha=sha(block), size=len(block)))]
        snap = dict(groups={str(i): files}, entries={str(i): entry})
        work, _ = self.client.eligible(snap)
        self.assertEqual(len(work), 1)
        self.client.move_episode(peer, *work[0])
        self.assertEqual(peer.rpc.call_count, int(status != 'pending'))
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
