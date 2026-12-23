#!/usr/bin/python3 -I
"""LubanCat side of the live archive ("边录边传"). Forced command of the ARM archive key.

ARM's live_archive.py talks to this over one ssh session: JSON request lines on stdin,
JSON reply lines (+ raw data blocks) on stdout. It can only list, read and delete
reviewed episode files under the data directory; nothing else.

Why it looks like this (all measured on this board, see README 边录边传):
  * every byte is read ONCE, with O_DIRECT: no second checksum pass, and no page-cache
    fill that would evict the camera processes' code pages (= simultaneous frame stalls);
  * this process and its sshd parent run SCHED_IDLE + nice 19 + ionice idle on CPU 0-1
    only, away from control (CPU2), dwc3 USB-NIC IRQ (CPU3) and cameras (CPU4-7);
  * it stops sending while an active or unverified *.partial.hdf5 exists and for quiet_s after,
    and it is rate limited otherwise;
  * a file is unlinked only if the manifest entry is unchanged and final, the stat
    signature is unchanged, and the SHA-256 ARM computed equals the one computed here
    while reading it.
"""
import ctypes
import errno
import fcntl
import hashlib
import json
import math
import mmap
import os
from pathlib import Path
import re
import select
import stat
import subprocess
import sys
import time

# The override exists only for the throw-away test key's forced command (README).
ROOT = Path(os.environ.get('PIPER_ARCHIVE_ROOT', '/home/cat/Piper网线遥操数据'))
NETWORK = Path.home() / 'piper_wired_node/network.json'
FOLDERS = ('raw', 'discarded')
WATCH = ('raw', 'diagnostics')          # recorder writes *.partial.hdf5 here
FINAL = ('accepted', 'retained_issues', 'discarded')
NAME = re.compile(r'episode_(\d+)\..+')
CPUS = {0, 1}
CHUNK = 256 * 1024                      # one eMMC request of <=512 KB at a time
WIFI_CHUNK = 32 * 1024
WIFI_RATE = 3_000_000
AP80_RATE = 5_000_000
VERSION = 1
PACE_TTL = .3                           # the ARM renews its follow budget every 0.1 s
FOLLOW_QUIET = 1.                       # after a recording, inside a paced follow session

out = sys.stdout.buffer
requests = None                         # set by main; read by the pacer during a send
hashes = {}                             # (rel, sig) -> sha256 hex computed while sending


def reply(obj):
    out.write(json.dumps(obj, ensure_ascii=False).encode() + b'\n')
    out.flush()


def ioprio_idle(pid):
    # ioprio_set(IOPRIO_WHO_PROCESS, pid, IOPRIO_CLASS_IDLE << 13); aarch64 nr 30, x86_64 251
    nr = {'aarch64': 30, 'x86_64': 251}.get(os.uname().machine)
    if nr is None:
        raise OSError(errno.ENOSYS, 'ioprio_set')
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.syscall(nr, 1, pid, 3 << 13) != 0:
        raise OSError(ctypes.get_errno(), 'ioprio_set')


def lower(pid):
    done = []
    for name, fn in (('cpu', lambda: os.sched_setaffinity(pid, CPUS)),
                     ('idle', lambda: os.sched_setscheduler(pid, os.SCHED_IDLE, os.sched_param(0))),
                     ('nice', lambda: os.setpriority(os.PRIO_PROCESS, pid, 19)),
                     ('ionice', lambda: ioprio_idle(pid))):
        try:
            fn()
            done.append(name)
        except OSError:
            pass
    return done


def lower_session():
    """Lower ourselves and the user-owned sshd/shell processes that carry our bytes."""
    result = {'self': lower(0)}
    pid, uid = os.getppid(), os.getuid()
    for _ in range(3):
        try:
            st = os.stat('/proc/%d' % pid)
            comm = Path('/proc/%d/comm' % pid).read_text().strip()
        except OSError:
            break
        if st.st_uid != uid or comm in ('systemd', 'init'):
            break
        result['%s:%d' % (comm, pid)] = lower(pid)
        if comm == 'sshd':
            break
        pid = int(Path('/proc/%d/stat' % pid).read_text().rsplit(')', 1)[1].split()[1])
    return result


