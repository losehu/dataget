"""Ubuntu x86_64 preemption policy. All host changes belong to a deployment Journal.

The regular service remains the live switch on unlocked kernels. Under lockdown,
use Ubuntu's GRUB defaults snippets without changing firmware, keys or debugfs.
"""
from pathlib import Path
import platform
import re
import shlex

from .transaction import sha


UNIT = 'piper-arm-preempt'
DEBUG = '/sys/kernel/debug/sched/preempt'
LOCKDOWN = '/sys/kernel/security/lockdown'
EFI = '/sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c'
BOOT = '/proc/sys/kernel/random/boot_id'
RELEASE = '/proc/sys/kernel/osrelease'
DROP = '/etc/default/grub.d/99-piper-preempt.cfg'
GRUB = '/boot/grub/grub.cfg'
HEADER = '# Managed by Piper deployment. Prepared on boot '
# No interpolation of operator input into a root-sourced shell fragment.
FRAGMENT = '''case " ${GRUB_CMDLINE_LINUX:-} ${GRUB_CMDLINE_LINUX_DEFAULT:-} " in
    *" preempt="*) ;;
    *) GRUB_CMDLINE_LINUX_DEFAULT="${GRUB_CMDLINE_LINUX_DEFAULT:-} preempt=full" ;;
esac
'''


def _read(p):
    try:
        return p.read_text().strip()
    except OSError:
        return ''


def _secure_boot(path):
    try:
        # efivarfs prepends a 32-bit attributes word to this one-byte EFI variable.
        data = path(EFI).read_bytes()
    except OSError:
        return None
    return bool(data[4]) if len(data) == 5 and data[4] in (0, 1) else None


def _parameters(tokens):
    before_init = tokens[:tokens.index('--')] if '--' in tokens else tokens
    return [t for t in before_init if t.startswith('preempt=')]


def _entries(p, release):
    # Check the normal entries for this Ubuntu kernel, not recovery or other OSes.
    entries = []
    for line in p.read_text().splitlines():
        if not re.match(r'^\s*linux(?:efi|16)?\s', line):
            continue
        args = shlex.split(line, comments=True)
        if len(args) < 2 or args[1].split('/')[-1] != 'vmlinuz-' + release:
            continue
        if 'recovery' not in args and 'single' not in args:
            entries.append(_parameters(args[2:]))
    return entries


def _mode(path):
    debug = _read(path(DEBUG))
    current = re.search(r'\((none|voluntary|full|lazy)\)', debug)
    return current[1] if current else debug if debug in ('none', 'voluntary', 'full', 'lazy') else ''


def _result(info, state, method, message):
    return dict(secure_boot=info['secure_boot'], lockdown=info['lockdown'],
                state=state, active=state == 'active', needs_reboot=state == 'reboot_required',
                method=method, message=message)


def _facts(path):
    lock = re.search(r'\[(none|integrity|confidentiality)\]', _read(path(LOCKDOWN)))
    release = _read(path(RELEASE))
    config = _read(path('/boot/config-' + release)).splitlines() if release else []
    mode = _mode(path)
    return dict(secure_boot=_secure_boot(path), lockdown=lock[1] if lock else 'unknown',
                release=release, config=config, mode=mode,
                dynamic=bool(mode) or 'CONFIG_PREEMPT_DYNAMIC=y' in config,
                params=_parameters(_read(path('/proc/cmdline')).split()))


def _status(path, info):
    config = info['config']
    if info['mode'] == 'full':
        return _result(info, 'active', 'debugfs', '运行中的内核已确认 full 抢占模式')
    if not info['dynamic']:
        if 'CONFIG_PREEMPT_RT=y' in config or 'CONFIG_PREEMPT=y' in config:
            return _result(info, 'active', 'kernel', '当前内核编译时已启用完全抢占')
        return _result(info, 'unsupported', 'none', '未确认当前内核支持 PREEMPT_DYNAMIC，未更改启动参数')
    if info['params'] == ['preempt=full'] and not info['mode']:
        return _result(info, 'active', 'cmdline', '当前动态抢占内核已使用 preempt=full 启动')
    if info['params']:
        return _result(info, 'failed', 'cmdline', '当前 preempt 参数与运行模式冲突，保留现有设置，请核对')
    drop = path(DROP)
    if drop.exists() or drop.is_symlink():
        boot = _read(path(BOOT))
        text = '' if drop.is_symlink() else _read(drop)
        if not text.startswith(HEADER):
            return _result(info, 'unsupported', 'none', '已有其他程序维护的 GRUB 配置，未覆盖 ' + DROP)
        if not boot or text != (HEADER + boot + '\n' + FRAGMENT).strip():
            return _result(info, 'failed', 'grub', '已重启或配置已变化，但未确认 preempt=full，请检查实际启动项')
        try:
            entries = _entries(path(GRUB), info['release']) if path(GRUB).is_file() else []
        except OSError:
            return _result(info, 'failed', 'grub', '当前账户无法读取 GRUB 菜单，尚未确认 full 模式')
        if not entries or any(args != ['preempt=full'] for args in entries):
            return _result(info, 'failed', 'grub', '生成的 GRUB 菜单未确认 preempt=full，请检查启动项')
        return _result(info, 'reboot_required', 'grub', '已检查 GRUB 配置，尚未生效。请空闲时手动重启 ARM，再运行部署验证')
    return _result(info, 'inactive', 'none', '当前未确认 full 抢占模式')


def verify(*, path=Path):
    """Read-only: distinguish an unbooted change from an ineffective reboot."""
    return _status(path, _facts(path))


