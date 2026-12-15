"""Build only the missing candleLight module on the LubanCat Bullseye BSP."""
from pathlib import Path
import hashlib
import os
import shutil
import subprocess

KERNEL = '5.10.160'
SOURCE = 'https://raw.githubusercontent.com/gregkh/linux/v5.10.160/drivers/net/can/usb/gs_usb.c'
SHA256 = 'ac79bffea3b0f80e37506f1d8fa87406fbd52c5d492978c2b0fc437227043537'


def required(kernel):
    config = Path('/boot/config-' + kernel)
    return (kernel == KERNEL and config.is_file() and
            '# CONFIG_CAN_GS_USB is not set' in config.read_text().splitlines())


def build(folder, stage, kernel):
    """Never rebuild helpers in /usr/src or replace a distributor module."""
    if not required(kernel):
        return
    source = folder / 'gs_usb.c'
    if not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != SHA256:
        raise RuntimeError('Cat 缺少匹配的 gs_usb 源码或 SHA256 不符，请重新制作离线包')
    root = Path('/lib/modules') / kernel / 'build'
    for rel in ('Makefile','Module.symvers','scripts/basic/fixdep.c','scripts/mod/modpost.c',
                'include/generated/utsrelease.h'):
        if not (root / rel).is_file():
            raise RuntimeError('Cat 缺少匹配的厂商内核头文件 ' + rel)
    if ('"' + kernel + '"') not in (root / 'include/generated/utsrelease.h').read_text():
        raise RuntimeError('Cat 内核头文件与运行内核不一致')
    out = stage / '.piper-build' / 'gs_usb'
    out.mkdir(parents=True)
    headers = out.parent / 'linux-headers'
    shutil.copytree(root, headers, symlinks=True)
    # The OEM headers contain x86-64 host executables, even on ARM64.
    # Use the board's generated elfconfig and offsets, rebuild only host tools.
    for name, sources in [('basic/fixdep', ['basic/fixdep.c']),
                          ('mod/modpost', ['mod/modpost.c','mod/file2alias.c','mod/sumversion.c'])]:
        executable = headers / 'scripts' / name
        executable.unlink(missing_ok=True)
        subprocess.run(['gcc','-O2','-I','mod','-o',name,*sources],
                       cwd=headers/'scripts', check=True)
    shutil.copyfile(source, out / 'gs_usb.c')
    (out / 'Makefile').write_text('obj-m += gs_usb.o\n')
    tools = out / 'bin'
    tools.mkdir()
    (tools / 'python').symlink_to('/usr/bin/python3')
    subprocess.run(['make','-C',headers,'M='+str(out),'modules'],check=True,
                   env=dict(os.environ, PATH=str(tools)+':'+os.environ['PATH']))
    version = subprocess.check_output(['modinfo','-F','vermagic',out/'gs_usb.ko'],text=True)
    if version.split()[0] != kernel or 'aarch64' not in version:
        raise RuntimeError('gs_usb 模块内核或架构不匹配')
    shutil.rmtree(headers)


def install(journal, stage, run):
    module = stage / '.piper-build/gs_usb/gs_usb.ko'
    if not module.is_file():
        return
    target = (Path('/lib/modules') / KERNEL).resolve() / 'updates/piper/gs_usb.ko'
    existing = run('modinfo','-F','filename','gs_usb',check=False)
    if existing and Path(existing).resolve() != target:
        return
    if os.uname().release != KERNEL:
        raise RuntimeError('内核已更换，请重新准备 Cat 依赖')
    journal.write(target, module, 0o644, (0,0))
    run('depmod','-a',KERNEL)
    run('modprobe','gs_usb')