def sig(p):
    s = p.lstat()
    if not stat.S_ISREG(s.st_mode):
        raise ValueError('not a regular file: %s' % p)
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


def safe(rel):
    p = ROOT / rel
    parts = Path(rel).parts
    if len(parts) != 2 or parts[0] not in FOLDERS or not NAME.fullmatch(parts[1]) or p.parent.parent != ROOT:
        raise ValueError('path not allowed: %r' % rel)
    return p


_partials = {}
QUARANTINE_IDLE_S = 30


def _idle_quarantine(path):
    # A lost acknowledgement can leave an explicitly quarantined file forever.
    # Only release the global pause for a known, stable file without a writer.
    # Its own episode stays ineligible for both transfer and deletion.
    match = re.fullmatch(r'episode_(\d+)\.partial\.hdf5', path.name)
    if path.parent != ROOT / 'raw' or not match:
        return False
    current = sig(path)
    now = time.monotonic()
    previous = _partials.get(path)
    if not previous or previous[0] != current:
        _partials[path] = current, now
        return False
    if now - previous[1] < QUARANTINE_IDLE_S:
        return False
    row = manifest().get(int(match[1]), {})
    if (row.get('status') != 'quarantined'
            or row.get('file') not in (None, '', str(path.relative_to(ROOT)))):
        return False
    with path.open('rb') as f:
        fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return sig(path) == current


def recording():
    paths = set()
    for folder in WATCH:
        try:
            with os.scandir(ROOT / folder) as it:
                paths.update(Path(e.path) for e in it if e.name.endswith('.partial.hdf5'))
        except FileNotFoundError:
            pass
    for old in _partials.keys() - paths:
        del _partials[old]
    try:
        return any(not _idle_quarantine(path) for path in paths)
    except (OSError, ValueError):
        return True  # locked, raced with a rename or uncertain state


_catalog_cache = None