def _grub_tools(path):
    return (path('/usr/sbin/update-grub').is_file() and
            any(path(folder + '/grub-script-check').is_file() for folder in ('/usr/bin', '/usr/sbin')))


def _update(run, path):
    run('update-grub', timeout=180)
    run('grub-script-check', str(path(GRUB)), timeout=30)


def _configure_grub(journal, run, path, info):
    boot = _read(path(BOOT))
    if (not re.fullmatch(r'[a-f0-9-]{36}', boot) or not info['release'] or
            not path('/etc/default/grub').is_file() or not _grub_tools(path)
            or not path(GRUB).is_file() or path(GRUB).is_symlink()):
        return _result(info, 'unsupported', 'none', '未确认 Ubuntu GRUB 环境或校验工具，未更改启动参数')
    old = _entries(path(GRUB), info['release'])
    if not old:
        return _result(info, 'unsupported', 'none', 'GRUB 未找到当前内核的普通启动项，未作更改')
    if any(old):
        if all(args == ['preempt=full'] for args in old):
            return _result(info, 'reboot_required', 'grub', '原 GRUB 已配置 preempt=full，请手动重启 ARM 后验证')
        return _result(info, 'unsupported', 'none', '已有其他 preempt 启动参数，未自动覆盖')
    drop = path(DROP)
    if drop.is_symlink() or drop.exists():
        raise RuntimeError('GRUB 配置发生变化，拒绝覆盖')
    text = HEADER + boot + '\n' + FRAGMENT
    # Save intent before writing, so an interrupted installation can regenerate
    # the boot menu after restoring the snippet even from another process.
    journal.meta['preempt'] = dict(grub=True, installed=sha(text.encode()),
                                   boot=boot, release=info['release'])
    journal.save()
    journal.write(drop, text, 0o644)
    try:
        _update(run, path)
        status = verify(path=path)
        if status['state'] != 'reboot_required':
            raise RuntimeError(status['message'])
    except Exception as exc:
        # Restore only our newly created snippet. The outer transaction owns all
        # other files; never restore an obsolete kernel menu over a kernel update.
        precheck(journal, path=path)
        drop.unlink(missing_ok=True)
        try:
            after_restore(journal, run, path=path)
        except Exception as recovery:
            raise RuntimeError(f'GRUB 更新失败，恢复菜单也失败，请勿重启：{recovery}') from exc
        # A subsequent rollback of the rest of the deployment must neither run
        # update-grub twice nor delete a file that an administrator creates later.
        journal.meta['files'].pop(str(drop), None)
        journal.meta.pop('preempt', None)
        journal.save()
        raise RuntimeError(f'GRUB 更新或验证失败，已移除新配置并重建菜单：{exc}') from exc
    return status


def apply(journal, run, *, path=Path):
    """Call on ARM after daemon-reload and backing up UNIT in the service journal."""
    info = _facts(path)
    status = _status(path, info)
    if status['state'] != 'inactive':
        return status
    distro = _read(path('/etc/os-release')).splitlines()
    if platform.machine() != 'x86_64' or not any(s in ('ID=ubuntu', 'ID="ubuntu"') for s in distro):
        return _result(info, 'unsupported', 'none', '只在 Ubuntu x86_64 上自动配置抢占模式')
    locked = info['secure_boot'] or info['lockdown'] in ('integrity', 'confidentiality')
    if locked:
        status = _configure_grub(journal, run, path, info)
        if status['needs_reboot'] and journal.meta['services'].get(UNIT, {}).get('enabled'):
            run('systemctl', 'disable', UNIT)
        return status
    journal.meta['preempt'] = dict(mode=info['mode'], boot=_read(path(BOOT)))
    journal.save()
    try:
        run('systemctl', 'enable', UNIT)
        run('systemctl', 'restart', UNIT)
        if _mode(path) != 'full':
            raise RuntimeError('动态抢占服务已执行，但未读到 full 模式')
    except RuntimeError as exc:
        if not journal.meta['services'].get(UNIT, {}).get('enabled'):
            run('systemctl', 'disable', UNIT)
        return _result(info, 'failed', 'service', '动态抢占服务未能启用。' + str(exc))
    return _result(info, 'active', 'service', '动态抢占服务已启用并确认 full 模式')


def precheck(journal, *, path=Path):
    """Run before Journal.restore() so later administrator edits are never overwritten."""
    saved = journal.meta.get('preempt', {})
    if not saved.get('grub'):
        return
    drop = path(DROP)
    if drop.is_symlink() or (drop.exists() and sha(drop.read_bytes()) != saved['installed']):
        raise RuntimeError('GRUB 抢占配置已由其他程序改动，拒绝覆盖 ' + DROP)


def after_restore(journal, run, *, path=Path):
    """Call after restoring files, before starting previous services."""
    saved = journal.meta.get('preempt', {})
    if saved.get('grub'):
        _update(run, path)
        # Same-boot recovery should return the same kernel to the previous
        # preemption policy. A later kernel update may have retired that image.
        if saved.get('boot') == _read(path(BOOT)):
            restored = _entries(path(GRUB), saved['release'])
            if not restored or any(restored):
                raise RuntimeError('回退后未确认 GRUB 已恢复原内核参数，请勿重启')
    elif (saved.get('mode') in ('none', 'voluntary', 'lazy') and saved.get('boot')
          and saved['boot'] == _read(path(BOOT)) and _mode(path) == 'full'):
        path(DEBUG).write_text(saved['mode'] + '\n')
