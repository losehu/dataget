"""Offline UGREEN AIC8800D80 support for the LubanCat 5.10.160 BSP."""
import gzip
import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import stat
import tarfile
import tempfile
import time

from .transaction import atomic

KERNEL = '5.10.160'
SOURCE = Path('/usr/src/ugreen-aic8800d80-1.4.7')
FIRMWARE = Path('/lib/firmware/aic8800D80')
PINS = {
    'driver': (133, '3b910a707b6e5f5ca347d8d9f5fce84b47f0296f51e01dffd35d034cdb0cd166'),
    'firmware': (9, '172831333375e56ab6fa454c3bf29faa04350356093e8479062b50d8957dd5ef'),
}
MAX_BYTES = 64 * 1024**2
ARCHIVE = 'wifi-driver.tar.gz'
MODULES = ('aic_load_fw', 'aic8800_fdrv')
KDIR = Path('/lib/modules') / KERNEL
RULE = Path('/etc/udev/rules.d/74-piper-aic8800.rules')
POWER = Path('/etc/modprobe.d/74-piper-aic8800.conf')
MODE_SWITCH = '/usr/sbin/usb_modeswitch'
RULE_TEXT = ('ACTION=="add", SUBSYSTEM=="block", ENV{DEVTYPE}=="disk", KERNEL=="sd*", '
             'ATTRS{idVendor}=="a69c", ATTRS{idProduct}=="5723", ENV{UDISKS_IGNORE}="1", '
             'RUN+="/usr/sbin/usb_modeswitch -K -Q -v 0xa69c -p 0x5723"\n')
USB = Path('/sys/bus/usb/devices')
BLOCK = Path('/sys/class/block')
NET = Path('/sys/class/net')
MOUNTS = Path('/proc/self/mountinfo')
CD_MOUNT = Path('/media/usb0')
LOADED = Path('/sys/module')
CD, LOADER, RADIO = 'a69c:5723', 'a69c:8d80', '368b:8d85'


def candidates():
    """Only physical USB device entries, excluding interfaces and hubs."""
    found = []
    for path in sorted(USB.glob('*')):
        if not re.fullmatch(r'[0-9]+-[0-9]+(?:\.[0-9]+)*', path.name):
            continue
        try:
            vidpid = ':'.join((path / key).read_text().strip().lower() for key in ('idVendor', 'idProduct'))
        except OSError:
            continue
        if vidpid in (CD, LOADER, RADIO):
            found.append((path, vidpid))
    return found


def available():
    found = candidates()
    return len(found) == 1 and found[0][1] in (CD, LOADER)


def _read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError('无线驱动输入必须是普通文件')
        data = f.read(MAX_BYTES+1)
        if len(data) > MAX_BYTES:
            raise ValueError('无线驱动包过大')
        return data


def _verify(trees):
    for name, (count, digest) in PINS.items():
        h = hashlib.sha256()
        for rel, data in sorted(trees[name].items()):
            h.update(rel.as_posix().encode() + b'\0' + hashlib.sha256(data).digest())
        if len(trees[name]) != count or h.hexdigest() != digest:
            raise ValueError('UGREEN AIC8800D80 1.4.7 文件清单或 SHA256 不符，拒绝安装 '+name)


def prepare(arm_root_path):
    """Package only the two pinned trees. No download, DKMS invocation or device changes."""
    trees = {}
    for name, root in [('driver', SOURCE), ('firmware', FIRMWARE)]:
        if not root.is_dir():
            raise RuntimeError('ARM 未安装已适配的 UGREEN AIC8800D80 1.4.7，缺少 '+str(root))
        trees[name] = {p.relative_to(root): _read(p) for p in root.rglob('*') if p.is_file()}
    _verify(trees)
    compressed = io.BytesIO()
    with tarfile.open(fileobj=compressed, mode='w:gz', format=tarfile.USTAR_FORMAT) as out:
        for name, files in trees.items():
            for path, data in sorted(files.items()):
                info = tarfile.TarInfo(name+'/'+path.as_posix())
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
    target = Path(arm_root_path)/ARCHIVE
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic(target, compressed.getvalue())
    return target


bundle = prepare


