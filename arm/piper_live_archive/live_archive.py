#!/usr/bin/python3
"""边录边传: move reviewed episodes from LubanCat to ARM while the collector keeps running.

Started by the collector UI (teleop.py) or by hand; one instance per ARM user (flock).
Talks to cat/piper_archive/archive_serve.py over its own ssh session (forced-command key),
never through the recording's /mnt/piper_cat sshfs channel.

Per episode (same rules as the skill's migrate.py):
  * manifest status accepted / retained_issues / discarded -> copy every episode_N.* file,
    verify, then ask LubanCat to delete the source;
  * pending + *.aborted.* -> copy only (once), never delete;
  * confirmed Cat HEVC abort -> separate diagnostic copy, keep every Cat file;
  * anything pending, writing or with a *.partial.* file is left alone.
A source file is deleted only after: ARM-received SHA-256 == SHA-256 LubanCat computed
while reading it == SHA-256 re-read from the fsynced ARM copy, sizes match, all Cat
H.265 streams pass a full decode, and LubanCat re-checks the manifest and file stats.

LubanCat pauses sending while recording (*.partial.hdf5 present) and for quiet_s after;
otherwise it is limited to rate_mb_s. Status for the UI: ~/.cache/piper-live-archive/status.json
Settings: the app's live_archive.json (NOT config.json, which teleop.py rewrites on every
follow start), overridden by the command line.
"""
import argparse
import follow_gate
import follow_pace
import contextlib
import ctypes
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

HOME = Path.home()
VIDEO_PYTHON = HOME / 'piper_teleop_cat/.venv-py310/bin/python'
VIDEO_SCRIPT = Path(__file__).with_name('video_archive.py')
STATE = HOME / '.cache' / 'piper-live-archive'
KEY = HOME / '.config' / 'piper-live-archive' / 'id_ed25519'
KNOWN = HOME / '.config' / 'piper-live-archive' / 'known_hosts'
NETWORK = HOME / 'piper_teleop_cat/network.json'
MOUNT = '/mnt/piper_cat'
WIFI_PEER = '192.168.57.2'
WIFI_RATE_MB_S = 3.0
AP80_RATE_MB_S = 5.0
LOCAL_FOR_PEER = {'192.168.1.3': '192.168.1.1', '192.168.56.1': '192.168.56.100',
                  WIFI_PEER: '192.168.57.1'}
FINAL = ('accepted', 'retained_issues', 'discarded')
FOLDERS = ('raw', 'discarded')
REL = re.compile(r'(raw|discarded)/episode_\d+\.[A-Za-z0-9._-]+$')
DEFAULTS = dict(rate_mb_s=20.0, rate_recording_mb_s=0.0, quiet_s=5.0, poll_s=3.0,
                rate_follow_mb_s=0.0, archive_root=str(HOME / '采集数据归档'))
stop = False


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def write_json(path, data):
    tmp = path.with_name(path.name + '.tmp')
    with tmp.open('w') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def fsync_dir(d):
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def batch_lock(folder):
    """Serialize checksum changes with the independent local video packer."""
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def lower_self():
    try:
        os.setpriority(os.PRIO_PROCESS, 0, 19)
    except OSError:
        pass
    nr = {'x86_64': 251, 'aarch64': 30}.get(os.uname().machine)
    if nr:
        ctypes.CDLL(None).syscall(nr, 1, 0, 3 << 13)     # ionice -c3


def mounted_peer():
    """Require a single, unambiguous mount before opening a new session."""
    matches = []
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        fields = line.split()
        if fields[4] != MOUNT:
            continue
        split = fields.index('-')
        matches.append((fields[split + 1], fields[split + 2]))
    if len(matches) == 1:
        kind, source = matches[0]
        if kind == 'fuse.sshfs' and source.startswith('cat@'):
            return source.split('@', 1)[1].split(':', 1)[0]
    return None


def wifi_rate_mb_s():
    """Read once per file. A stale WiFi mount can outlive a profile change."""
    try:
        cfg = json.loads(NETWORK.read_bytes())
    except (OSError, ValueError, RecursionError):
        return WIFI_RATE_MB_S
    if (isinstance(cfg, dict) and cfg.get('wifi_ap80') is True
            and isinstance(cfg.get('paired_profiles'), list) and 'wifi' in cfg['paired_profiles']
            and cfg.get('connection_profile') == 'wifi'
            and cfg.get('local_ip') == LOCAL_FOR_PEER[WIFI_PEER] and cfg.get('peer_ip') == WIFI_PEER):
        return AP80_RATE_MB_S
    return WIFI_RATE_MB_S


def transfer_rates(opts, peer):
    """Apply the optional per-host WiFi ceiling only on the active wireless mount."""
    rate, recording = opts.rate_mb_s, opts.rate_recording_mb_s
    if peer != WIFI_PEER:
        return rate, recording
    limit = vars(opts).get('wifi_rate_mb_s', AP80_RATE_MB_S)
    # Cat's pacer floors non-recording transfers at 100 kB/s.
    if type(limit) not in (int, float) or not .1 <= limit < float('inf'):
        raise ValueError('wifi_rate_mb_s 必须是至少 0.1 的有限数值')
    return min(rate, wifi_rate_mb_s(), limit), min(recording, WIFI_RATE_MB_S, limit)


