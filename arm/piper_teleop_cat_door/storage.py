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
    mounts = []
    for line in Path(mountinfo).read_text().splitlines():
        fields=line.split()
        split=fields.index('-')
        if unescape(fields[4])==MOUNT:
            mounts.append((fields[split+1], unescape(fields[split+2])))
    if len(mounts)>1:
        raise RuntimeError('LubanCat 保存目录存在叠加挂载，禁止写入，请检查 piper-cat-storage 服务。')
    if mounts == [('fuse.sshfs', storage_source())]:
        return
    raise RuntimeError('LubanCat 保存目录未通过所选连接挂载，已禁止写入。请检查连接和 piper-cat-storage 服务。')


def require_storage(cfg):
    if cfg.get('storage_host')=='local_nvidia':
        base=Path('/home/cat/Piper网线遥操数据')
        if not base.is_dir() or not Path(cfg['data_root']).resolve().is_relative_to(base.resolve()):
            raise RuntimeError('LubanCat 本地保存目录不符，已禁止写入')
        return
    if cfg.get('storage_host')=='nvidia':
        if not Path(cfg['data_root']).absolute().is_relative_to(MOUNT):
            raise RuntimeError('保存位置必须在 LubanCat 挂载目录内')
        require_nvidia_path(cfg['data_root'])
