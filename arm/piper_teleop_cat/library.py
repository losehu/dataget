"""Persistent, exclusive dataset catalog with atomic manifests and monotonic IDs."""
import datetime
import errno
import fcntl
import json
import os
from pathlib import Path
import threading

import h5py
from storage import require_nvidia_path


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
        self.path = self.root / 'manifest.json'
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {'next_id': 1, 'episodes': []}
        self._inventory_lock = threading.Lock()
        self._inventory_generation = 0
        self._inventory_stop = threading.Event()
        self._recording_files = self._scan_recordings()
        # Discover pre-catalog episodes and reconcile a crash between rename and manifest save.
        known = {str(self.root / e['file']) for e in self.data['episodes'] if e.get('file')}
        known.update(str(self.root/e['original_file']) for e in self.data['episodes'] if e.get('original_file'))
        raw = self.root / 'raw'
        for p in sorted(self._recording_files):
            if p.parent != raw or not p.name.startswith('episode_'):
                continue
            if str(p) in known:
                continue
            matching = next((e for e in self.data['episodes'] if p.name.startswith('episode_%06d.' % e['id'])), None)
            if matching:
                matching['file'] = str(p.relative_to(self.root))
                matching['status'] = 'pending'
                continue
            idx = self.data['next_id']
            self.data['next_id'] += 1
            status, frames = 'pending', 0
            try:
                with h5py.File(p) as f:
                    frames = len(f.get('action', []))
                    if f.attrs.get('review_status') == 'accepted':
                        status = 'accepted'
            except OSError:
                pass
            self.data['episodes'].append({'id': idx, 'file': str(p.relative_to(self.root)), 'status': status,
                                          'frames': frames, 'quality': {'issues': ['从已有文件恢复，请核对']}})
        for e in self.data['episodes']:
            if e['status'] == 'writing':
                e['status'] = 'pending'
                e['quality'] = {'issues': ['上次程序未正常结束，请检查恢复数据']}
                base = self.root / 'raw' / ('episode_%06d' % e['id'])
                choices = sorted(p for p in self._recording_files
                                 if p.parent == base.parent and p.name.startswith(base.name))
                e['file'] = str(choices[0].relative_to(self.root)) if choices else ''
        self.save()
        threading.Thread(target=self._refresh_inventory, name='recording-file-inventory',
                         daemon=True).start()

    def _scan_recordings(self):
        require_nvidia_path(self.root)
        folders = {self.root / 'raw', self.root / 'discarded'}
        folders.update((self.root / entry['file']).parent for entry in self.data['episodes']
                       if entry.get('file'))
        found = set()
        for folder in folders:
            if not folder.is_relative_to(self.root):
                continue
            try:
                with os.scandir(folder) as entries:
                    found.update(folder / entry.name for entry in entries
                                 if entry.name.endswith('.hdf5') and entry.is_file())
            except FileNotFoundError:
                continue
        return found

    def _refresh_inventory(self):
        while not self._inventory_stop.wait(2):
            with self._inventory_lock:
                generation = self._inventory_generation
            try:
                files = self._scan_recordings()
            except (OSError, RuntimeError):
                continue
            with self._inventory_lock:
                if generation == self._inventory_generation:
                    self._recording_files = files

    def _recording_changed(self, *, removed=None, added=None):
        with self._inventory_lock:
            self._inventory_generation += 1
            self._recording_files.discard(removed)
            if added is not None:
                self._recording_files.add(added)

    def save(self):
        require_nvidia_path(self.root)
        temp = self.path.with_suffix('.json.tmp')
        with temp.open('w') as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        temp.replace(self.path)

    def reserve(self):
        require_nvidia_path(self.root)
        idx = self.data['next_id']
        self.data['next_id'] += 1
        self.data['episodes'].append({'id': idx, 'file': '', 'status': 'writing', 'frames': 0,
                                     'created': datetime.datetime.now().astimezone().isoformat()})
        self.save()
        return idx

    def pending(self, episode):
        entry = next(e for e in self.data['episodes'] if e['id'] == episode.episode_id)
        saved=str(Path(episode.path).relative_to(self.root)) if episode.path else ''
        previous = self.root / entry['file'] if entry.get('file') else None
        path = self.root / saved if saved else None
        entry.update(file=saved, status='pending',
                     frames=episode.frames, quality=episode.quality)
        self._recording_changed(removed=previous, added=path if path and path.is_file() else None)
        self.save()
        return entry

    def decide(self, entry, keep):
        source = self.root / entry['file'] if entry.get('file') else None
        issues = entry.get('quality', {}).get('issues', [])
        if source and source.is_file():
            folder = 'raw' if keep else 'discarded'
            target = self.root / folder / ('episode_%06d.hdf5' % entry['id'])
            target.parent.mkdir(exist_ok=True)
            if target != source and target.exists():
                raise FileExistsError('禁止覆盖已有数据: ' + str(target))
            try:
                with h5py.File(source, 'r+') as f:
                    f.attrs['review_status'] = 'accepted' if keep else 'discarded'
                    f.attrs['retained_with_issues'] = bool(issues and keep)
                    f.attrs['episode_id'] = entry['id']
            except OSError:
                issues = issues or ['HDF5 不可读取；仅保留供恢复，不能训练']
            if source != target:
                source.rename(target)
            self._recording_changed(removed=source, added=target)
            entry['file'] = str(target.relative_to(self.root))
            entry['status'] = ('retained_issues' if issues else 'accepted') if keep else 'discarded'
            target.with_suffix('.quality.json').write_text(json.dumps(entry.get('quality', {}), ensure_ascii=False, indent=2) + '\n')
        else:
            entry['status'] = 'missing'
            self._recording_changed(removed=source)
        self.save()
        return entry

    def counts(self):
        counts = dict.fromkeys(('accepted', 'retained_issues', 'pending', 'discarded'), 0)
        with self._inventory_lock:
            for entry in self.data['episodes']:
                status, filename = entry['status'], entry.get('file')
                if status in counts and filename and self.root / filename in self._recording_files:
                    counts[status] += 1
        return counts

    def pending_entries(self):
        with self._inventory_lock:
            return [entry for entry in self.data['episodes']
                    if entry['status'] == 'pending' and entry.get('file')
                    and self.root / entry['file'] in self._recording_files]

    def close(self):
        self._inventory_stop.set()
        try:
            self.lock.close()
        except OSError as error:
            # A disconnected SSHFS descriptor can fail close even after a new
            # healthy mount exists. Python has still released the descriptor.
            if error.errno not in (errno.ENOTCONN,errno.ESTALE,errno.EIO):
                raise
