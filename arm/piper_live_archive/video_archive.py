"""ARM verification and optional postprocessing of local copies, never Cat files.

A durable job names one immutable, already acknowledged archive member.
The original hard link survives until both file and checksum are durable.
"""
import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

from live_archive import FINAL, STATE, batch_lock, fsync_dir, lower_self, write_json

BATCH = re.compile(r'LubanCat_live_\d{8}_\d{6}')
MEMBER = re.compile(r'(raw|discarded)/episode_(\d+)\.hdf5')
SHA = re.compile(r'[0-9a-f]{64}')
SKIP_CODE = 'legacy_unchecked_discard'
RETRY_DELAYS = (5, 20)


def check(ok, message):
    if not ok:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_text())


def identity(p):
    s = p.lstat()
    check(stat.S_ISREG(s.st_mode), 'not a regular file: ' + str(p))
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        while block := stream.read(4 << 20):
            h.update(block)
    return h.hexdigest()


def paths(batch, row):
    match = MEMBER.fullmatch(row['file'])
    check(match and int(match[2]) == row['id'] and row['status'] in FINAL,
          'not a finalized episode')
    check((row['status'] == 'discarded') == (match[1] == 'discarded'), 'review folder mismatch')
    source = batch / row['file']
    folder = batch / '.hevc'
    check(BATCH.fullmatch(batch.name) and batch.resolve(strict=True) == batch.absolute()
          and source.resolve(strict=True) == source.absolute()
          and folder.resolve() == folder.absolute()
          and not batch.resolve().is_relative_to('/mnt/piper_cat'), 'unsafe archive path')
    suffix = '.recode' if row.get('allow_h264') is True else '.job'
    return source, folder / (source.stem + suffix)


def enqueue(batch, entry, source_sha, *, allow_h264=False):
    source, job = paths(batch, dict(entry, allow_h264=allow_h264))
    check(SHA.fullmatch(source_sha), 'invalid archive checksum')
    before = identity(source)
    row = dict(id=entry['id'], file=entry['file'], status=entry['status'],
               frames=entry['frames'], original_sha256=source_sha, allow_h264=allow_h264)
    with batch_lock(batch):
        job.parent.mkdir(mode=0o700, exist_ok=True)
        skipped = job.with_suffix('.skipped')
        if os.path.lexists(skipped):
            identity(skipped)
            receipt = read(skipped)
            check(receipt.get('skip_code') == SKIP_CODE and row['status'] == 'discarded'
                  and not allow_h264 and all(receipt.get(k) == v for k, v in row.items())
                  and reviewed(batch, row, skipping=True)[row['file']] == source_sha
                  and receipt.get('source_bytes') == before[2]
                  and digest(source) == source_sha and identity(source) == before, 'stale skip receipt')
            return
        if any(job.with_suffix(s).exists() for s in ('.job', '.recode', '.done')):
            return
        write_json(job, row)
        fsync_dir(job.parent)
        fsync_dir(batch)


def reviewed(batch, job, *, skipping=False):
    rows = read(batch / 'manifest.json')['episodes']
    row, = (r for r in rows if r['id'] == job['id'])
    check(all(row[k] == job[k] for k in ('file', 'status', 'frames')),
          'archive review or frame count changed')
    if skipping:
        quality = row.get('quality', {})
        check('quality_checked' not in quality and quality.get('operator_discarded', True) is True
              and not quality.get('fatal_error') and not quality.get('recording_aborted'),
              'inconsistent legacy discard review')
    return read(batch / 'SHA256.json')


def import_batch(batch, state=STATE, *, allow_h264=False):
    """Explicit opt-in for an existing, closed live archive."""
    import h5py
    from video_episode import FORMAT

    status = state / 'status.json'
    if status.exists():
        active = read(status)
        check(active.get('state') == 'stopped' or active.get('dest') != str(batch),
              'cannot import the current transfer directory')
    doc = read(batch / 'manifest.json')
    check(doc.get('live_archive') and not list(batch.rglob('*.copying')), 'batch is not closed')
    sums = read(batch / 'SHA256.json')
    # A snapshot is written before a remote delete. A snapshot alone does
    # not establish that the copy is the final, acknowledged archive.
    receipts = set()
    with (state / 'log.jsonl').open() as log:
        for line in log:
            if not line.endswith('\n'):
                continue
            event = json.loads(line)
            if (event.get('dest') == str(batch) and event.get('event') == 'moved'
                    and not event.get('cat_hevc')):
                receipts.update((event['id'], event['status'], name) for name in event['files'])
    for row in doc['episodes']:
        if (row['status'] in FINAL and MEMBER.fullmatch(row['file'])
                and (row['id'], row['status'], row['file']) in receipts):
            previous = batch / '.h264' / (Path(row['file']).stem + '.done')
            if (batch / '.hevc' / previous.name).exists():
                continue
            if previous.exists():
                if not allow_h264:
                    continue
                old = read(previous)
                check(old['sha256'] == sums[row['file']], 'H.264 source checksum mismatch')
            if previous.exists() == allow_h264:
                # Older move receipts did not include a codec. Never queue an
                # already encoded HEVC episode, even without a packer receipt.
                source, _ = paths(batch, row)
                with h5py.File(source, 'r') as f:
                    if f.attrs.get('archive_format') == FORMAT:
                        continue
                enqueue(batch, row, sums[row['file']], allow_h264=allow_h264)


