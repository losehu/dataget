"""Fail closed if the wired LubanCat disk is absent; never fall back to ARM disk."""
from pathlib import Path
import re
from transport_profiles import storage_source

MOUNT = '/mnt/piper_cat'
SOURCE = 'cat@192.168.1.3:/home/cat/Piper网线遥操数据'


def unescape(value):
    return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value)


def require_nvidia_path(path, mountinfo='/proc/self/mountinfo'):
    path=Path(path).absolute()
    if not path.is_relative_to(MOUNT):
        return
    for line in Path(mountinfo).read_text().splitlines():
        fields=line.split()
        split=fields.index('-')
        if unescape(fields[4])==MOUNT:
            if fields[split+1]=='fuse.sshfs' and unescape(fields[split+2])==storage_source():
                return
            break
    raise RuntimeError('LubanCat 保存目录未通过所选连接挂载，已禁止写入。请检查连接和 piper-nvidia-storage 服务。')


LOCAL = Path('/home/cat/Piper网线遥操数据')
LOCAL_FOLDERS = ('raw', 'discarded')


def ensure_local_storage(base=LOCAL):
    """Recreate a deleted data folder (plain directory on the eMMC root).

    Only the data folder and its fixed subfolders are created, never its parent.
    A file or dangling symlink in the way still fails instead of being replaced.
    """
    created = []
    for folder in (base, *(base / name for name in LOCAL_FOLDERS)):
        if folder.is_dir():
            continue
        try:
            folder.mkdir(mode=0o700, exist_ok=True)
        except OSError as error:
            raise RuntimeError('LubanCat 本地保存目录不存在且无法自动创建：%s（%s）' % (folder, error)) from error
        created.append(folder)
    if created:
        print('LubanCat 保存目录不存在，已自动创建：', ', '.join(map(str, created)), flush=True)
    return created


def require_storage(cfg):
    if cfg.get('storage_host')=='local_nvidia':
        ensure_local_storage()
        if not Path(cfg['data_root']).resolve().is_relative_to(LOCAL.resolve()):
            raise RuntimeError('LubanCat 本地保存目录不符，已禁止写入')
        return
    if cfg.get('storage_host')=='nvidia':
        if not Path(cfg['data_root']).absolute().is_relative_to(MOUNT):
            raise RuntimeError('保存位置必须在 LubanCat 挂载目录内')
        require_nvidia_path(cfg['data_root'])
