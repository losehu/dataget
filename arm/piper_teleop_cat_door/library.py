"""Exclusive dataset catalog. Writes run serially on the app's storage worker."""
from contextlib import contextmanager
import datetime
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import time

import h5py
from storage import MOUNT, require_nvidia_path
from transport_profiles import current_profile


NAME = re.compile(r'episode_(\d+)(?:\.(pending|aborted|partial))?\.hdf5')
RETAINED = ('accepted', 'retained_issues')
MANIFEST_CHUNK = 32 * 1024
MANIFEST_BYTES_PER_SECOND = {'ethernet': 12_000_000, 'usb_rndis': 12_000_000, 'wifi': 3_000_000}
REVIEW_OPEN_DELAYS = (.1, .2, .4, .8, 1.)
SHORT_EOF = re.compile(r'truncated file:\s*eof\s*=\s*(\d+),[^)]*?stored_eof\s*=\s*(\d+)')


def _stamp(path):
    try:
        s = path.stat()
    except FileNotFoundError:
        return None
    # SFTP timestamps can have one-second precision. Don't use SSHFS inode
    # numbers as persistent identities: they can change on cache eviction.
    return (s.st_dev, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _write_payload(temp, path, payload):
    rate = None
    if (len(payload) > MANIFEST_CHUNK and path.name == 'manifest.json'
            and path.absolute().is_relative_to(MOUNT)):
        rate = MANIFEST_BYTES_PER_SECOND.get(current_profile())
    if not rate:
        temp.write(payload)
        temp.flush()
        return
    # The SSHFS mount shares the control link. Space writes from the end of
    # each flush so a blocked write never builds up a catch-up burst.
    view = memoryview(payload)
    for start in range(0, len(view), MANIFEST_CHUNK):
        if start:
            time.sleep(MANIFEST_CHUNK / rate)
        temp.write(view[start:start + MANIFEST_CHUNK])
        temp.flush()


def _write(path, payload, check=None):
    # Dot-prefixed so an in-progress sidecar never enters an archive snapshot.
    temp = tempfile.NamedTemporaryFile(dir=path.parent, prefix='.catalog-', delete=False)
    tmp = Path(temp.name)
    try:
        with temp:
            _write_payload(temp, path, payload)
            os.fsync(temp.fileno())
        if check:
            check()
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _encode(value):
    return (json.dumps(value, ensure_ascii=False, separators=(',', ':')) + '\n').encode()


def _read_journal(path, snapshot):
    """Replay the previous append-only collector without regressing a newer snapshot."""
    rows = {}
    next_id = 1
    with path.open('rb') as source:
        for line in source:
            if not line.endswith(b'\n'):  # uncommitted tail of a torn append
                break
            if not line.strip():
                continue
            record = json.loads(line)
            if '_next_id' in record:
                next_id = max(next_id, int(record['_next_id']))
            else:
                rows[record['id']] = record
    next_id = max(next_id, max(rows, default=0) + 1)
    # A legacy log contains the whole index. Only permit forward transitions
    # from an unfinished snapshot for the very same recording.
    for old in snapshot['episodes']:
        new = rows.get(old['id'])
        if old == new:
            continue
        if (not new or old['status'] not in ('writing', 'pending')
                or old.get('created') != new.get('created')
                or (old['status'] == 'pending' and new['status'] == 'writing')):
            raise RuntimeError('两份采集索引存在冲突，已停止写入，请核对第 %d 条' % old['id'])
    if next_id < snapshot['next_id']:
        raise RuntimeError('追加索引落后于完整索引，禁止覆盖')
    return dict(snapshot, next_id=next_id, episodes=list(rows.values()))


def _review_quality(attrs, reported):
    """Combine Cat's saved measurements and the ARM-side report, even on retry."""
    saved = json.loads(attrs.get('quality_json', '{}'))
    if not isinstance(saved, dict):
        raise ValueError('HDF5 质检结果异常，已保留原文件')
    quality = {**saved, **reported}
    for field in ('issues', 'warnings'):
        if field == 'issues' or field in quality:
            items = saved.get(field, []) + reported.get(field, [])
            quality[field] = list(dict.fromkeys(items))
    if saved.get('fatal_error') and not reported.get('fatal_error'):
        quality['fatal_error'] = saved['fatal_error']
    if saved.get('quality_only'):
        quality['quality_only'] = True
    if (not attrs.get('quality_checked', True) or saved.get('quality_checked', True) is not True
            or reported.get('quality_checked', True) is not True):
        quality['quality_checked'] = False
    # Each report's total already includes that report's ARM counter.
    counts = [(q.get('dropped_control_samples', 0), q.get('arm_dropped_control_samples', 0))
              for q in (saved, reported)]
    arm = max(value for _, value in counts)
    if arm or any(total for total, _ in counts):
        quality['arm_dropped_control_samples'] = arm
        quality['dropped_control_samples'] = arm + max(0, *(total - value for total, value in counts))
    if not quality['issues'] and (quality.get('dropped_control_samples') or quality.get('fatal_error')
                                  or quality.get('quality_only') or not quality.get('quality_checked', True)):
        quality['issues'].append('质检未通过，禁止训练导出')
    return quality


class Library:
    def __init__(self, root):
        require_nvidia_path(root)
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = (self.root / '.collector.lock').open('a')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise RuntimeError('此数据目录已有采集窗口打开，请使用原窗口。')
        self._inventory_lock = threading.Lock()
        self._inventory_generation = 0
        self._inventory_stop = threading.Event()
        try:
            self._open()
        except BaseException:
            self.lock.close()
            raise
        threading.Thread(target=self._refresh_inventory, name='recording-file-inventory',
                         daemon=True).start()

    def _open(self):
        self.path = self.root / 'manifest.json'
        self.log_path = self.root / 'manifest.jsonl'
        self._version = _stamp(self.path)
        self._journal_version = _stamp(self.log_path)
        self.data = (json.loads(self.path.read_bytes()) if self._version else
                     {'next_id': 1, 'episodes': []})
        if self._journal_version:
            self.data = _read_journal(self.log_path, self.data)
        self._recording_files = self._scan_recordings()
        changed = self._reconcile()
        self._encoded = {e['id']: _encode(e).rstrip(b'\n') for e in self.data['episodes']}
        if not self._version or self._journal_version or changed:
            self.save()
        else:
            self._publish(self._recording_files)
        if self._journal_version:
            # The snapshot now contains the complete log. Never leave a stale
            # authoritative journal next to a snapshot-only writer.
            self._check_version()
            backup = self.log_path.with_name('manifest.jsonl.migrated-' +
                                             datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f'))
            self.log_path.rename(backup)
            self._journal_version = None

    def _reconcile(self):
        by_id = {}
        for p in self._recording_files:
            match = NAME.fullmatch(p.name)
            if match:
                by_id.setdefault(int(match[1]), []).append(p)
        ids = set()
        changed = False
        for e in self.data['episodes']:
            idx = e['id']
            if type(idx) is not int or idx <= 0 or idx in ids:
                raise RuntimeError('采集索引存在无效或重复编号，请先核对')
            ids.add(idx)
            if e['status'] not in ('writing', 'pending', 'quarantined', 'missing'):
                continue  # absence of an archived HDF5 is normal
            files = by_id.get(idx, [])
            if e['status'] == 'pending' and len(files) == 1 and e.get('file') == str(
                    files[0].relative_to(self.root)) and '.partial.' not in files[0].name:
                continue
            if e['status'] in ('pending', 'missing') and not files:
                continue
            if len(files) == 1 and '.partial.' not in files[0].name:
                e.update(file=str(files[0].relative_to(self.root)), status='pending')
                quality = e.setdefault('quality', {})
                msg = '上次保存中断，请核对文件后审查'
                if msg not in quality.setdefault('issues', []):
                    quality['issues'].append(msg)
            elif e['status'] == 'quarantined':
                continue
            else:
                e['status'] = 'quarantined'
            changed = True
        # Unknown files are left intact. A stray test file with a large ID
        # must neither consume the next ID nor cause a huge numbering jump.
        self._occupied = set(by_id) - ids
        if self._occupied:
            print('发现未登记的录制文件，保留原文件等待核对，编号', sorted(self._occupied), flush=True)
        floor = max(ids, default=0) + 1
        if self.data['next_id'] < floor:
            self.data['next_id'] = floor
            changed = True
        return changed

    def _scan_recordings(self):
        require_nvidia_path(self.root)
        files = set()
        for folder in (self.root / 'raw', self.root / 'discarded'):
            try:
                with os.scandir(folder) as entries:
                    files.update(folder / e.name for e in entries
                                 if e.name.endswith('.hdf5') and e.is_file(follow_symlinks=False))
            except FileNotFoundError:
                continue
        return files

    def _publish(self, files, generation=None):
        # Build outside the lock. Tk only copies a small, immutable summary.
        counts = dict.fromkeys(('accepted', 'retained_issues', 'pending', 'discarded'), 0)
        pending, collected = [], 0
        for entry in self.data['episodes']:
            status, filename = entry['status'], entry.get('file')
            if status in RETAINED:
                collected += 1
            if status not in counts or not filename:
                continue
            path = self.root / filename
            if path not in files:
                continue
            if status == 'pending':
                name = NAME.fullmatch(path.name)
                if not name or name[2] == 'partial' or int(name[1]) != entry['id']:
                    continue
                pending.append(entry)
            counts[status] += 1
        counts['collected'] = collected
        with self._inventory_lock:
            if generation is not None and generation != self._inventory_generation:
                return
            self._inventory_generation += 1
            self._recording_files = files
            self._counts = counts
            self._pending = pending

    def _refresh_inventory(self):
        while not self._inventory_stop.wait(2):
            with self._inventory_lock:
                generation = self._inventory_generation
            try:
                files = self._scan_recordings()
            except (OSError, RuntimeError):
                continue
            if files != self._recording_files:
                self._publish(files, generation)

    def _check_version(self):
        require_nvidia_path(self.root)
        if (_stamp(self.path) != self._version or
                _stamp(self.log_path) != self._journal_version):
            raise RuntimeError('采集索引已被外部修改，已拒绝覆盖，请停止采集后核对并重新打开')

    def _persist(self, data, changed):
        # Keep the public JSON snapshot immediately readable without holding
        # the GIL for a multi-megabyte json.dumps on every control transition.
        encoded = self._encoded.copy()
        for entry in changed:
            encoded[entry['id']] = _encode(entry).rstrip(b'\n')
        header = {key: value for key, value in data.items() if key != 'episodes'}
        rows = b','.join(encoded[e['id']] for e in data['episodes'])
        payload = _encode(header)[:-2] + b',"episodes":[' + rows + b']}\n'
        _write(self.path, payload, self._check_version)
        self._version = _stamp(self.path)
        self._encoded = encoded

    def save(self, *entries):
        self._persist(self.data, entries or self.data['episodes'])
        self._publish(self._recording_files)

    def _commit(self, entry, previous=None, present=False):
        # Only publish committed rows. A failed fsync leaves a retryable
        # reservation/review instead of a false success on screen.
        rows = self.data['episodes'].copy()
        if previous is None:
            rows.append(entry)
        else:
            rows[rows.index(previous)] = entry
        data = dict(self.data, episodes=rows, next_id=max(self.data['next_id'], entry['id'] + 1))
        self._persist(data, [entry])
        self.data = data
        files = self._recording_files.copy()
        if previous and previous.get('file'):
            files.discard(self.root / previous['file'])
        if present:
            files.add(self.root / entry['file'])
        self._publish(files)
        return entry

    def reserve(self):
        idx = self.data['next_id']
        while idx in self._occupied:
            idx += 1
        self._commit({'id': idx, 'file': '', 'status': 'writing', 'frames': 0,
                      'created': datetime.datetime.now().astimezone().isoformat()})
        return idx

    def _entry(self, idx):
        return next(e for e in self.data['episodes'] if e['id'] == idx)

    def cancel(self, idx, reason):
        old = self._entry(idx)
        if old['status'] != 'writing':
            raise RuntimeError('只能取消尚未保存的录制')
        return self._commit(dict(old, status='cancelled', error=str(reason)), old)

    def pending(self, episode):
        old = self._entry(episode.episode_id)
        if old['status'] not in ('writing', 'pending'):
            raise RuntimeError('不能将已审查条目改回待审')
        require_nvidia_path(self.root)
        saved = str(Path(episode.path).relative_to(self.root)) if episode.path else ''
        path = self.root / saved if saved else None
        # Report delivery can race with the writer's final rename. Only
        # recover a unique closed candidate for this known reservation.
        if (not path or '.partial.' in path.name) and (not path or not path.exists()):
            stem = 'episode_%06d' % old['id']
            raw = self.root / 'raw'
            closed = [raw / (stem + kind) for kind in ('.aborted.hdf5', '.pending.hdf5')]
            candidates = [p for p in closed if p.is_file()]
            if len(candidates) == 1 and not (raw / (stem + '.partial.hdf5')).exists():
                path = candidates[0]
                saved = str(path.relative_to(self.root))
        status = 'pending'
        if not path or not path.is_file():
            status = 'missing'
        elif not self._reviewable(path, old['id']):
            status = 'quarantined'
        entry = dict(old, file=saved, status=status, frames=episode.frames, quality=episode.quality)
        return self._commit(entry, old, present=(status == 'pending'))

    def _reviewable(self, path, idx):
        match = NAME.fullmatch(path.name)
        return (match and match[2] != 'partial' and int(match[1]) == idx
                and path.parent in (self.root / 'raw', self.root / 'discarded')
                and not path.is_symlink())

    @contextmanager
    def _review_file(self, entry, source, target):
        """Retry only a short HDF5 open, never a write, close or review commit."""
        # Pin this directory entry for the duration of the retry. Cached lengths
        # may grow, and SSHFS inode numbers are not stable across separate opens.
        fd = os.open(source, getattr(os, 'O_PATH', os.O_RDONLY) | os.O_NOFOLLOW)
        try:
            original = os.fstat(fd)
            if not stat.S_ISREG(original.st_mode):
                raise RuntimeError('录制文件类型异常，已停止审查')
            for attempt in range(len(REVIEW_OPEN_DELAYS) + 1):
                if attempt:
                    time.sleep(REVIEW_OPEN_DELAYS[attempt - 1])
                    self._check_version()
                    if (self._entry(entry['id']) is not entry or entry['status'] != 'pending'
                            or source != self.root / entry['file']
                            or not os.path.samestat(original, source.lstat())):
                        raise RuntimeError('重试时待审记录已变更，未提交')
                if source != target and os.path.lexists(target):
                    raise FileExistsError('禁止覆盖已有数据: ' + str(target))
                try:
                    handle = h5py.File(source, 'r+')
                    break
                except OSError as error:
                    match = SHORT_EOF.search(str(error))
                    if not match or int(match[1]) >= int(match[2]):
                        raise
                    if attempt == len(REVIEW_OPEN_DELAYS):
                        raise OSError('第 %06d 条文件长度仍不足，已保留待审：%s' %
                                      (entry['id'], error)) from error
                    if not attempt:
                        print('第 %06d 条读取长度不足，后台重试：%s' % (entry['id'], error), flush=True)
            with handle as f:
                if not os.path.samestat(original, os.fstat(f.id.get_vfd_handle())):
                    raise RuntimeError('打开的录制文件已替换，未提交')
                yield f
        finally:
            os.close(fd)

    def decide(self, entry, keep):
        self._check_version()
        if self._entry(entry['id']) is not entry or entry['status'] != 'pending':
            raise RuntimeError('审查状态已变化，请重新载入待审列表')
        source = self.root / entry['file']
        if not self._reviewable(source, entry['id']):
            raise RuntimeError('录制文件未封口或编号冲突，禁止移动')
        folder = 'raw' if keep else 'discarded'
        target = self.root / folder / ('episode_%06d.hdf5' % entry['id'])
        target.parent.mkdir(exist_ok=True)
        with self._review_file(entry, source, target) as f:
            if int(f.attrs.get('episode_id', entry['id'])) != entry['id']:
                raise RuntimeError('HDF5 内部编号冲突，已保留原文件')
            quality = _review_quality(f.attrs, entry.get('quality', {}))
            issues = quality['issues']
            if '.aborted.' in source.name or not f.attrs.get('complete', False):
                if not issues:
                    issues.append('录制未正常完成，禁止训练')
            f.attrs['quality_json'] = json.dumps(quality, ensure_ascii=False, allow_nan=False)
            if 'quality_checked' in quality:
                f.attrs['quality_checked'] = quality['quality_checked']
            f.attrs['retained_with_issues'] = bool(issues and keep)
            f.attrs['review_status'] = 'accepted' if keep else 'discarded'
            f.attrs['episode_id'] = entry['id']
            frames = len(f.get('action', []))
        _write(target.with_suffix('.quality.json'), _encode(quality))
        if source != target:
            source.rename(target)
        status = ('retained_issues' if issues else 'accepted') if keep else 'discarded'
        result = dict(entry, file=str(target.relative_to(self.root)), status=status,
                      quality=quality, frames=frames)
        try:
            self._commit(result, entry, present=True)
        except Exception:
            # Keep the pending entry reachable under its new name on retry.
            entry['file'] = result['file']
            self._publish((self._recording_files - {source}) | {target})
            raise
        entry.update(result)
        return result

    def counts(self):
        with self._inventory_lock:
            return self._counts.copy()

    def pending_entries(self):
        with self._inventory_lock:
            return self._pending.copy()

    def close(self):
        self._inventory_stop.set()
        try:
            self.lock.close()
        except OSError as error:
            if error.errno not in (errno.ENOTCONN, errno.ESTALE, errno.EIO):
                raise