def pack(job):
    import h5py
    from video_episode import convert, unchecked_discard
    row = read(job)
    batch = job.parent.parent
    source, expected = paths(batch, row)
    check(job == expected and not job.is_symlink(), 'job path mismatch')
    original = row['original_sha256']
    candidate = job.with_suffix('.building')
    backup = job.with_suffix('.original')
    with batch_lock(batch):
        before = identity(source)
        stored = reviewed(batch, row)[row['file']]
        check(not os.path.lexists(job.with_suffix('.skipped')), 'conflicting skip receipt')
    if 'sha256' not in row:
        check(not backup.exists() and stored == original and digest(source) == original,
              'source SHA-256 mismatch')
        with h5py.File(source, 'r') as f:
            status = f.attrs['review_status']
            if status == 'accepted' and f.attrs.get('retained_with_issues'):
                status = 'retained_issues'
            check(f.attrs['episode_id'] == row['id'] and status == row['status']
                  and len(f['action']) == row['frames'], 'HDF5 does not match manifest')
            skip = job.suffix == '.job' and status == 'discarded' and unchecked_discard(f)
        if skip:
            # Retire the job, never the recording. A crash before the rename
            # leaves a .job that must pass the same checks on the next run.
            with batch_lock(batch):
                check(identity(source) == before and not job.is_symlink() and read(job) == row
                      and reviewed(batch, row, skipping=True)[row['file']] == original,
                      'concurrent change during discard check')
                check(not any(os.path.lexists(job.with_suffix(s)) for s in
                              ('.original', '.building', '.recode', '.done', '.skipped')),
                      'conflicting archive recovery files')
                receipt = dict(row, skip_code=SKIP_CODE, source_bytes=before[2], skipped_at=time.time(),
                               skip_reason='旧版手动作废录像缺少质检完成标记，已保留原件并跳过压缩')
                write_json(job, receipt)
                job.replace(job.with_suffix('.skipped'))
                fsync_dir(job.parent)
            return receipt
        # Only this job owns this unpublished candidate. A crash may have
        # left it partially written; never reuse it without verification.
        if candidate.exists():
            identity(candidate)
            candidate.unlink()
        try:
            opts = {'allow_h264': True} if row.get('allow_h264') is True else {}
            result = convert(source, candidate, original, **opts)
            size = identity(candidate)[2]
            check(0 < size < before[2], 'no space saving; keeping source')
        except Exception:
            if not backup.exists() and source.exists():
                candidate.unlink(missing_ok=True)
            raise
        row.update(sha256=digest(candidate), original_bytes=before[2], bytes=size,
                   video=result, crf=21)
        os.chmod(candidate, stat.S_IMODE(source.stat().st_mode))
        write_json(job, row)
        fsync_dir(job.parent)

    # A durable prepared job is also the redo record after an interruption.
    final = row['sha256']
    check(SHA.fullmatch(final) and final != original, 'bad prepared checksum')
    actual = digest(source)
    if actual == original:
        check(stored == original and identity(candidate)[2] == row['bytes']
              and digest(candidate) == final, 'candidate or checksum changed')
    else:
        check(actual == final and stored in (original, final), 'unexpected archive version')
    if backup.exists():
        identity(backup)
        check(digest(backup) == original, 'recovery copy mismatch')
    with batch_lock(batch):
        sums = reviewed(batch, row)
        check(sums[row['file']] == stored and identity(source) == before, 'concurrent change')
        if actual == original:
            if not backup.exists():
                os.link(source, backup)
                fsync_dir(job.parent)
            check(os.path.samefile(source, backup), 'recovery link mismatch')
            candidate.replace(source)
        # If interrupted here the old file is still reachable as .original.
        fsync_dir(source.parent)
        check(digest(source) == final, 'post-rename SHA-256 mismatch')
        sums[row['file']] = final
        write_json(batch / 'SHA256.json', sums)
        fsync_dir(batch)
        check(read(batch / 'SHA256.json')[row['file']] == final, 'checksum publication failed')
        backup.unlink(missing_ok=True)
        job.replace(job.with_suffix('.done'))
        fsync_dir(job.parent)
    return row


