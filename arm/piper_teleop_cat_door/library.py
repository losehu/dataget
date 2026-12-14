"""Persistent, exclusive dataset catalog with atomic manifests and monotonic IDs."""
import datetime
import errno
import fcntl
import json
import os
from pathlib import Path
import threading
import time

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
        self.log_path = self.root / 'manifest.jsonl'
        self._persisted = {}            # id -> 上次落盘的那行；用来只追加真正变过的条目
        self._persisted_next_id = None
        self.data = self._load()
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
        self._compact()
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

    def _load(self):
        """读索引：优先追加日志，没有就从旧的整份 manifest.json 迁移过来。"""
        if self.log_path.exists():
            entries, next_id = {}, 1
            for line in self.log_path.read_text(encoding='utf-8').splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    # 崩溃时写了一半的末行。丢掉这一行，不能让它毁掉整份索引；
                    # 真正重要的是「已经完整落盘的那些条目一条都不少」。
                    continue
                if not isinstance(record, dict):
                    continue
                if '_next_id' in record:
                    next_id = max(next_id, int(record['_next_id']))
                elif 'id' in record:
                    entries[record['id']] = record      # 同一个 id，后写的覆盖先写的
            data = {'next_id': max(next_id, max(entries, default=0) + 1),
                    'episodes': [entries[k] for k in sorted(entries)]}
            # 记下每条「已经在日志里的样子」。不记的话，__init__ 末尾那次 save() 会把
            # 全部条目当成新的再追加一遍：日志每启动一次涨 2.4 MB，启动也越来越慢。
            # 启动时对账真改过的条目（writing -> pending 之类）照样会被追加，不受影响。
            self._persisted = {e['id']: json.dumps(e, ensure_ascii=False, sort_keys=True)
                               for e in data['episodes']}
            self._persisted_next_id = data['next_id']
            return data
        if self.path.exists():
            return json.loads(self.path.read_text())
        return {'next_id': 1, 'episodes': []}

    def save(self, *entries):
        """把变化过的条目追加到日志末尾。不带参数 = 全量比对（只在启动迁移时用）。

        2026-12-11：这里原来是把整份 manifest.json 重写一遍再 fsync。那个文件已经
        3.64 MB，而它在 sshfs 上、也就是 WiFi 那条链路上，实测一次 773~945 ms，
        并且是在 Tk 的 UI 线程上同步做的。UI 线程正是唯一刷新 ui_heartbeat 的地方，
        而 LubanCat 看门狗的 ui_lease 是 800 ms —— 于是按一下录制就把自己的心跳饿死，
        Cat 判 'ARM user interface stalled' 锁停从臂，跟随当场停；控制循环一停，
        controller.history 就冻住，START 带过去的快照已经旧了几百毫秒，Cat 再报
        「图像与控制样本间隔超过 300 ms」。症状全在录制上，病根在这一行。
        千兆网线上同样的写入只要几十毫秒，所以这个 bug 一直藏到上了 WiFi 才爆出来。
        现在一次按录制只追加约 200 字节，耗时和已有条目数无关。
        """
        require_nvidia_path(self.root)
        lines, changed = [], []
        for entry in (entries or self.data['episodes']):
            text = json.dumps(entry, ensure_ascii=False, sort_keys=True)
            if self._persisted.get(entry['id']) == text:
                continue
            lines.append(text)
            changed.append((entry['id'], text))
        if self.data['next_id'] != self._persisted_next_id:
            lines.append(json.dumps({'_next_id': self.data['next_id']}))
        if not lines:
            return
        with self.log_path.open('a', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
            f.flush()
            os.fsync(f.fileno())        # 只 fsync 这几百字节，不是整份索引
        for idx, text in changed:
            self._persisted[idx] = text
        self._persisted_next_id = self.data['next_id']

    def _compact(self):
        """把日志重写成「每个条目一行」。只在启动时调：那时没有并发写，不会丢追加。"""
        try:
            live = sum(len(t) + 1 for t in self._persisted.values())
            if not self.log_path.exists() or self.log_path.stat().st_size <= max(live * 3, 1 << 20):
                return
            temp = self.log_path.with_suffix('.jsonl.tmp')
            with temp.open('w', encoding='utf-8') as f:
                for entry in self.data['episodes']:
                    f.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + '\n')
                f.write(json.dumps({'_next_id': self.data['next_id']}) + '\n')
                f.flush()
                os.fsync(f.fileno())
            temp.replace(self.log_path)
        except (OSError, RuntimeError):
            pass        # 压实失败不影响正确性，日志照样能读

    def snapshot(self):
        """整份 manifest.json，只在 close() 时写一次——采集期间绝不能碰。

        2026-12-11：先是发现 save() 同步重写这 3.64 MB 会卡死 UI 线程（ui_lease 800 ms），
        于是我把它丢进后台线程。结果当天就被现场打脸：线程是不挡 UI 了，可那 3.64 MB
        照样要挤同一条 WiFi。实测一边写一边量链路 RTT：

            空闲    avg 2.36 ms   max 7.98 ms    丢包 0%
            写入中  avg 92.8 ms   max 207.5 ms   丢包 4.67%

        episode_001575 就这么废的：上一条 1.22 GB 存盘后触发快照，紧接着开录，
        样本年龄一上来就是 p50 86 / max 245 ms，跟随指令跟着超时、链路 301 ms 没报文。
        「不占 CPU」和「不占空口」是两件事，挪线程只解决了前一件。
        真索引是 manifest.jsonl（一次按录制约 125 字节）；这份整份快照只是给外部脚本和
        人看的，推迟到退出时写完全够用，崩溃了也能从 jsonl 完整重建。
        """
        try:
            require_nvidia_path(self.root)
            text = json.dumps(self.data, ensure_ascii=False, indent=2)
            temp = self.path.with_suffix('.json.tmp')
            with temp.open('w', encoding='utf-8') as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            temp.replace(self.path)
        except (OSError, RuntimeError, ValueError):
            pass

    def reserve(self):
        require_nvidia_path(self.root)
        idx = self.data['next_id']
        self.data['next_id'] += 1
        self.data['episodes'].append({'id': idx, 'file': '', 'status': 'writing', 'frames': 0,
                                     'created': datetime.datetime.now().astimezone().isoformat()})
        self.save(self.data['episodes'][-1])
        return idx

    def pending(self, episode):
        entry = next(e for e in self.data['episodes'] if e['id'] == episode.episode_id)
        saved=str(Path(episode.path).relative_to(self.root)) if episode.path else ''
        previous = self.root / entry['file'] if entry.get('file') else None
        path = self.root / saved if saved else None
        entry.update(file=saved, status='pending',
                     frames=episode.frames, quality=episode.quality)
        self._recording_changed(removed=previous, added=path if path and path.is_file() else None)
        self.save(entry)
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
        self.save(entry)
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
        self.snapshot()        # 退出时补一份完整快照；慢也无所谓，这时已经没有跟随了
        try:
            self.lock.close()
        except OSError as error:
            # A disconnected SSHFS descriptor can fail close even after a new
            # healthy mount exists. Python has still released the descriptor.
            if error.errno not in (errno.ENOTCONN,errno.ESTALE,errno.EIO):
                raise