def _version(path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


class CatalogChanged(ValueError):
    """The collector published a new index while we read the previous one."""


def manifest():
    """Retry one concurrent publication. Never accept the old, raced snapshot."""
    try:
        return _read_manifest()
    except CatalogChanged:
        return _read_manifest()


def _read_manifest():
    """Same committed view for listing and removal, including in-session journals."""
    global _catalog_cache
    snap, log = ROOT / 'manifest.json', ROOT / 'manifest.jsonl'
    version = (_version(snap), _version(log))
    if _catalog_cache is not None and _catalog_cache[0] == version:
        return _catalog_cache[1]
    data = json.loads(snap.read_bytes()) if version[0] else {'next_id': 1, 'episodes': []}
    entries = {e['id']: e for e in data['episodes']}
    if len(entries) != len(data['episodes']):
        raise ValueError('duplicate episode ID')
    if version[1]:
        # A WiFi journal is a complete catalog. Never prefer a stale journal
        # over newer or conflicting terminal states in a JSON snapshot.
        logged, next_id = {}, 1
        with log.open('rb') as source:
            for line in source:
                if not line.endswith(b'\n'):
                    raise ValueError('incomplete index append')
                if not line.strip():
                    continue
                entry = json.loads(line)
                if '_next_id' in entry:
                    next_id = max(next_id, int(entry['_next_id']))
                else:
                    logged[entry['id']] = entry
        if max(next_id, max(logged, default=0) + 1) < data['next_id']:
            raise ValueError('stale journal')
        for idx, old in entries.items():
            new = logged.get(idx)
            if new != old and (not new or old['status'] not in ('pending', 'writing')
                               or new.get('created') != old.get('created')
                               or (old['status'] == 'pending' and new['status'] == 'writing')):
                raise ValueError('snapshot/journal conflict at episode %d' % idx)
        entries = logged
    if version != (_version(snap), _version(log)):
        raise CatalogChanged('catalog changed during read')
    _catalog_cache = version, entries
    return entries


def groups():
    found = {}
    for folder in FOLDERS:
        try:
            names = sorted(os.listdir(ROOT / folder))
        except FileNotFoundError:
            continue
        for name in names:
            m = NAME.fullmatch(name)
            if not m:
                continue
            try:
                found.setdefault(int(m[1]), {})[folder + '/' + name] = sig(ROOT / folder / name)
            except (FileNotFoundError, ValueError):
                pass
    return found


def free_bytes():
    s = os.statvfs(ROOT)
    return s.f_bavail * s.f_frsize


def op_snapshot(req):
    g = groups()
    entries = manifest()
    return dict(t='snapshot', groups={str(k): v for k, v in g.items()},
                entries={str(k): entries[k] for k in g if k in entries},
                recording=recording(), free=free_bytes(), total=os.statvfs(ROOT).f_blocks * os.statvfs(ROOT).f_frsize)


def wifi_rate():
    """Use the local pairing, never a client flag. Cat's primary profile can stay wired."""
    try:
        cfg = json.loads(NETWORK.read_bytes())
    except (OSError, ValueError, RecursionError):
        return WIFI_RATE
    if (isinstance(cfg, dict) and cfg.get('wifi_ap80') is True
            and isinstance(cfg.get('paired_profiles'), list) and 'wifi' in cfg['paired_profiles']):
        return AP80_RATE
    return WIFI_RATE


LOCK = Path.home()/'.cache'/'piper-follow.lock'

def following():
    try:
        with LOCK.open('r') as stream:
            fcntl.flock(stream,fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False

class Requests:
    """JSON lines from the ARM. `pace` messages are kept apart and never answered."""

    def __init__(self, fd):
        self.fd, self.buf, self.lines, self.eof = fd, b'', [], False
        self.rate, self.stamp = 0., -PACE_TTL

    def poll(self, timeout=0):
        if self.eof or not select.select([self.fd], [], [], timeout)[0]:
            return
        block = os.read(self.fd, 1 << 16)
        self.eof = not block
        *lines, self.buf = (self.buf + block).split(b'\n')
        for line in lines:
            if line.startswith(b'{"op": "pace"'):
                rate = json.loads(line).get('rate')
                valid = type(rate) in (int, float) and math.isfinite(rate) and rate >= 1e5
                self.rate, self.stamp = float(rate) if valid else 0., time.monotonic()
            elif line.strip():
                self.lines.append(line)

    def __iter__(self):
        while True:
            while self.lines:
                yield self.lines.pop(0)
            if self.eof:
                return
            self.poll(None)

    def pace(self):
        self.poll()
        return self.rate if time.monotonic() - self.stamp < PACE_TTL else 0.


class Pacer:
    """Byte budget at `rate` B/s, held while recording and for quiet_s afterwards."""

    def __init__(self, req):
        self.rate = max(float(req.get('rate', 20e6)), 1e5)   # 0 is not "stop": use rate_recording
        self.rate_rec = float(req.get('rate_recording', 0))
        # Match the actual forced-command SSH connection, independent of
        # the requested rate. Keep pauses and any lower user limits.
        self.wifi = os.environ.get('SSH_CONNECTION', '').split()[::2] == ['192.168.57.1', '192.168.57.2']
        if self.wifi:
            if not math.isfinite(self.rate) or not math.isfinite(self.rate_rec):
                raise ValueError('Invalid transfer rate')
            self.rate = min(self.rate, wifi_rate())
            self.rate_rec = min(self.rate_rec, WIFI_RATE)
        self.quiet = float(req.get('quiet_s', 5))
        self.quiet_until = self.follow_quiet_until = 0.0
        self.used = self.rate
        self.t0, self.sent = time.monotonic(), 0
        self.next_check = self.next_space = 0.0
        self.rec = False

    def space(self):
        # Progress heartbeats continue during long recordings. Sample the
        # filesystem itself instead of repeatedly publishing an old snapshot.
        now = time.monotonic()
        if now < self.next_space:
            return {}
        self.next_space = now + 2
        return {'free': free_bytes()}

    def before(self, n):
        while True:
            now = time.monotonic()
            if now >= self.next_check:
                self.next_check = now + 0.1
                rec = recording()
                if rec:
                    self.quiet_until = now + self.quiet
                    self.follow_quiet_until = now + min(self.quiet, FOLLOW_QUIET)
                if rec != self.rec:
                    self.rec = rec
                    self.t0, self.sent = now, 0
            follow = following()
            budget = 0.
            if follow:
                # Only with a fresh budget from an ARM that watches the control link.
                self.quiet_until = now + self.quiet
                budget = min(self.rate, requests.pace() if requests is not None else 0.)
                if self.wifi:
                    budget = min(budget, WIFI_RATE)
                paused = self.rec or not budget or now < self.follow_quiet_until
            else:
                paused = (self.rec and self.rate_rec <= 0) or (not self.rec and now < self.quiet_until)
            if paused:
                reply(dict(t='pause', recording=self.rec, following=follow, **self.space()))
                time.sleep(0.1)
                self.t0, self.sent = time.monotonic(), 0
                continue
            rate = budget if follow else self.rate_rec if self.rec else self.rate
            if rate != self.used:
                # Carry over what the old rate had earned: the budget moves every 0.1 s while
                # it climbs, and restarting the wait each time would starve large blocks.
                earned = self.used * (now - self.t0) - self.sent
                self.used, self.t0, self.sent = rate, now - earned / rate, 0
            # Cap the credit a stalled consumer can build up. Without this, a multi-second
            # stall (ARM fsync, TCP) banks hundreds of MB and the next reads run at full
            # eMMC bandwidth - exactly the I/O burst that drops camera frames.
            # Keep at most two wireless blocks of credit, including this one.
            credit = 2 * n / rate if self.wifi else 1.0
            self.t0 = max(self.t0, now - self.sent / rate - credit)
            ahead = (self.sent + n) / rate - (now - self.t0)
            if ahead > 0:
                time.sleep(min(ahead, 0.1))
                continue
            self.sent += n
            return


def op_recording(req):
    return dict(t='recording', recording=recording())


def op_send(req):
    rel = req['rel']
    p = safe(rel)
    before = sig(p)
    if before != req['sig']:
        return dict(t='error', error='changed', rel=rel)
    pacer = Pacer(req)
    h = hashlib.sha256()
    chunk = WIFI_CHUNK if pacer.wifi else CHUNK
    buf = mmap.mmap(-1, chunk)
    view = memoryview(buf)
    direct = True
    try:
        fd = os.open(p, os.O_RDONLY | os.O_DIRECT)
    except OSError:
        fd, direct = os.open(p, os.O_RDONLY), False
    try:
        off = 0
        size = before[2]
        charged = False
        while off < size:
            if not charged:
                pacer.before(min(chunk, size - off))
                charged = True
            try:
                n = os.preadv(fd, [buf], off)
            except OSError as e:
                if not direct or e.errno != errno.EINVAL:
                    raise
                os.close(fd)
                fd, direct = os.open(p, os.O_RDONLY), False
                continue
            charged = False
            if n <= 0:
                break
            n = min(n, size - off)
            if not direct:
                os.posix_fadvise(fd, off, n, os.POSIX_FADV_DONTNEED)
            h.update(view[:n])
            header = dict(t='d', n=n, **pacer.space())
            out.write(json.dumps(header, separators=(',', ':')).encode() + b'\n')
            out.write(view[:n])
            off += n
        out.flush()
    finally:
        os.close(fd)
        view.release()
        buf.close()
    if sig(p) != before or off != before[2]:
        return dict(t='error', error='changed during read', rel=rel)
    digest = h.hexdigest()
    hashes[(rel, tuple(before))] = digest
    return dict(t='end', rel=rel, sha=digest, size=off, direct=direct)


def fsync_dir(d):
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def refuse(**fields):
    """An error raised BEFORE anything was unlinked: the client may safely drop its copy."""
    return dict(t='error', phase='precheck', **fields)


def op_delete(req):
    entry, files, sha = req['entry'], req['files'], req['sha']
    if not isinstance(sha, dict) or not isinstance(files, dict) or not files:
        return refuse(error='bad delete request')
    i = entry['id']
    try:
        live = manifest().get(i)
    except (OSError, ValueError) as exc:
        # This is before the first unlink. The client may retry a fresh snapshot.
        return refuse(error='catalog precheck: %s' % exc, id=i)
    if live != entry or live.get('status') not in FINAL or live.get('file') not in files:
        return refuse(error='manifest entry changed or not final', id=i)
    current = groups().get(i, {})
    if (sum(rel.endswith('.hdf5') for rel in current) != 1
            or not live['file'].endswith('.hdf5') or any('.partial.' in rel for rel in current)):
        return refuse(error='ambiguous or incomplete recording', id=i)
    if set(current) != set(files):
        return refuse(error='episode files changed', id=i)
    for rel, s in files.items():
        safe(rel)
        if current[rel] != s:
            return refuse(error='file changed', rel=rel)
        # Both sides must be a real digest computed while THIS session read the file:
        # `a != b` would also pass when the request simply omits rel and nothing was sent.
        mine = hashes.get((rel, tuple(s)))
        if not mine or mine != sha.get(rel):
            return refuse(error='sha not verified in this session', rel=rel)
    # Past this point files start disappearing. Never report a bare error: the client must
    # be able to tell "nothing was deleted" from "some of it is already gone".
    removed = []
    try:
        for rel in files:
            (ROOT / rel).unlink()
            removed.append(rel)
        for d in {(ROOT / rel).parent for rel in files}:
            fsync_dir(d)
    except Exception as e:
        return dict(t='deleted', id=i, removed=removed, incomplete=True,
                    error='%s: %s' % (type(e).__name__, e), free=free_bytes())
    for rel, s in files.items():
        hashes.pop((rel, tuple(s)), None)
    return dict(t='deleted', id=i, removed=removed, free=free_bytes())


def main():
    global requests
    # A deleted data folder comes back empty instead of failing every session.
    ROOT.mkdir(mode=0o700, exist_ok=True)
    lock = open(ROOT / '.live-archive.lock', 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        reply(dict(t='error', error='another live archive session is running'))
        return
    reply(dict(t='hello', version=VERSION, follow_pace=1, lowered=lower_session(), free=free_bytes()))
    ops = dict(snapshot=op_snapshot, send=op_send, delete=op_delete, recording=op_recording)
    requests = Requests(sys.stdin.fileno())
    for line in requests:
        try:
            req = json.loads(line)
            reply(ops[req['op']](req))
        except (BrokenPipeError, KeyboardInterrupt):
            return
        except Exception as e:     # report, keep the session; ARM decides what to do
            # No phase='precheck': an op_delete that got this far may have unlinked something,
            # so the client must not assume its copy is disposable.
            reply(dict(t='error', error='%s: %s' % (type(e).__name__, e)))


if __name__ == '__main__':
    if os.environ.get('SSH_ORIGINAL_COMMAND') == 'piper-time-sync':
        unit = 'piper-time-sync.service'
        subprocess.run(['sudo', '-n', '/usr/bin/systemctl', 'start', unit], check=True, timeout=14)
        subprocess.run(['/usr/bin/systemctl', 'show', unit, '-p', 'ExecMainStatus', '--value'],
                       check=True, timeout=3)
    else:
        main()
