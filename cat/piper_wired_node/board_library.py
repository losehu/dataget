"""Exclusive catalog. The single writer delegates HDF5 calls to a fresh process."""
import contextlib
import datetime
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import sys
import tempfile
import threading
import time

from storage import MOUNT, require_nvidia_path
from transport_profiles import current_profile


NAME = re.compile(r'episode_(\d+)(?:\.(pending|aborted|partial))?\.hdf5')
RETAINED = ('accepted', 'retained_issues')
# Rows whose review is over. Their full quality report stays in the HDF5
# attrs and the .quality.json sidecar. The index keeps only what the UI,
# counts and archive tools read (the full index was 2.7 MB at 880 rows).
FINAL = ('accepted', 'retained_issues', 'discarded', 'cancelled')
SLIM_TRUTHY = ('warnings', 'fatal_error', 'recording_aborted', 'quality_only',
               'dropped_control_samples')
SLIM_PRESENT = ('quality_checked', 'operator_discarded', 'bag_sway', 'bag_sway_alert')
WRITER_RETRY = (.5, 1, 2, 5)
INVENTORY_TIMEOUT = 60.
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
    if (len(payload) > MANIFEST_CHUNK and path.name.startswith('manifest.json')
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


def sync_dir(folder):
    fd = os.open(folder,os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, payload, check=None, lock=None, after=None):
    # Dot-prefixed so an in-progress sidecar never enters an archive snapshot.
    temp = tempfile.NamedTemporaryFile(dir=path.parent, prefix='.catalog-', delete=False)
    tmp = Path(temp.name)
    try:
        with temp:
            _write_payload(temp, path, payload)
            os.fsync(temp.fileno())
        # Check, replace and record the new version as one step relative to
        # every other version check (the background catalog writer).
        with lock or contextlib.nullcontext():
            if check:
                check()
            tmp.replace(path)
            sync_dir(path.parent)
            if after:
                after()
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _encode(value):
    return (json.dumps(value, ensure_ascii=False, separators=(',', ':')) + '\n').encode()


def _index_row(entry):
    """Catalog form of a row. Unfinished rows keep the full report for review."""
    quality = entry.get('quality')
    if entry.get('status') not in FINAL or not isinstance(quality, dict):
        return entry
    slim = {'issues': list(quality.get('issues', []))}
    for key in SLIM_TRUTHY:
        if quality.get(key):
            slim[key] = quality[key]
    for key in SLIM_PRESENT:
        if key in quality:
            slim[key] = quality[key]
    return dict(entry, quality=slim)


def _local_day(created):
    """Local calendar date ('YYYY-MM-DD') of a row's reservation time."""
    try:
        return datetime.datetime.fromisoformat(created).astimezone().date().isoformat()
    except (TypeError, ValueError):
        return None


def collected_today(counts, today=None):
    """Retained recordings reserved today (local time); resets at midnight."""
    day = (today or datetime.date.today()).isoformat()
    return counts.get('collected_by_day', {}).get(day, 0)


def _swing(entry):
    """Largest swing of a retained recording in degrees, None when it was not measured."""
    quality = entry.get('quality')
    report = quality.get('bag_sway') if isinstance(quality, dict) else None
    if not isinstance(report, dict) or type(report.get('max_deg')) not in (int, float):
        return None
    # Version 1 also measured an empty gripper, so its angles would spoil an average.
    return report['max_deg'] if (report.get('version') or 0) >= 2 else None


def _encode_row(entry):
    return _encode(_index_row(entry)).rstrip(b'\n')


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


def _review_hdf5(job):
    """One attempt. Only an open that failed before returning a handle can retry."""
    try:
        import h5py
    except ImportError:
        import native_hdf5 as h5py

    source = Path(job['source'])
    idx, keep = job['id'], job['keep']
    original = os.fstat(job['source_fd'])
    if not stat.S_ISREG(original.st_mode) or not os.path.samestat(original, source.lstat()):
        raise RuntimeError('待审录制文件已替换，未提交')
    started = time.monotonic()
    try:
        handle = h5py.File(source, 'r+')
    except OSError as error:
        match = SHORT_EOF.search(str(error))
        if match and int(match[1]) < int(match[2]):
            return {'short_open': str(error)}
        raise
    opened = time.monotonic()
    with handle as f:
        if not os.path.samestat(original, os.fstat(f.id.get_vfd_handle())):
            raise RuntimeError('打开的录制文件已替换，未提交')
        if int(f.attrs.get('episode_id', idx)) != idx:
            raise RuntimeError('HDF5 内部编号冲突，已保留原文件')
        quality = _review_quality(f.attrs, job['quality'])
        issues = quality['issues']
        if '.aborted.' in source.name or not f.attrs.get('complete', False):
            if not issues:
                issues.append('录制未正常完成，禁止训练')
        f.attrs['quality_json'] = json.dumps(quality, ensure_ascii=False, allow_nan=False)
        if 'quality_checked' in quality:
            f.attrs['quality_checked'] = quality['quality_checked']
        f.attrs['retained_with_issues'] = bool(issues and keep)
        f.attrs['review_status'] = 'accepted' if keep else 'discarded'
        f.attrs['episode_id'] = idx
        frames = len(f.get('action', []))
        f.flush()
        updated = time.monotonic()
    os.fsync(job["source_fd"])
    closed = time.monotonic()
    if closed - started >= .2:
        print('第 %06d 条审查进程 %d，打开 %.0f ms，读写 %.0f ms，关闭 %.0f ms' %
              (idx, os.getpid(), (opened-started)*1000, (updated-opened)*1000,
               (closed-updated)*1000), file=sys.stderr, flush=True)
    return dict(quality=quality, frames=frames)


def _run_review(job, lock_fd):
    # Exec a clean interpreter. A blocking HDF5 call can hold Python's GIL for
    # seconds on SSHFS. Inherit the catalog lock and source pin only, never CAN
    # or video handles. Even if the UI dies, keep the lock until HDF5 closes.
    # Don't kill the writer on a timeout or automatically repeat a lost reply.
    process = subprocess.run(
        [sys.executable, '-B', __file__, '--review-hdf5'],
        input=_encode(job), stdout=subprocess.PIPE, pass_fds=(lock_fd, job['source_fd']))
    if process.returncode:
        raise RuntimeError('审查进程异常退出（%d），请核对待审文件' % process.returncode)
    try:
        result = json.loads(process.stdout)
    except ValueError as error:
        raise RuntimeError('审查进程未返回有效结果，已保留待审') from error
    if 'error' in result:
        cls = {'OSError': OSError, 'ValueError': ValueError}.get(result['kind'], RuntimeError)
        raise cls(result['error'])
    return result


def _inventory_files(root):
    """Read metadata only. Run in a separate interpreter, without collector FDs."""
    require_nvidia_path(root)
    result = []
    for name in ('raw', 'discarded'):
        folder = root / name
        try:
            names = os.listdir(folder)
        except FileNotFoundError:
            continue
        for filename in names:
            if not filename.endswith('.hdf5'):
                continue
            # DirEntry.is_file can hold the CPython 3.10 GIL across a remote
            # stat when SSHFS returns DT_UNKNOWN. lstat never follows a link.
            try:
                info = os.lstat(folder / filename)
            except FileNotFoundError:
                continue  # archived concurrently
            if stat.S_ISREG(info.st_mode):
                result.append([name, filename])
    require_nvidia_path(root)
    return result


class InventoryWorker:
    """One reader per catalog. Never vfork from a periodic refresh."""
    def __init__(self, root):
        self.root = root
        self.lock = threading.Lock()
        self.closed = False
        self._start()

    def _start(self):
        self.pending = False
        self.buf = bytearray()
        self.proc = subprocess.Popen(
            [sys.executable, '-BS', __file__, '--scan-recordings', str(self.root)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, close_fds=True, bufsize=0)

    def _receive(self, stop):
        deadline = time.monotonic() + INVENTORY_TIMEOUT
        fd = self.proc.stdout.fileno()
        while not stop.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # No new request until the late response has been discarded.
                raise TimeoutError('读取录像目录超时，请检查 LubanCat 连接')
            if not select.select([fd], [], [], min(remaining, .2))[0]:
                continue
            block = os.read(fd, 65536)
            if not block:
                raise RuntimeError('录像统计进程已退出，将自动重试')
            self.buf.extend(block)
            if block.endswith(b'\n'):
                data, self.buf = self.buf, bytearray()
                self.pending = False
                return data
        raise InterruptedError('已停止读取录像目录')

    def read(self, stop):
        with self.lock:
            if self.closed or stop.is_set():
                raise InterruptedError('已停止读取录像目录')
            if self.proc.poll() is not None:
                # No outstanding work can publish from the previous process.
                self.proc.stdin.close()
                self.proc.stdout.close()
                self._start()
            if self.pending:
                self._receive(stop)  # result belongs to an earlier generation
            self.proc.stdin.write(b'list\n')
            self.pending = True
            data = self._receive(stop)
            try:
                reply = json.loads(data)
                if 'error' in reply:
                    raise RuntimeError('读取录像目录失败：' + reply['error'])
                return {self.root / folder / name for folder, name in reply['files']}
            except (ValueError, TypeError, KeyError) as exc:
                raise RuntimeError('录像统计进程返回的数据不完整') from exc

    def close(self):
        with self.lock:
            if self.closed:
                return
            self.closed = True
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.stdin.close()
            self.proc.stdout.close()
            try:
                self.proc.wait(timeout=.5)
            except subprocess.TimeoutExpired:
                threading.Thread(target=self.proc.wait, daemon=True).start()


class Library:
    def __init__(self, root, write_behind=False):
        require_nvidia_path(root)
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        # write_behind: a commit updates memory and returns at once. One thread
        # writes the newest snapshot, so the collector never waits on SSHFS.
        self._write_behind = write_behind
        self._io_lock = threading.RLock()
        self._generation = self._written = 0
        self._writer_wake = threading.Event()
        self._writer_stop = False
        self._writer = None
        self.persist_error = None
        self._missing_reported = False
        self.lock = (self.root / '.collector.lock').open('a')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise RuntimeError('此数据目录已有采集窗口打开，请使用原窗口。')
        self._inventory_lock = threading.Lock()
        self._inventory_generation = 0
        self._inventory_stop = threading.Event()
        self._scanner = None
        try:
            self._scanner = InventoryWorker(self.root)
            self._open()
        except BaseException:
            if self._scanner:
                self._scanner.close()
            self.lock.close()
            raise
        threading.Thread(target=self._refresh_inventory, name='recording-file-inventory',
                         daemon=True).start()
        if write_behind:
            self._writer = threading.Thread(target=self._write_loop, name='catalog-writer',
                                            daemon=True)
            self._writer.start()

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
        self._encoded = {e['id']: _encode_row(e) for e in self.data['episodes']}
        slimmed = any(_index_row(e) != e for e in self.data['episodes'])
        if slimmed and self._version:
            self._backup_full_index()
        if not self._version or self._journal_version or changed or slimmed:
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

    def _backup_full_index(self):
        """Keep the pre-slimming index once. A hard link transfers nothing over SSHFS."""
        backup = self.path.with_name('manifest.json.full-' +
                                     datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
        try:
            os.link(self.path, backup)
            # A new link only bumps ctime. Accept that, but nothing else.
            linked = _stamp(self.path)
            if linked and self._version and linked[:3] == self._version[:3]:
                self._version = linked
        except OSError:
            try:
                _write(backup, self.path.read_bytes())
            except OSError as error:
                print('完整索引备份失败，继续精简（质检详情仍在 HDF5 和 .quality.json）：',
                      error, flush=True)
                return
        print('采集索引已精简，原完整索引备份为', backup.name, flush=True)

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
            if len(files)==1 and files[0].name == 'episode_%06d.aborted.hdf5'%idx:
                # A disconnected host may only have seen a partial frame count.
                # Only repair a closed, independently verified aborted row.
                path=files[0]
                try:
                    status=json.loads(path.with_suffix('.status.json').read_bytes())
                    if (status['path']==str(path) and status.get('error')
                            and status['frames'] != e.get('frames') and not path.is_symlink()):
                        from native_hdf5 import File
                        with File(path) as f:
                            if (f.attrs.get('episode_id')==idx and f.attrs.get('recording_aborted')
                                    and not f.attrs.get('complete') and f.attrs.get('review_status')=='pending'
                                    and len(f['action'])==status['frames']):
                                e['frames']=status['frames']
                                changed=True
                except Exception as exc:
                    print('中止记录待核',idx,str(exc),flush=True)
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
        return self._scanner.read(self._inventory_stop)

    def _publish(self, files, generation=None):
        # Build outside the lock. Tk only copies a small, immutable summary.
        counts = dict.fromkeys(('accepted', 'retained_issues', 'pending', 'discarded'), 0)
        pending, collected, by_day, swings = [], 0, {}, {}
        for entry in self.data['episodes']:
            status, filename = entry['status'], entry.get('file')
            if status in RETAINED:
                collected += 1
                day = _local_day(entry.get('created'))
                if day:
                    by_day[day] = by_day.get(day, 0) + 1
                    swing = _swing(entry)
                    if swing is not None:
                        number, total = swings.get(day, (0, 0.))
                        swings[day] = [number + 1, round(total + swing, 1)]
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
        counts['collected_by_day'] = by_day  # replaced, never mutated
        counts['swing_by_day'] = swings      # recordings measured and the sum of their angles
        with self._inventory_lock:
            if generation is not None and generation != self._inventory_generation:
                return
            self._inventory_generation += 1
            self._recording_files = files
            self._counts = counts
            self._pending = pending

    def _refresh_inventory(self):
        failed = False
        while not self._inventory_stop.wait(2):
            with self._inventory_lock:
                generation = self._inventory_generation
            try:
                files = self._scan_recordings()
            except (OSError, RuntimeError) as error:
                if not failed and not self._inventory_stop.is_set():
                    print('录像统计暂缓，保留上次结果并自动重试：', error, flush=True)
                failed = True
                continue
            if self._inventory_stop.is_set():
                return
            if failed:
                print('录像统计已恢复', flush=True)
                failed = False
            if files != self._recording_files:
                self._publish(files, generation)

    def _check_version(self):
        require_nvidia_path(self.root)
        with self._io_lock:
            current = _stamp(self.path)
            if current is None and self._version is not None:
                # The index (or the whole data folder) was deleted. This
                # process holds the only authoritative copy: write it back.
                if not self._missing_reported:
                    self._missing_reported = True
                    print('采集索引 manifest.json 不见了，按内存中的完整目录重建', flush=True)
            elif current != self._version:
                raise RuntimeError('采集索引已被外部修改，已拒绝覆盖，请停止采集后核对并重新打开')
            if _stamp(self.log_path) != self._journal_version:
                raise RuntimeError('采集索引已被外部修改，已拒绝覆盖，请停止采集后核对并重新打开')

    def _ensure_folders(self):
        """Recreate a deleted data folder layout before writing into it."""
        for folder in (self.root, self.root / 'raw', self.root / 'discarded'):
            if folder.is_dir():
                continue
            try:
                folder.mkdir(mode=0o700, exist_ok=True)
                if self._version is not None:  # vanished, not a brand-new root
                    print('保存目录不存在，已自动创建：', folder, flush=True)
            except OSError as error:
                # The SSHFS mount root itself cannot be created from here; the
                # LubanCat side recreates it. The next write retries.
                print('保存目录不存在，暂时无法创建：', folder, error, flush=True)
                return

    def _payload(self, data, encoded):
        # Keep the public JSON snapshot immediately readable without holding
        # the GIL for a multi-megabyte json.dumps on every control transition.
        header = {key: value for key, value in data.items() if key != 'episodes'}
        rows = b','.join(encoded[e['id']] for e in data['episodes'])
        return _encode(header)[:-2] + b',"episodes":[' + rows + b']}\n'

    def _write_index(self, payload):
        self._ensure_folders()

        def published():
            self._version = _stamp(self.path)
            self._missing_reported = False
        _write(self.path, payload, self._check_version, self._io_lock, published)

    def _persist(self, data, changed):
        encoded = self._encoded.copy()
        for entry in changed:
            encoded[entry['id']] = _encode_row(entry)
        self._write_index(self._payload(data, encoded))
        self._encoded = encoded

    def _write_loop(self):
        failures = 0
        while True:
            delay = WRITER_RETRY[min(failures, len(WRITER_RETRY)) - 1] if failures else None
            self._writer_wake.wait(delay)
            self._writer_wake.clear()
            with self._io_lock:
                stop, dirty = self._writer_stop, self._generation != self._written
            if not dirty:
                if stop:
                    return
                continue
            try:
                self._flush()
            except Exception as error:
                failures += 1
                message = str(error) or type(error).__name__
                if message != self.persist_error:
                    print('采集索引写入失败，后台重试：', message, flush=True)
                self.persist_error = message
                if stop and failures >= 3:
                    return
                continue
            if self.persist_error:
                print('采集索引已补写成功', flush=True)
            failures, self.persist_error = 0, None

    def _flush(self):
        with self._io_lock:
            generation, data, encoded = self._generation, self.data, self._encoded
        if generation == self._written:
            return
        self._write_index(self._payload(data, encoded))
        self._written = generation

    def flush(self, timeout=10):
        """Wait until the newest commit is on disk (write-behind mode)."""
        deadline = time.monotonic() + timeout
        while self._generation != self._written:
            if self._writer is None or not self._writer.is_alive():
                self._flush()
                return
            self._writer_wake.set()
            if time.monotonic() > deadline:
                raise TimeoutError('采集索引仍未写入：%s' % (self.persist_error or '等待超时'))
            time.sleep(.02)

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
        if self._write_behind:
            # Rows are replaced, never mutated, so the writer's snapshot of
            # (data, encoded) stays consistent while it is being written.
            with self._io_lock:
                encoded = self._encoded.copy()
                encoded[entry['id']] = _encode_row(entry)
                self.data, self._encoded = data, encoded
                self._generation += 1
            self._writer_wake.set()
        else:
            self._persist(data, [entry])
            self.data = data
        files = self._recording_files.copy()
        if previous and previous.get('file'):
            files.discard(self.root / previous['file'])
        if present:
            files.add(self.root / entry['file'])
        self._publish(files)
        return entry

    def reserve(self, *, created=None):
        if self.persist_error:
            # Don't pile new recordings onto an index that cannot be saved.
            raise RuntimeError('采集索引写入失败，后台重试中，暂不开始新录制：' + self.persist_error)
        idx = self.data['next_id']
        while idx in self._occupied:
            idx += 1
        if created is None:
            created = datetime.datetime.now().astimezone()
        else:
            try:
                if not isinstance(created, str) or len(created) > 40:
                    raise ValueError
                created = datetime.datetime.fromisoformat(created)
                if created.utcoffset() is None:
                    raise ValueError
            except ValueError:
                raise ValueError('录制预留时间需要包含时区') from None
        self._commit({'id': idx, 'file': '', 'status': 'writing', 'frames': 0,
                      'created': created.isoformat()})
        return idx

    def _entry(self, idx):
        return next(e for e in self.data['episodes'] if e['id'] == idx)

    def cancel(self, idx, reason):
        old = self._entry(idx)
        if old['status'] != 'writing':
            raise RuntimeError('只能取消尚未保存的录制')
        return self._commit(dict(old, status='cancelled', error=str(reason)), old)

    def pending(self, episode):
        if (getattr(episode, 'start_rejected', False) is True and not episode.path
                and not episode.frames and episode.error):
            return self.cancel(episode.episode_id, episode.error)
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

    def _review_and_move(self, entry, keep, source, target):
        # Pin this directory entry across exec and retries. Cached lengths may
        # grow and SSHFS inode numbers are not stable across separate opens.
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            original = os.fstat(fd)
            if not stat.S_ISREG(original.st_mode):
                raise RuntimeError('录制文件类型异常，已停止审查')

            def verify():
                self._check_version()
                if (self._entry(entry['id']) is not entry or entry['status'] != 'pending'
                        or source != self.root / entry['file']
                        or not os.path.samestat(original, source.lstat())):
                    raise RuntimeError('待审记录已变更，未提交')
                if source != target and os.path.lexists(target):
                    raise FileExistsError('禁止覆盖已有数据: ' + str(target))

            job = dict(source=str(source.absolute()), source_fd=fd, id=entry['id'],
                       keep=keep, quality=entry.get('quality', {}))
            for delay in (0, *REVIEW_OPEN_DELAYS):
                if delay:
                    time.sleep(delay)
                verify()
                result = _run_review(job, self.lock.fileno())
                if 'short_open' not in result:
                    break
                if not delay:
                    print('第 %06d 条读取长度不足，后台重试：%s' %
                          (entry['id'], result['short_open']), flush=True)
            else:
                raise OSError('第 %06d 条文件长度仍不足，已保留待审：%s' %
                              (entry['id'], result['short_open']))

            # Only the owner of the catalog can publish a decision. Recheck
            # after the potentially slow HDF5 close, before publishing anything.
            quality, frames = result['quality'], result['frames']
            _write(target.with_suffix('.quality.json'), _encode(quality), verify)
            if source != target:
                source.rename(target)
                sync_dir(target.parent)
                if source.parent != target.parent:
                    sync_dir(source.parent)
            return quality, frames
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
        quality, frames = self._review_and_move(entry, keep, source, target)
        status = ('retained_issues' if quality['issues'] else 'accepted') if keep else 'discarded'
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
        self._scanner.close()
        if self._writer is not None:
            with self._io_lock:
                self._writer_stop = True
            self._writer_wake.set()
            self._writer.join(15)
            if self._generation != self._written:
                # Safe: on reopen, unregistered files are kept for checking
                # and interrupted saves return to the review queue.
                print('采集索引关闭前未能写入，下次打开时会核对录制文件：',
                      self.persist_error, flush=True)
        try:
            self.lock.close()
        except OSError as error:
            if error.errno not in (errno.ENOTCONN, errno.ESTALE, errno.EIO):
                raise


if __name__ == '__main__' and len(sys.argv) == 3 and sys.argv[1] == '--scan-recordings':
    for request in sys.stdin.buffer:
        if request != b'list\n':
            break
        try:
            response = dict(files=_inventory_files(Path(sys.argv[2])))
        except (OSError, RuntimeError, ValueError) as exc:
            response = dict(error=str(exc))
        payload = json.dumps(response, separators=(',', ':')).encode('ascii')
        sys.stdout.buffer.write(payload + b'\n')
        sys.stdout.buffer.flush()


if __name__ == '__main__' and sys.argv[1:] == ['--review-hdf5']:
    try:
        reply = _review_hdf5(json.load(sys.stdin.buffer))
    except Exception as exc:
        reply = dict(error=str(exc) or type(exc).__name__,
                     kind='OSError' if isinstance(exc, OSError) else type(exc).__name__)
    sys.stdout.buffer.write(_encode(reply))