def follow_rate(opts, peer):
    """Ceiling while following without recording, in MB/s. 0 = paused."""
    rate = vars(opts).get('rate_follow_mb_s', 0)
    if type(rate) not in (int, float) or not 0 <= rate < float('inf'):
        raise ValueError('rate_follow_mb_s 必须是不小于 0 的有限数值')
    rate = min(rate, transfer_rates(opts, peer)[0])
    return min(rate, WIFI_RATE_MB_S) if peer == WIFI_PEER else rate


class MountChanged(ConnectionError):
    """An idle link switch may leave the previous SSH stream alive."""


class Remote:
    guard = None

    def __init__(self, peer):
        self.peer = peer
        self.write_lock = threading.Lock()
        self.next_mount_check = time.monotonic() + 1
        local = LOCAL_FOR_PEER[peer]
        cmd = ['ssh', '-T', '-i', str(KEY), '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes',
               '-o', 'UserKnownHostsFile=' + str(KNOWN), '-o', 'StrictHostKeyChecking=yes',
               '-o', 'BindAddress=' + local, '-o', 'ConnectTimeout=3', '-o', 'Compression=no',
               '-o', 'ServerAliveInterval=2', '-o', 'ServerAliveCountMax=5',
               '-o', 'Ciphers=aes128-gcm@openssh.com,chacha20-poly1305@openssh.com',
               'cat@' + peer]
        # stderr goes to a file: an unread PIPE deadlocks ssh once it fills (~64 KiB).
        self.errors = STATE / 'ssh-stderr.log'
        self.errlog = self.errors.open('wb')
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=self.errlog, bufsize=0)
        self.fd = self.p.stdout.fileno()
        self.buf = b''
        try:
            hello = self.read()
        except MountChanged:
            self.close()
            raise
        except (ConnectionError, ValueError) as error:
            self.close()
            raise RuntimeError('LubanCat 归档端无响应：%s；%s' % (error, self.stderr_tail()))
        if hello.get('t') != 'hello':
            self.close()
            raise RuntimeError('LubanCat 归档端拒绝：%s %s' %
                               (hello.get('error') or hello, self.stderr_tail()))
        self.hello = hello

    def stderr_tail(self):
        try:
            if not self.errlog.closed:
                self.errlog.flush()
            return self.errors.read_text(errors='replace').strip()[-300:]
        except OSError:
            return ''

    def fill(self, timeout):
        """One os.read with a deadline. A wedged LubanCat must not block us forever: sshd
        keeps answering keepalives, so only our own deadline can notice."""
        deadline = time.monotonic() + timeout
        while True:
            now = time.monotonic()
            if now >= self.next_mount_check:
                if mounted_peer() != self.peer:
                    raise MountChanged('采集连接已切换')
                self.next_mount_check = now + 1
            if now >= deadline:
                raise ConnectionError('LubanCat 归档端 %.0f 秒无响应' % timeout)
            if select.select([self.fd], [], [], min(1., deadline - now))[0]:
                break
        block = os.read(self.fd, 1 << 20)
        if not block:
            raise ConnectionError('LubanCat 归档连接断开')
        self.buf += block

    def read(self, timeout=120):
        """The next JSON line (own buffering: select alone cannot see buffered bytes)."""
        while b'\n' not in self.buf:
            if len(self.buf) > 1 << 20:
                raise ValueError('LubanCat 归档端返回了超长的一行')
            self.fill(timeout)
        line, self.buf = self.buf.split(b'\n', 1)
        return json.loads(line)

    def read_exact(self, n, timeout=120):
        while len(self.buf) < n:
            self.fill(timeout)
        block, self.buf = self.buf[:n], self.buf[n:]
        return block

    def call(self, **req):
        self.write(json.dumps(req, ensure_ascii=False).encode() + b'\n')

    def write(self, line):
        with self.write_lock:           # the follow guard writes from its own thread
            self.p.stdin.write(line)
            self.p.stdin.flush()

    def watch_follow(self, limit_mb_s):
        """Allow paced transfer while following. Without it, following pauses everything."""
        if limit_mb_s <= 0:
            return None
        try:
            probe = follow_pace.Probe(self.peer, LOCAL_FOR_PEER[self.peer])
        except OSError as error:
            return '无法测量链路延迟，跟随中保持暂停：%s' % error
        self.guard = follow_pace.Guard(probe, limit_mb_s * 1e6, self.write)
        self.guard.start()
        return None

    def rpc(self, **req):
        self.call(**req)
        rep = self.read()
        if rep.get('t') == 'error':
            raise RemoteError(rep)
        return rep

    def close(self):
        if self.guard is not None:
            self.guard.close()
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(2)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        try:
            self.errlog.close()
        except OSError:
            pass


class RemoteError(Exception):
    pass