def _verified(archive):
    """Validate a bounded in-memory snapshot before using any paths or running tools."""
    with gzip.GzipFile(fileobj=io.BytesIO(_read(archive))) as stream:
        raw = stream.read(MAX_BYTES+1)
    if len(raw) > MAX_BYTES:
        raise ValueError('无线驱动包展开后超过限制')
    trees = {name:{} for name in PINS}
    with tarfile.open(mode='r:', fileobj=io.BytesIO(raw)) as tar:
        for entry in tar:
            root, _, tail = entry.name.partition('/')
            rel = Path(tail)
            if (root not in trees or not rel.parts or rel.is_absolute() or '..' in rel.parts
                    or rel.as_posix() != tail or entry.type != tarfile.REGTYPE
                    or entry.sparse is not None or entry.pax_headers
                    or not 0 <= entry.size <= MAX_BYTES or rel in trees[root]
                    or len(trees[root]) >= PINS[root][0]):
                raise ValueError('无线驱动包中存在非法文件或重复条目')
            with tar.extractfile(entry) as f:
                trees[root][rel] = f.read()
    _verify(trees)
    return trees


def _compat(path, data):
    """Backport the verified 1.4.7 tree only in the private build directory."""
    if path.parent.name == 'aic8800_fdrv' and path.suffix in ('.c', '.h'):
        for old, new in ((b'timer_delete_sync(', b'del_timer_sync('), (b'timer_delete(', b'del_timer('),
                         (b'timer_container_of(', b'from_timer('), (b'in_hardirq()', b'in_irq()')):
            data = data.replace(old, new)
        if path.name == 'rwnx_main.c':
            data = data.replace(b'int radio_idx, ', b'')
        elif path.name == 'rwnx_rx.c':
            for addr in (b'hdr->addr2', b'sta->mac_addr'):
                data = data.replace(addr+b', -1, GFP_ATOMIC', addr+b', GFP_ATOMIC')
        elif path.name == 'rwnx_radar.c':
            data = data.replace(b'struct radar_detector_specs *spc;', b'const struct radar_detector_specs *spc;')
    elif path == Path('aic_load_fw/aicbluetooth.c'):
        data = data.replace(b'u32 crc = ~0UL;', b'u32 crc = ~0U;')
    elif path == Path('aic_load_fw/aic_compat_8800d80.c'):
        data = data.replace(b'static int aicbt_ext_patch_data_load', b'static int __maybe_unused aicbt_ext_patch_data_load')
        data = data.replace(b'struct aicbt_patch_table *head = NULL;', b'struct aicbt_patch_table *head __maybe_unused = NULL;')
        data = data.replace(b'struct aicbt_patch_info_t patch_info = {', b'struct aicbt_patch_info_t patch_info __maybe_unused = {')
    return data


def _check_module(run, name, module):
    version = run('modinfo', '-F', 'vermagic', module)
    if (not version or version.split()[0] != KERNEL or 'aarch64' not in version
            or run('modinfo', '-F', 'name', module) != name):
        raise RuntimeError('无线驱动名称、架构或内核版本不匹配 '+name)


def _build(folder, files, run):
    root = KDIR/'build'
    if (not (root/'Module.symvers').is_file() or not (root/'Makefile').is_file()
            or not (root/'include/generated/utsrelease.h').is_file()
            or '"'+KERNEL+'"' not in (root/'include/generated/utsrelease.h').read_text()):
        raise RuntimeError('LubanCat 缺少匹配的内核头文件或 Module.symvers')
    headers, driver, tools = folder/'headers', folder/'driver', folder/'bin'
    tools.mkdir()
    (tools/'python').symlink_to('/usr/bin/python3')
    env = dict(PATH=str(tools)+':/usr/sbin:/usr/bin:/sbin:/bin', LC_ALL='C')
    shutil.copytree(root, headers, symlinks=True)
    scripts = headers/'scripts'
    # The OEM headers contain x86-64 host tools. Keep the original headers intact.
    for name, sources in [('basic/fixdep', ['basic/fixdep.c']),
                          ('mod/modpost', ['mod/modpost.c','mod/file2alias.c','mod/sumversion.c'])]:
        if (scripts/name).parent.resolve() != (scripts/name).parent:
            raise RuntimeError('内核构建工具目录不能是符号链接')
        (scripts/name).unlink(missing_ok=True)
        run('gcc','-O2','-I',scripts/'mod','-o',scripts/name,*(scripts/s for s in sources),env=env)
    for path, data in files.items():
        dest = driver/path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_compat(path, data))
    run('make', '-C', driver, '-j3', 'KDIR='+str(headers), 'KCFLAGS=-Wno-declaration-after-statement',
        env=env, timeout=900)
    result = {}
    for name in MODULES:
        module = driver/name/(name+'.ko')
        run('strip', '-g', module, env=env)
        _check_module(run, name, module)
        result[name] = _read(module)
    return result