def parent_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--root', type=Path)
    mode.add_argument('--verify-cat', nargs=4, metavar=('PATH', 'ID', 'FRAMES', 'STATUS'),
                      help='read-only verification before Cat deletion')
    parser.add_argument('--abort-report', action='store_true',
                        help='the transfer includes the original Cat abort report')
    parser.add_argument('--state-dir', default=STATE, type=Path)
    parser.add_argument('--parent-pid', type=int)
    parser.add_argument('--enqueue', type=Path, action='append', default=[],
                        help='explicitly include an existing, closed batch')
    parser.add_argument('--allow-h264', action='store_true',
                        help='process only the previously packed H.264 in the specified batches (lossy)')
    parser.add_argument('--jobs', type=int, choices=range(1, 9), default=1)
    args = parser.parse_args()
    if args.allow_h264 and not args.enqueue:
        parser.error('--allow-h264 requires an explicit --enqueue batch')
    lower_self()
    cpus = sorted(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else []
    if len(cpus) >= 8 and not args.allow_h264:
        os.sched_setaffinity(0, cpus[-min(12, len(cpus) // 2):])
    if args.verify_cat:
        from video_episode import AbortedRecording, verify_cat
        path, episode_id, frames, status = args.verify_cat
        source = Path(path).resolve(strict=True)
        check(not source.is_relative_to('/mnt/piper_cat'), 'local archive required')
        report = None
        if args.abort_report:
            report = source.parent.parent / 'raw' / f'episode_{int(episode_id):06d}.aborted.status.json'
            check(report.resolve(strict=True) == report and report.is_file(), 'unsafe Cat abort report')
        try:
            result = verify_cat(source, int(episode_id), int(frames), status, abort_report=report)
        except AbortedRecording:
            print('cat_aborted')
            return 0
        print('cat_hevc' if result else 'legacy')
        return 0
    state = args.state_dir
    state.mkdir(parents=True, exist_ok=True)
    root = args.root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    check(not root.is_relative_to('/mnt/piper_cat'), 'local archive required')
    from video_episode import TemporaryEncoderError
    stats = dict(pid=os.getpid(), codec='hevc', crf=21, done=0, failed=0, skipped=0,
                 saved_bytes=0, error=None, current=[], queued=0)
    failed = set()
    retries = {}

    # An explicit H.264 migration never consumes live JPEG jobs. A normal
    # collector restart cannot opt old recordings into a second lossy pass.
    queue = 'hevc-recode' if args.allow_h264 else 'hevc'

    def publish(**extra):
        stats.update(updated=time.time(), retrying=len(retries), **extra)
        write_json(state / (queue + '-status.json'), stats)

    # A second collector can start while the previous worker drains. Only
    # one worker per archive root may consume jobs, even after a restart.
    lock = root / ('.' + queue + '-worker')
    lock.mkdir(mode=0o700, exist_ok=True)
    for batch in args.enqueue:
        check(batch.resolve().parent == root, 'batch outside configured archive')
        import_batch(batch.resolve(), state, allow_h264=args.allow_h264)
    with batch_lock(lock), ThreadPoolExecutor(max_workers=args.jobs) as pool:
        while True:
            alive = parent_alive(args.parent_pid)
            if args.allow_h264:
                pending = (j for batch in args.enqueue for j in batch.resolve().glob('.hevc/*.recode'))
            else:
                pending = root.glob('LubanCat_live_*/.hevc/*.job')
            now = time.monotonic()
            pending = set(pending) - failed
            retries = {j: retry for j, retry in retries.items() if j in pending}
            jobs = sorted(j for j in pending if j not in retries or now >= retries[j][1])
            if not jobs:
                publish(current=[], queued=len(retries))
                if not alive and not retries:
                    break
                time.sleep(2)
                continue
            running = {pool.submit(pack, j): j for j in jobs}
            while running:
                publish(current=[j.stem for f, j in running.items() if f.running()],
                        queued=len(running))
                done, _ = wait(running, timeout=5, return_when=FIRST_COMPLETED)
                for future in done:
                    job = running.pop(future)
                    attempt, _ = retries.pop(job, (0, 0))
                    try:
                        row = future.result()
                        if row.get('skip_code') == SKIP_CODE and 'sha256' not in row:
                            stats['skipped'] += 1
                            print('skipped', job.parent.parent.name, job.stem, row['skip_reason'], flush=True)
                            continue
                        stats['done'] += 1
                        stats['saved_bytes'] += row['original_bytes'] - row['bytes']
                        print('verified', job.stem, row['original_bytes'], row['bytes'], flush=True)
                    except Exception as exc:
                        if isinstance(exc, TemporaryEncoderError) and attempt < len(RETRY_DELAYS):
                            delay = RETRY_DELAYS[attempt]
                            retries[job] = (attempt + 1, time.monotonic() + delay)
                            print('retry', job.stem, 'in', delay, 's:', exc, file=sys.stderr, flush=True)
                            continue
                        failed.add(job)
                        stats['failed'] += 1
                        stats['error'] = f'{job.stem}: {type(exc).__name__}: {exc}'
                        print('preserved', stats['error'], file=sys.stderr, flush=True)
    return int(bool(failed))


if __name__ == '__main__':
    sys.exit(main())
