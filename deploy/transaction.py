"""Persistent, per-machine undo log. No recursive replacement of application directories."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

STATE = Path('/var/lib/piper-deploy')
ID = re.compile(r'[0-9]{8}-[0-9]{6}-[a-f0-9]{8}')


def data(value):
    if isinstance(value, Path):
        return value.read_bytes()
    if isinstance(value, bytes):
        return value
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + '\n'
    return value.encode()


def atomic(path, payload, mode=0o600, owner=None):
    path = Path(path)
    with tempfile.NamedTemporaryFile(prefix='.piper-', dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data(payload))
            f.flush()
            if owner:
                os.fchown(f.fileno(), *owner)
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
            os.replace(tmp, path)
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)


def sha(payload):
    return hashlib.sha256(payload).hexdigest()


class Journal:
    def __init__(self, tag, root=STATE, *, create=False):
        if not ID.fullmatch(tag):
            raise ValueError('无效的安装批次')
        self.root = Path(root)
        self.folder = self.root / tag
        self.file = self.folder / 'journal.json'
        self.tag = tag
        if self.file.is_file():
            self.meta = json.loads(self.file.read_bytes())
        elif create:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.folder.mkdir(mode=0o700)
            self.meta = dict(status='preparing', files={}, services={}, network={})
            self.save()
        else:
            raise RuntimeError('本机没有该批次的备份')

    def save(self):
        atomic(self.file, self.meta)

    def record(self, path):
        p = Path(path)
        if not p.is_absolute() or '..' in p.parts or p.is_symlink() or p.parent.resolve() != p.parent:
            raise ValueError('目标必须是实际路径，不能经过符号链接 ' + str(p))
        entries = self.meta['files']
        if str(p) not in entries:
            item = {'backup': None}
            if p.exists():
                st = p.stat()
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError('拒绝覆盖非普通文件 ' + str(p))
                name = '%06d' % len(entries)
                original = p.read_bytes()
                atomic(self.folder / name, original)
                item.update(backup=name, uid=st.st_uid, gid=st.st_gid,
                            mode=stat.S_IMODE(st.st_mode), digest=sha(original))
            entries[str(p)] = item
            self.save()
        return entries[str(p)]

    def write(self, path, payload, mode=0o644, owner=None):
        p = Path(path)
        item = self.record(p)
        missing = []
        parent = p.parent
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        for directory in reversed(missing):
            directory.mkdir(mode=0o755)
            if owner:
                os.chown(directory, *owner)
        payload = data(payload)
        if p.exists() and p.read_bytes() == payload and stat.S_IMODE(p.stat().st_mode) == mode:
            if not owner or (p.stat().st_uid, p.stat().st_gid) == owner:
                return
        # An interrupted second write (relay, then storage/archive keys) may
        # leave either version on disk. Keep the last committed hash until rename.
        item['pending'] = sha(payload)
        self.save()
        atomic(p, payload, mode, owner)
        item['installed'] = item.pop('pending')
        self.save()

    def precheck(self):
        # Do not overwrite files added by another process (especially SSH keys).
        for path, item in self.meta['files'].items():
            if not any(k in item for k in ('installed', 'pending', 'generated')):
                continue
            p = Path(path)
            if p.is_symlink() or p.parent.resolve() != p.parent:
                raise RuntimeError('回退路径已变化 ' + path)
            if item['backup'] and sha((self.folder / item['backup']).read_bytes()) != item['digest']:
                raise RuntimeError('备份校验失败 ' + path)
            if not p.exists() and item.get('backup') and p.name == 'authorized_keys':
                raise RuntimeError('授权文件已被移除，未恢复旧授权 ' + path)
            if (p.exists() and p.name == 'authorized_keys'
                    and sha(p.read_bytes()) not in (item.get('installed'), item.get('pending'), item.get('digest'))):
                raise RuntimeError('授权文件已被其他程序更改，请先核对 ' + path)

    def restore(self, *, defer=()):
        self.precheck()
        for path, item in reversed(list(self.meta['files'].items())):
            if path in defer:
                continue
            if not any(k in item for k in ('installed', 'pending', 'generated')):
                continue
            p = Path(path)
            if item['backup']:
                backup = self.folder / item['backup']
                atomic(p, backup, item['mode'], (item['uid'], item['gid']))
            else:
                p.unlink(missing_ok=True)

    def finish(self, status):
        self.meta['status'] = status
        self.save()


def history(root=STATE):
    return [(p.name, Journal(p.name, root).meta['status']) for p in sorted(Path(root).glob('*'), reverse=True)
            if ID.fullmatch(p.name) and (p / 'journal.json').is_file()]