def _mounted_cd(port):
    """Trace all mounted volumes to this USB port by block major/minor."""
    blocks = {p.joinpath('dev').read_text().strip():p.name for p in BLOCK.iterdir()
              if re.fullmatch('sd[a-z]+[0-9]*', p.name) and port.resolve() in p.resolve().parents}
    mount = None
    for line in MOUNTS.read_text().splitlines():
        parts = line.split()
        if parts[2] not in blocks:
            continue
        target = Path(parts[4])
        setup = target/'Setup.exe'
        if (mount is not None or parts[3] != '/' or target != CD_MOUNT
                or 'ro' not in parts[5].split(',') or target.resolve() != target
                or parts[parts.index('-')+2] != '/dev/'+blocks[parts[2]]
                or setup.is_symlink() or not setup.is_file()):
            raise RuntimeError('无线网卡的虚拟光盘挂载异常，未卸载任何磁盘')
        mount = target
    return mount


def _wait(port, states, *, interface=False):
    until = time.monotonic()+15
    while time.monotonic() < until:
        entries = candidates()
        if len(entries) == 1 and entries[0][0] == port and entries[0][1] in states:
            if not interface:
                return
            for net in NET.iterdir():
                if ((net/'wireless').exists() or (net/'phy80211').exists()) and (
                        port.resolve() in (net/'device').resolve().parents):
                    return net.name
        time.sleep(.25)
    raise RuntimeError('未在同一 USB 端口检测到预期的无线网卡状态，请核对设备')


def _module_files(run):
    """Reuse only a complete, matching PiPER installation. Never replace another module."""
    targets = {}
    for name in MODULES:
        dst = KDIR.resolve()/'updates/piper'/(name+'.ko')
        existing = run('modinfo', '-F', 'filename', name, check=False)
        if (dst.is_symlink() or dst.resolve() != dst
                or existing and Path(existing).resolve() != dst):
            raise RuntimeError('已有其他无线驱动，拒绝覆盖 '+name)
        if dst.exists():
            _check_module(run, name, dst)
        elif existing or (LOADED/name).exists():
            raise RuntimeError('已有无线模块，与目标文件不匹配 '+name)
        targets[name] = dst
    if len({p.is_file() for p in targets.values()}) > 1:
        raise RuntimeError('已有无线驱动不完整，未覆盖或移除')
    return targets


def install(journal, archive, run):
    """Install on a supported Cat and return its netdev. No route or NM changes."""
    trees = _verified(archive)
    if os.uname().release != KERNEL or os.uname().machine != 'aarch64':
        raise RuntimeError('此无线驱动仅适用于 LubanCat 5.10.160 aarch64')
    devices = candidates()
    if len(devices) != 1 or devices[0][1] not in (CD, LOADER):
        raise RuntimeError('请只连接一块受支持且未就绪的 UGREEN AIC8800D80 网卡')
    port, vidpid = devices[0]
    if not os.access(MODE_SWITCH, os.X_OK):
        raise RuntimeError('LubanCat 缺少 usb-modeswitch，请先安装该系统包')
    if vidpid == CD:
        _mounted_cd(port)
    modules = _module_files(run)
    files = {FIRMWARE.parent.resolve()/FIRMWARE.name/p:b for p,b in trees['firmware'].items()}
    files[RULE] = RULE_TEXT.encode()
    # This driver revision acknowledges NM's power-save request without
    # applying it. Disable firmware power saving on the dedicated Cat radio.
    files[POWER] = b'options aic8800_fdrv ps_on=0\n'
    for path, data in files.items():
        if path.resolve() != path or (path.exists() and _read(path) != data):
            raise RuntimeError('已有无线网卡固件或设备规则不匹配，拒绝覆盖 '+str(path))
    if not modules[MODULES[0]].exists():
        with tempfile.TemporaryDirectory(dir=journal.folder) as tmp:
            binaries = _build(Path(tmp), trees['driver'], run)
        files.update({modules[k]:binaries[k] for k in MODULES})
    if candidates() != devices:
        raise RuntimeError('无线网卡在编译期间发生变化')
    for path, data in files.items():
        if not path.exists():
            journal.write(path, data, 0o644, (0,0))
        elif _read(path) != data:
            raise RuntimeError('安装期间文件发生变化，拒绝覆盖 '+str(path))
    run('depmod', '-a', KERNEL)
    if vidpid == CD:
        mount = _mounted_cd(port)
        if mount:
            run('umount', '--', mount)
        if candidates() != devices or _mounted_cd(port):
            raise RuntimeError('虚拟光盘状态改变，未执行 USB 切换')
        run(MODE_SWITCH, '-K', '-Q', '-v', '0xa69c', '-p', '0x5723')
        _wait(port, (LOADER, RADIO))
    run('modprobe', MODULES[0])
    time.sleep(2)
    run('modprobe', MODULES[1])
    run('udevadm', 'control', '--reload-rules')
    run('udevadm', 'settle', '--timeout=8', check=False)
    return _wait(port, (RADIO,), interface=True)