class Archiver:
    def __init__(self, opts):
        self.o = opts
        STATE.mkdir(parents=True, exist_ok=True)
        self.root = Path(opts.archive_root)
        self.dest = None
        self.batch_id = None
        self.rows = []
        self.compressor = None
        self.next_compressor = 0
        self.copied_path = self.root / '.live_archive_copied_only.json'
        self.copied = json.loads(self.copied_path.read_text()) if self.copied_path.exists() else {}
        self.retry_after = {}
        self.verify_errors = {}
        self.diagnostic_stamps = {}
        self.status = dict(state='starting', since=now_iso(), pid=os.getpid(), moved=0, copied_only=0,
                           parent_pid=vars(opts).get('parent_pid'),
                           by_status={}, bytes=0, dest=None, current=None, cat_free=None, cat_total=None,
                           backlog_episodes=None, backlog_bytes=None, error=None, recording=False,
                           unconfirmed=[], warning=None, cat_hevc_verified=0, diagnostic_ids=[])
        self.last_status = 0
        self.follow_queue = []
        self.guard = None
        self.log = (STATE / 'log.jsonl').open('a')

    def resume_unconfirmed(self, peer):
        """Recover an interrupted delete in the original batch, under the singleton lock."""
        path = STATE / 'status.json'
        parent = self.status['parent_pid']
        if not parent or not peer or not path.exists():
            return
        try:
            old = json.loads(path.read_text())
            # Pre-upgrade status did not have parent_pid. Only take it over on
            # an orderly stop. A new collector normally starts a new batch.
            if (not old.get('unconfirmed') or old.get('peer') != peer
                    or old.get('parent_pid', parent) != parent
                    or ('parent_pid' not in old and old.get('state') != 'stopped')):
                return
            dest = Path(old['dest'])
            if (dest.parent != self.root or not re.fullmatch(r'LubanCat_live_\d{8}_\d{6}', dest.name)
                    or dest.resolve(strict=True) != self.root.resolve(strict=True) / dest.name
                    or any((dest / name).is_symlink() for name in
                           (*FOLDERS, 'manifest.json', 'SHA256.json'))):
                raise ValueError('invalid archive directory')
            identity = self.batch_identity(dest)
            with batch_lock(dest):
                doc = json.loads((dest / 'manifest.json').read_text())
                sums = json.loads((dest / 'SHA256.json').read_text())
                rows = doc['episodes']
                if (doc.get('live_archive') is not True or not isinstance(sums, dict)
                        or len({r['id'] for r in rows}) != len(rows)
                        or any(r['file'] not in sums for r in rows)):
                    raise ValueError('invalid archive metadata')
                restored = {k: old[k] for k in ('since', 'moved', 'by_status', 'bytes', 'dest',
                            'copied_only', 'cat_hevc_verified', 'unconfirmed', 'warning')}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self.note(event='resume_refused', error=str(exc))
            return
        self.dest, self.rows, self.batch_id = dest, rows, identity
        self.status.update(restored)
        self.note(event='resumed', dest=str(dest), unconfirmed=old['unconfirmed'])

    def note(self, **event):
        event['time'] = now_iso()
        self.log.write(json.dumps(event, ensure_ascii=False) + '\n')
        self.log.flush()

    def publish(self, force=False, **change):
        while self.guard is not None and self.guard.events:
            self.note(**self.guard.events.popleft())
        if change.get('cat_free') is not None:
            change['free_updated'] = time.time()
        if 'backlog_episodes' in change:
            change['backlog_updated'] = time.time()
        self.status.update(change)
        if force or time.monotonic() - self.last_status > 0.5:
            self.status['updated'] = time.time()
            if getattr(self.o, 'compress_hevc', False) is True:
                try:
                    pack = json.loads((STATE / 'hevc-status.json').read_text())
                    if isinstance(pack, dict):
                        self.status['hevc'] = pack
                except (OSError, ValueError):
                    pass
            write_json(STATE / 'status.json', self.status)
            self.last_status = time.monotonic()

    def batch_identity(self, dest):
        ids = []
        for folder in (self.root, dest, *(dest / name for name in FOLDERS)):
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise NotADirectoryError('归档路径不是实际目录：' + str(folder))
            ids.append((info.st_dev, info.st_ino))
        return tuple(ids)

    def same_batch(self):
        try:
            return self.dest is not None and self.batch_identity(self.dest) == self.batch_id
        except (FileNotFoundError, NotADirectoryError):
            return False

    def require_batch(self):
        if not self.same_batch():
            raise FileNotFoundError('归档目录发生变化，保留源文件并重新传输')

    def ensure_dest(self):
        # Only switch batches BEFORE a transaction. Never split an episode
        # across two directories or seed a new manifest with the old rows.
        if self.same_batch() and (not self.rows or all(
                (self.dest / part).is_file() for part in ('manifest.json', 'SHA256.json'))):
            return self.dest
        previous = self.dest
        if self.root.is_symlink():
            raise NotADirectoryError('归档根目录不能是符号链接')
        self.root.mkdir(parents=True, exist_ok=True)
        if self.batch_id and self.root.stat().st_dev != self.batch_id[0][0]:
            raise OSError('归档磁盘已变更，请检查挂载')
        now = datetime.datetime.now()
        # A rapid restart or a replaced subdirectory may leave this second's
        # name occupied. Never adopt somebody else's batch.
        for offset in (0, 1):
            d = self.root / (now + datetime.timedelta(seconds=offset)).strftime('LubanCat_live_%Y%m%d_%H%M%S')
            try:
                d.mkdir(exist_ok=False)
                break
            except FileExistsError:
                if offset:
                    raise
        for sub in FOLDERS:
            (d / sub).mkdir()
        identity = self.batch_identity(d)
        fsync_dir(d)
        fsync_dir(self.root)
        self.dest, self.rows, self.batch_id = d, [], identity
        dropped = []
        if previous is not None:
            # Unconfirmed copies lived in the old batch. Copy them from Cat
            # again rather than look for them in the new folder forever.
            dropped, self.status['unconfirmed'] = self.status['unconfirmed'], []
        self.publish(force=True, dest=str(d))
        self.note(event='archive_dir', dest=str(d))
        if previous is not None:
            self.note(event='archive_dir_recreated', previous=str(previous), dest=str(d),
                      dropped_unconfirmed=dropped)
        return d

    def diagnostic_token(self, entry, files):
        # Include the peer, review and Cat file identities. A reused id or a
        # later review is a different recording for copy-only purposes.
        source = [self.status.get('peer'), entry, files]
        return 'aborted:' + hashlib.sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()

    def diagnostic_saved(self, entry, files):
        token = self.diagnostic_token(entry, files)
        name = self.copied.get(token)
        if not isinstance(name, str) or not re.fullmatch(r'episode_\d+-[a-z0-9_]+', name):
            return False
        folder = self.root / 'diagnostics' / name
        try:
            # Recheck persisted evidence on startup and after a local change.
            # Never reread the video on every snapshot while collecting.
            stamps = []
            for rel in sorted([*files, 'receipt.json']):
                path = folder / rel
                if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
                    return False
                s = path.stat()
                if rel in files and s.st_size != files[rel][2]:
                    return False
                stamps.append((s.st_dev, s.st_ino, s.st_size, s.st_ctime_ns, s.st_mtime_ns))
            if self.diagnostic_stamps.get(token) != stamps:
                from video_archive import digest
                receipt = json.loads((folder / 'receipt.json').read_text())
                if (receipt['token'] != token or receipt['files'] != files
                        or any(digest(folder / rel) != receipt['sha256'][rel] for rel in files)):
                    return False
                self.diagnostic_stamps[token] = stamps
            return True
        except (OSError, KeyError, ValueError, TypeError):
            return False

    def preserve_diagnostic(self, entry, files, sums):
        # fetch() already fsynced and verified every size and SHA-256.
        # Keep the same inodes outside all live batches, training manifests
        # and compression queues. Never send a deletion request for an abort.
        root = self.root / 'diagnostics'
        root.mkdir(mode=0o700, exist_ok=True)
        if root.is_symlink():
            raise ValueError('诊断目录不能是符号链接')
        token = self.diagnostic_token(entry, files)
        folder = Path(tempfile.mkdtemp(dir=root, prefix='episode_%06d-' % entry['id']))
        for rel in sums:
            target = folder / rel
            target.parent.mkdir(exist_ok=True)
            (self.dest / rel).rename(target)
        for parent in {(folder / rel).parent for rel in sums}:
            fsync_dir(parent)
        write_json(folder / 'receipt.json', dict(token=token, peer=self.status.get('peer'),
                   entry=entry, files=files, sha256=sums, diagnostic_only=True, time=now_iso()))
        fsync_dir(folder)
        fsync_dir(root)
        copied = dict(self.copied, **{token: folder.name})
        write_json(self.copied_path, copied)
        fsync_dir(self.root)
        self.copied = copied
        self.status['copied_only'] += 1
        self.publish(force=True, diagnostic_ids=sorted(set(self.status['diagnostic_ids']) | {entry['id']}))
        self.note(event='diagnostic_only', id=entry['id'], status=entry['status'],
                  files=sorted(sums), dest=str(folder), source_retained=True)

    def eligible(self, snap):
        work, backlog = [], 0
        diagnostics = []
        for key, files in sorted(snap['groups'].items(), key=lambda kv: int(kv[0])):
            # Never trust a path from the other side with a local open()/unlink().
            if any(not REL.fullmatch(rel) for rel in files):
                self.note(event='bad_path', id=key, files=sorted(files))
                continue
            entry = snap['entries'].get(key)
            if not entry or entry.get('file') not in files or any('.partial.' in k for k in files):
                continue
            if (str(entry.get('id')) != key or sum(k.endswith('.hdf5') for k in files) != 1
                    or not entry['file'].endswith('.hdf5')):
                self.note(event='conflict', id=key, files=sorted(files))
                continue
            status = entry.get('status')
            move = status in FINAL
            copy_only = status == 'pending' and '.aborted.' in entry.get('file', '')
            if copy_only:
                token = json.dumps(files, sort_keys=True)
                if self.copied.get(key) == token:
                    continue
            if not (move or copy_only):
                continue
            if status != 'accepted' and self.diagnostic_saved(entry, files):
                diagnostics.append(entry['id'])
                continue
            backlog += sum(s[2] for s in files.values())
            work.append((key, entry, files, move))
        self.status['diagnostic_ids'] = diagnostics
        return work, backlog

    @contextlib.contextmanager
    def pacing(self):
        if self.guard is None:
            yield
            return
        self.guard.sending = True
        try:
            yield
        finally:
            self.guard.sending = False

    def wait_recording(self, remote):
        """Following now overlaps moving, so keep eMMC deletes out of a running recording."""
        while (self.guard is not None and follow_gate.active()
               and remote.rpc(op='recording').get('recording')):
            if stop:
                raise KeyboardInterrupt
            self.publish(state='paused_recording', recording=True)
            time.sleep(.5)

    def fetch(self, remote, rel, s, expected=None):
        if self.dest is None:
            self.ensure_dest()
        self.require_batch()
        target = self.dest / rel
        tmp = target.with_name(target.name + '.copying')
        h, got = hashlib.sha256(), 0
        t0, base = time.monotonic(), 0          # speed shown since the last pause
        # Even a retry needs a fresh Cat digest from this SSH session. Stream
        # those bytes through the hash without overwriting an existing copy.
        rate, rate_rec = transfer_rates(self.o, remote.peer)
        with self.pacing(), (tmp.open('xb') if expected is None else contextlib.nullcontext()) as f:
            remote.call(op='send', rel=rel, sig=s, rate=rate * 1e6,
                        rate_recording=rate_rec * 1e6, quiet_s=self.o.quiet_s)
            while True:
                head = remote.read()
                kind = head.get('t')
                # Optional on both 'd' and 'pause' for older Cat compatibility.
                if 'free' in head:
                    self.publish(cat_free=head['free'])
                if kind == 'd':
                    n = head['n']
                    if not 0 < n <= 4 << 20:
                        raise ValueError('LubanCat 归档端给了异常的块长度 %r' % (n,))
                    block = remote.read_exact(n)
                    h.update(block)
                    if f is not None:
                        f.write(block)
                    got += n
                    self.publish(state='transferring', recording=False,
                                 current=dict(rel=rel, done=got, size=s[2],
                                              mb_s=round((got - base) / 1e6 / max(time.monotonic() - t0, 1e-3), 1)))
                elif kind == 'pause':
                    self.publish(state='paused_recording' if head.get('recording') else
                                 'paused_follow' if head.get('following') else 'paused_quiet',
                                 recording=bool(head.get('recording')))
                    t0, base = time.monotonic(), got
                elif kind == 'end':
                    break
                elif kind == 'error':
                    raise RemoteError(head)
                else:
                    raise RuntimeError('unexpected reply %r' % head)
                if stop:
                    raise KeyboardInterrupt
            if f is not None:
                f.flush()
                os.fsync(f.fileno())
        if got != s[2] or head['size'] != s[2]:
            raise RuntimeError('大小不符 %s: %d/%d' % (rel, got, s[2]))
        if h.hexdigest() != head['sha']:
            raise RuntimeError('SHA-256 不一致（传输）: ' + rel)
        h2 = hashlib.sha256()
        with (tmp if expected is None else target).open('rb') as f:
            while block := f.read(4 << 20):
                h2.update(block)
        if expected is not None:
            if h2.hexdigest() != expected or head['sha'] != expected:
                raise RemoteError(dict(error='同名文件 SHA-256 冲突，两端保留：' + rel))
            return expected
        if h2.hexdigest() != head['sha']:
            raise RuntimeError('SHA-256 不一致（ARM 落盘）: ' + rel)
        self.require_batch()
        os.utime(tmp, ns=(s[3], s[3]))
        # Atomic no-clobber publish, including a concurrent local creator.
        os.link(tmp, target)
        tmp.unlink()
        fsync_dir(target.parent)
        self.status['bytes'] += got
        return head['sha']

    def verify_video(self, entry, files):
        """Inspect the local copy in the video venv, outside the UI and SSH processes."""
        path = self.dest / entry['file']
        frames = entry.get('frames', 0)
        cmd = [str(VIDEO_PYTHON), '-B', str(VIDEO_SCRIPT), '--verify-cat', str(path),
               str(entry['id']), str(frames), entry['status']]
        if 'raw/episode_%06d.aborted.status.json' % entry['id'] in files:
            cmd.append('--abort-report')
        self.publish(force=True, state='verifying', current=None, verifying_id=entry['id'])
        # Allow long episodes time to decode, but never block the rest of the queue forever.
        deadline = time.monotonic() + 120 + min(max(int(frames), 0) / 15, 7200)
        before = path.stat()
        with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True,
                              env=dict(os.environ, OPENBLAS_NUM_THREADS='1',
                                       OMP_NUM_THREADS='1', MKL_NUM_THREADS='1')) as proc:
            try:
                while True:
                    if stop:
                        raise KeyboardInterrupt
                    if time.monotonic() > deadline:
                        raise TimeoutError('视频校验超时')
                    try:
                        out, err = proc.communicate(timeout=2)
                        break
                    except subprocess.TimeoutExpired:
                        self.publish()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        if proc.returncode or out.strip() not in (b'legacy', b'cat_hevc', b'cat_aborted'):
            detail = err.decode(errors='replace').strip().splitlines()
            raise ValueError(detail[-1][:250] if detail else '视频校验进程异常退出')
        after = path.stat()
        if (not os.path.samestat(before, after) or before.st_size != after.st_size
                or before.st_ctime_ns != after.st_ctime_ns or before.st_mtime_ns != after.st_mtime_ns):
            raise ValueError('校验期间文件变动')
        return out.strip().decode('ascii')

    def retry_copy(self, entry, files, move):
        """Only a complete, previously recorded copy can be reused. Never adopt a stray file."""
        folder = self.ensure_dest()
        idx = entry['id']
        previous = next((r for r in self.rows if r['id'] == idx), None)
        if idx not in self.status['unconfirmed']:
            if previous or any(os.path.lexists(folder / rel) for rel in files):
                raise RemoteError(dict(error='归档已有同名记录，两端保留'))
            return {}, {}
        if not move or (previous is not None and previous != entry):
            raise RemoteError(dict(error='待确认条目的审核信息已变更，两端保留'))
        try:
            catalog = json.loads((folder / 'SHA256.json').read_text())
            prefix = tuple('%s/episode_%06d.' % (sub, idx) for sub in FOLDERS)
            sums = {k: v for k, v in catalog.items() if k.startswith(prefix)}
            if set(sums) != set(files) or not all(re.fullmatch('[0-9a-f]{64}', v) for v in sums.values()):
                raise ValueError('归档文件清单与源文件不一致')
            stamps = self.copy_stamps(files)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise RemoteError(dict(error='原副本无法复核，两端保留：%s' % exc)) from exc
        return sums, stamps

    def copy_stamps(self, files):
        stamps = {}
        for rel, sig in files.items():
            path = self.dest / rel
            if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
                raise ValueError('invalid archive file: ' + rel)
            st = path.stat()
            if st.st_size != sig[2]:
                raise ValueError('archive size mismatch: ' + rel)
            stamps[rel] = st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns, st.st_mtime_ns
        return stamps

    def move_episode(self, remote, key, entry, files, move):
        existing, stamps = self.retry_copy(entry, files, move)
        sums = {}
        cat_hevc = False
        try:
            for rel, s in sorted(files.items()):
                try:
                    sums[rel] = self.fetch(remote, rel, s, existing.get(rel))
                except FileExistsError as exc:
                    raise RemoteError(dict(error='同名文件冲突，两端保留：' + rel)) from exc
            self.require_batch()
            if not existing:
                stamps = self.copy_stamps(files)
            if move or entry['status'] == 'pending':
                # Never infer the codec from the current camera setting. Old JPEG
                # backlog and new hardware video may be present in the same batch.
                try:
                    kind = self.verify_video(entry, files)
                    self.verify_errors.pop(key, None)
                    if kind == 'cat_aborted':
                        if existing:
                            raise ValueError('原副本被识别为中止录像，保留原位')
                        self.preserve_diagnostic(entry, files, sums)
                        return
                    cat_hevc = kind == 'cat_hevc'
                except Exception as exc:
                    self.require_batch()  # lost destination, not a broken recording
                    reason = '%s: %s' % (type(exc).__name__, exc)
                    self.verify_errors[key] = reason
                    self.note(event='video_verify_failed', id=entry['id'], error=reason)
                    raise RemoteError(dict(error='视频校验失败，Cat 原件保留：' + reason)) from exc
                finally:
                    self.publish(force=True, verifying_id=None, state='transferring',
                                 video_verify_errors=self.verify_errors.copy())
            if existing:
                try:
                    if self.copy_stamps(files) != stamps:
                        raise ValueError('校验期间文件变动')
                except (OSError, ValueError) as exc:
                    raise RemoteError(dict(error='原副本已变更，两端保留：%s' % exc)) from exc
            self.wait_recording(remote)
            self.require_batch()
            self.record(entry, sums)
        except BaseException:
            if not existing:
                self.rollback(entry, sums)
            raise
        # Never roll back files replaced by an external process after commit.
        # Keep Cat originals if a cleanup raced the local manifest write.
        self.require_batch()
        if self.copy_stamps(files) != stamps:
            raise RemoteError(dict(error='归档副本已变动，取消源文件删除'))
        if move:
            rep = self.delete(remote, entry, files, sums)
            if rep is None:                 # delete outcome unknown; copy kept, warned, skip
                return
            self.retry_after.pop(key, None)
            if existing:
                pending = self.status['unconfirmed']
                pending.remove(entry['id'])
                self.status['warning'] = '其余条目仍需核对，详见 log.jsonl' if pending else None
                self.note(event='delete_recovered', id=entry['id'], files=sorted(files))
            self.status['moved'] += 1
            if cat_hevc:
                self.status['cat_hevc_verified'] += 1
            st = entry['status']
            self.status['by_status'][st] = self.status['by_status'].get(st, 0) + 1
            self.publish(force=True, cat_free=rep.get('free'))
            # Only queue confirmed moves. Never change the original digest
            # used by the Cat delete protocol or roll back after its ACK.
            if not cat_hevc and getattr(self.o, 'compress_hevc', False) is True:
                try:
                    from video_archive import enqueue
                    enqueue(self.dest, entry, sums[entry['file']])
                except Exception as exc:
                    self.note(event='compression_enqueue_error', id=entry['id'], error=str(exc))
                    self.publish(force=True, compression_error='原件已保留，H.265 入队失败：' + str(exc))
        else:
            self.copied[key] = json.dumps(files, sort_keys=True)
            write_json(self.copied_path, self.copied)
            self.status['copied_only'] += 1
        self.note(event='moved' if move else 'copied_only', id=entry['id'], status=entry['status'],
                  cat_hevc=cat_hevc,
                  bytes=sum(s[2] for s in files.values()), files=sorted(files), dest=str(self.dest))

    def delete(self, remote, entry, files, sums):
        """Ask LubanCat to delete the sources. KEEP our copy unless it says it deleted nothing.

        A refusal carries phase='precheck' and is the only case where the sources are
        provably untouched. Anything else - a half-done unlink, a dropped link, a reply we
        never saw - must leave the ARM copy in place: a duplicate is recoverable, a file
        deleted on both sides is not.
        """
        try:
            rep = remote.rpc(op='delete', entry=entry, files=files, sha=sums)
        except RemoteError as error:
            if error.args[0].get('phase') == 'precheck':
                if entry['id'] not in self.status['unconfirmed']:
                    self.rollback(entry, sums)
                raise
            self.keep_unverified(entry, files, error.args[0].get('error'))
            return None                     # connection is fine; just leave this episode
        except BaseException as error:
            self.keep_unverified(entry, files, '%s: %s' % (type(error).__name__, error))
            raise
        removed = rep.get('removed') if isinstance(rep, dict) else None
        if (not isinstance(rep, dict) or rep.get('t') != 'deleted'
                or type(rep.get('id')) is not int or rep['id'] != entry['id']
                or rep.get('incomplete') or rep.get('error') or not isinstance(removed, list)
                or not all(isinstance(name, str) for name in removed)
                or sorted(removed) != sorted(files)):
            reason = (rep.get('error') if isinstance(rep, dict) else None) or '删除确认与文件清单不符'
            self.keep_unverified(entry, files, reason, removed=removed)
            return None
        return rep

    def keep_unverified(self, entry, files, reason, removed=None):
        """The delete outcome is unknown: keep the ARM copy and say so, stickily."""
        self.retry_after[str(entry['id'])] = time.monotonic() + 300
        self.note(event='delete_unconfirmed', id=entry['id'], reason=reason, removed=removed,
                  kept=str(self.dest), files=sorted(files))
        warning = '第 %d 条已存到 ARM，但 LubanCat 删除结果未知（%s）；ARM 副本已保留，请人工核对' % (
            entry['id'], reason)
        # Only a complete, reverified delete ACK for this episode can clear it.
        if entry['id'] not in self.status['unconfirmed']:
            self.status['unconfirmed'].append(entry['id'])
        self.publish(force=True, warning=warning)

    def record(self, entry, sums):
        self.rows = [r for r in self.rows if r['id'] != entry['id']] + [entry]
        self.write_meta(updates=sums)

    def rollback(self, entry, sums):
        if not self.same_batch():
            return
        for rel in sums:
            target = self.dest / rel
            if target.exists():
                self.status['bytes'] -= target.stat().st_size
                target.unlink()
        self.rows = [r for r in self.rows if r['id'] != entry['id']]
        for leftover in self.dest.glob('*/episode_%06d.*.copying' % entry['id']):
            leftover.unlink()
        self.write_meta(remove=sums)

    def write_meta(self, updates=None, remove=()):
        with batch_lock(self.dest):
            path = self.dest / 'SHA256.json'
            sums = json.loads(path.read_text()) if path.exists() else {}
            for rel in remove:
                sums.pop(rel, None)
            sums.update(updates or {})
            write_json(path, sums)
            write_json(self.dest / 'manifest.json',
                       dict(next_id=max((r['id'] for r in self.rows), default=0) + 1,
                            episodes=self.rows, live_archive=True))
            fsync_dir(self.dest)

    def maintain_compressor(self):
        if getattr(self.o, 'compress_hevc', False) is not True:
            return
        now = time.monotonic()
        if self.compressor is not None and self.compressor.poll() is None:
            return
        if self.compressor is not None and self.compressor.returncode:
            self.status['worker_error'] = 'H.265 进程异常退出，原件保留，等待重试'
        if now < self.next_compressor:
            return
        self.next_compressor = now + 30
        try:
            with (STATE / 'hevc-worker.log').open('a') as log:
                self.compressor = subprocess.Popen(
                    [str(VIDEO_PYTHON), '-Bu', str(VIDEO_SCRIPT), '--root', str(self.root),
                     '--state-dir', str(STATE), '--parent-pid', str(os.getpid())],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                    env=dict(os.environ, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1'))
            self.status.pop('worker_error', None)
        except OSError as exc:
            self.note(event='compression_start_error', error=str(exc))
            self.publish(force=True, worker_error='H.265 后台进程启动失败：' + str(exc))

    def run(self):
        remote = None
        self.resume_unconfirmed(mounted_peer())
        backoff = 1
        result = 0
        while not stop:
            try:
                following = follow_gate.active()
                if following and not (self.guard is not None and self.guard.rate > 0):
                    self.publish(state='paused_follow',current=None)
                    time.sleep(.25)
                    continue
                if not following:
                    self.follow_queue = []
                    self.maintain_compressor()
                peer = mounted_peer()
                if remote is not None and peer != self.status.get('peer'):
                    remote.close()
                    remote = self.guard = None
                if remote is None:
                    if peer not in LOCAL_FOR_PEER:
                        self.publish(force=True, state='waiting_storage', error='LubanCat 数据目录未挂载')
                        time.sleep(3)
                        continue
                    remote = Remote(peer)
                    self.note(event='connected', peer=peer, lowered=remote.hello.get('lowered'))
                    self.guard = None
                    if remote.hello.get('follow_pace') == 1:    # an older LubanCat stays paused
                        warning = remote.watch_follow(follow_rate(self.o, peer))
                        self.guard = remote.guard
                        if warning:
                            self.note(event='follow_pace_unavailable', error=warning)
                    self.publish(force=True, error=None, peer=peer)
                    backoff = 1
                if following and remote.rpc(op='recording').get('recording'):
                    self.publish(state='paused_recording', recording=True, current=None)
                    time.sleep(.5)
                    continue
                if following and self.follow_queue:
                    # Reuse the last listing: a long backlog's index is a burst of its own.
                    # The LubanCat rechecks each file and entry before sending and deleting.
                    pending = self.follow_queue
                    backlog = sum(s[2] for job in pending for s in job[2].values())
                    snap = dict(free=self.status['cat_free'], total=self.status['cat_total'], recording=False)
                else:
                    snap = remote.rpc(op='snapshot')
                    pending, backlog = self.eligible(snap)
                # Backoff affects scheduling only. A failed video still occupies
                # space on Cat and must never be reported as a drained queue.
                now = time.monotonic()
                work = next((job for job in pending if now >= self.retry_after.get(job[0], 0)), None)
                self.publish(force=True, error=None, cat_free=snap['free'], cat_total=snap['total'],
                             recording=snap['recording'], backlog_episodes=len(pending), backlog_bytes=backlog,
                             current=None, state='paused_recording' if snap['recording'] and work and self.o.rate_recording_mb_s <= 0
                             else ('waiting' if not work else 'transferring'))
                if not work:
                    if self.o.once or (self.o.drain_when_parent_gone and self.parent_gone()):
                        if pending:
                            result = 1
                            self.note(event='incomplete_exit', pending=[job[0] for job in pending])
                            self.publish(force=True, error='仍有 %d 条归档暂缓，下次启动时重试' % len(pending))
                        else:
                            self.note(event='drained_exit')
                        break
                    time.sleep(self.o.poll_s)
                    continue
                key, entry, files, move = work
                self.follow_queue = [job for job in pending if job is not work] if following else []
                try:
                    self.move_episode(remote, key, entry, files, move)
                except RemoteError as e:
                    # e.g. the operator re-reviewed it or the file changed: retry with a new snapshot
                    self.retry_after[key] = time.monotonic() + 30
                    self.note(event='skip', id=entry['id'], reason=e.args[0])
                    self.publish(force=True, error='第 %s 条暂缓：%s' % (key, e.args[0].get('error')))
            except KeyboardInterrupt:
                break
            except MountChanged:
                # move_episode has already rolled back an incomplete local
                # copy, or preserved a verified one if a delete was in flight.
                if remote:
                    remote.close()
                remote = self.guard = None
                self.publish(force=True, state='waiting_storage', error=None, current=None)
            except Exception as e:
                self.note(event='error', error='%s: %s' % (type(e).__name__, e))
                self.publish(force=True, state='error', error=str(e), current=None)
                if remote:
                    remote.close()
                remote = self.guard = None
                time.sleep(min(backoff, 30))
                backoff *= 2
        if remote:
            remote.close()
        for leftover in (self.dest.rglob('*.copying') if self.same_batch() else ()):
            leftover.unlink()
        self.publish(force=True, state='stopped', current=None)
        return result

    def parent_gone(self):
        pid = self.o.parent_pid
        if not pid:
            return False
        try:
            os.kill(pid, 0)
            return False
        except ProcessLookupError:
            return True


def main():
    global STATE, KEY
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--settings', type=Path, help='live_archive.json in the app directory '
                    '(a collector config.json with a "live_archive" section also works)')
    ap.add_argument('--rate-mb-s', type=float)
    ap.add_argument('--rate-recording-mb-s', type=float, help='0 = pause while recording (default)')
    ap.add_argument('--rate-follow-mb-s', type=float, help='0 = pause while following (default)')
    ap.add_argument('--quiet-s', type=float)
    ap.add_argument('--poll-s', type=float)
    ap.add_argument('--archive-root')
    ap.add_argument('--key', type=Path, default=KEY, help=argparse.SUPPRESS)
    ap.add_argument('--state-dir', type=Path, default=STATE, help=argparse.SUPPRESS)
    ap.add_argument('--once', action='store_true', help='exit as soon as nothing is left to move')
    ap.add_argument('--parent-pid', type=int, help='collector pid; after it exits, finish the backlog then exit')
    o = ap.parse_args()
    cfg = dict(DEFAULTS)
    # Upgrades preserve existing per-app JSON. Enable the new default only
    # for the door app. A stored explicit false still opts out.
    cfg['compress_hevc'] = bool(o.settings and o.settings.parent.name == 'piper_teleop_cat_door')
    if o.settings and o.settings.exists():
        loaded = json.loads(o.settings.read_text())
        cfg.update(loaded.get('live_archive', loaded))
    for k in DEFAULTS:
        if getattr(o, k) is not None:
            cfg[k] = getattr(o, k)
    for k, v in cfg.items():
        setattr(o, k, v)
    o.drain_when_parent_gone = bool(o.parent_pid)
    STATE, KEY = o.state_dir, o.key
    STATE.mkdir(parents=True, exist_ok=True)
    lock = (STATE / 'lock').open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('live archive already running', file=sys.stderr)
        return 3                      # the UI waits for the owner to release the lock
    if not KEY.exists() or not KNOWN.exists():
        write_json(STATE / 'status.json', dict(state='not_installed', updated=time.time(), pid=os.getpid(),
                                               error='未安装归档钥匙（见 README 边录边传）'))
        return 1
    lower_self()

    def on_signal(*_):
        global stop
        stop = True
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    return Archiver(o).run()


if __name__ == '__main__':
    sys.exit(main())
