"""Dependency staging for PiPER. Run from a trusted checkout.

On an offline target with populated, signed apt indices:
  python3 -m deploy.deps plan --role cat --output /tmp/cat.json [--deb-dir /vendor]
On a connected host, with the same vendor .deb files if supplied:
  python3 -m deploy.deps bundle --role cat --plan /tmp/cat.json --offline-dir /media/cache
Back on the target, after staging the application source:
  sudo python3 -m deploy.deps prepare --role cat --offline-dir /media/cache --offline --destination /tmp/stage

Plans are relative to the installed packages, Ubuntu release and running kernel.
Use a fresh plan after an image change. Missing BSP headers, MPP packages or
apt indices require the vendor's matching packages or updated apt indices.
Treat the plan and bundle like installer media: transfer them via a trusted
channel. Checksums protect against corruption, not replacement of the manifest.
ARM bundles require a Linux x86_64 host with Python and pip. A connected
prepare can instead download directly and needs no prebuilt bundle.
"""
import argparse
import grp
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import platform
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlparse
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / 'cat/uvc-driver'
REQUIREMENTS = ROOT / 'arm/requirements.txt'
SDK = ROOT / 'cat/piper_wired_node/tools/realsense_sdk_wheel.json'
PY_VERSION = '3.10.18'
PY_ARCHIVE = 'Python-' + PY_VERSION + '.tar.xz'
COMMON = 'ca-certificates network-manager iproute2 usbutils openssh-client kmod udev sudo'
ARM = ('dnsmasq-base ethtool iw iputils-ping libglib2.0-bin xdg-user-dirs '
       'sshfs fuse3 libusb-1.0-0 libgl1 python3-pip python3-tk python3-pil '
       'python3-pil.imagetk')
AP80 = ('hostapd', 'iw')
AIC_SWITCH = 'usb-modeswitch'
BUILD_PYTHON = ('build-essential tk-dev libbz2-dev liblzma-dev libffi-dev libssl-dev '
                'libsqlite3-dev libreadline-dev zlib1g-dev libgdbm-dev uuid-dev xz-utils')
CAT = ('openssh-server netcat-openbsd usb-modeswitch python3-numpy python3-pil python3-msgpack libhdf5-103-1 '
       'build-essential libusb-1.0-0 v4l-utils')
UVC_BUILD = 'patch libelf-dev libssl-dev bc flex bison'
DCXIN_HEVC = ('gstreamer1.0-tools gstreamer1.0-rockchip1 '
              'gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad')
HEVC_ELEMENTS = ('fdsrc', 'jpegparse', 'capssetter', 'mppjpegdec', 'mpph265enc', 'h265parse', 'fdsink')
APT = ['apt-get', '-y', '--no-remove', '--no-install-recommends', '--no-upgrade']
BULLSEYE_MIRRORS = ('https://mirrors.tuna.tsinghua.edu.cn/debian',
                    'https://mirrors.ustc.edu.cn/debian', 'https://deb.debian.org/debian')
BULLSEYE_PACKAGES = 'main/binary-arm64/Packages.xz'


def run(*cmd, capture=False, env=None, **kwargs):
    result = subprocess.run([str(arg) for arg in cmd], check=True, text=True,
                            env={**os.environ, 'LC_ALL': 'C', 'DEBIAN_FRONTEND': 'noninteractive',
                                 **(env or {})}, stdout=subprocess.PIPE if capture else None, **kwargs)
    return result.stdout


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as src:
        for block in iter(lambda: src.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def fetch(url, path, expected=None):
    if urlparse(url).scheme not in (('https', 'http') if expected else ('https',)):
        raise ValueError('Unsupported download URL: ' + url)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
    try:
        with urlopen(url, timeout=90) as response, tmp.open('wb') as out:
            if not expected and urlparse(response.geturl()).scheme != 'https':
                raise ValueError('Insecure redirect: ' + url)
            shutil.copyfileobj(response, out)
        if expected and digest(tmp) != expected:
            raise ValueError('SHA256 mismatch: ' + path.name)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def machine(role):
    arch = run('dpkg', '--print-architecture', capture=True).strip()
    if arch != {'arm': 'amd64', 'cat': 'arm64'}[role]:
        raise RuntimeError('Unsupported target architecture for ' + role + ': ' + arch)
    release = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines()
                   if '=' in line)
    version = release['VERSION_ID'].strip('"')
    distro = release['ID'].strip('"')
    bullseye = role == 'cat' and (distro, version) == ('debian', '11')
    ubuntu = distro == 'ubuntu' and version in (('22.04', '24.04') if role == 'arm' else ('22.04',))
    if not (ubuntu or bullseye):
        raise RuntimeError('Expected Ubuntu 22.04 or Debian 11 (DCXIN) Cat, or Ubuntu 22.04/24.04 ARM')
    target = dict(role=role, arch=arch, release=version, kernel=platform.release())
    if role == 'cat':
        from .cameras import dcxin_ports
        if dcxin_ports():
            target['camera'] = 'dcxin'
        if bullseye:
            # The RealSense archive targets CPython 3.10 and its kernel patch
            # is for the Ubuntu BSP. Never offer these binaries to Bullseye.
            if target.get('camera') != 'dcxin':
                raise RuntimeError('Debian 11 的 LubanCat 需要先接入 DCXIN 相机，无法使用 Ubuntu 的 D435i 安装包')
            target['distro'] = 'debian'
            from . import gsusb
            if gsusb.required(target['kernel']):
                target['build_gs_usb'] = True
    return target


def ffmpeg_tools_present():
    # Some BSP images install these binaries outside dpkg. Asking apt for the
    # ffmpeg package would overwrite them even with --no-upgrade.
    return all(Path(p).is_file() and os.access(p, os.X_OK) for p in ('/usr/bin/ffmpeg', '/usr/bin/ffprobe'))


def packages(target):
    deps = COMMON.split()
    if target['role'] == 'cat':
        deps += CAT.split()
        if target.get('distro') == 'debian':
            deps.append('libjpeg62-turbo-dev')
        else:
            deps.append('libjpeg-turbo8-dev')
            deps += UVC_BUILD.split()
        if target.get('camera') != 'dcxin':
            deps.append('librockchip-mpp-dev')
        if target.get('camera') == 'dcxin':
            deps += DCXIN_HEVC.split()
            if not ffmpeg_tools_present():
                deps.append('ffmpeg')
        elif not (Path('/lib/modules') / target['kernel'] / 'build/Makefile').is_file():
            deps.append('linux-headers-' + target['kernel'])
    else:
        deps += ARM.split()
        if target['release'] == '22.04':
            deps += ['python3.10', 'python3.10-venv', 'libglib2.0-0']
        else:
            deps.append('libglib2.0-0t64')
            if not shutil.which('python3.10'):
                deps += BUILD_PYTHON.split()
    return deps


def debs(directory):
    if directory is None:
        return []
    if not directory.is_dir():
        raise ValueError('Missing deb directory: ' + str(directory))
    return sorted(path.resolve() for path in directory.glob('*.deb'))


def apt_targets(names, files):
    # Ubuntu's resolver may not know the BSP package's name until the local
    # .deb is processed. Pass its absolute file name only, not a second request.
    local = {run('dpkg-deb', '-f', p, 'Package', capture=True).strip() for p in files}
    if 'gstreamer1.0-rockchip1' in names and 'ffmpeg' in local and 'ffmpeg' not in names:
        raise ValueError('Cat 已有 ffmpeg 和 ffprobe，请移除额外的 ffmpeg 软件包并重新制包')
    if any(name.startswith('linux-headers-') for name in local):
        # Some vendor packages name the board rather than uname -r.
        # build_cat checks the resolved path and the module vermagic.
        names = [name for name in names if not name.startswith('linux-headers-')]
    return [name for name in names if name not in local] + files


def needs_index():
    return (machine('cat').get('distro') == 'debian' and
            not any(Path('/var/lib/apt/lists').glob('*_bullseye_main_binary-arm64_Packages*')))


def relay_index(board, log):
    """Relay signed metadata only. The target's apt performs authentication and resolution."""
    if board.py('-c', 'from deploy.deps import needs_index; print(int(needs_index()))') != '1':
        return []
    log('Cat 缺少 Debian 11 软件包索引，由主机下载，交给 Cat 在临时目录验签')
    with tempfile.TemporaryDirectory(prefix='piper-index-') as tmp:
        root = Path(tmp)
        folder = root / 'bullseye'
        dist = folder / 'dists/bullseye'
        for mirror in BULLSEYE_MIRRORS:
            try:
                base = mirror + '/dists/bullseye/'
                fetch(base + 'InRelease', dist / 'InRelease')
                # Early mirror consistency check only. This hash is trusted
                # only once apt verifies InRelease against the board keyring.
                release = (dist / 'InRelease').read_text()
                match = re.search(r'^ +([a-f0-9]{64}) +\d+ +' + re.escape(BULLSEYE_PACKAGES) + r'$', release, re.M)
                if not match or 'Codename: bullseye\n' not in release:
                    raise ValueError('Missing Bullseye arm64 index')
                fetch(base + BULLSEYE_PACKAGES, dist / BULLSEYE_PACKAGES, match[1])
                (folder / 'mirror').write_text(mirror)
                break
            except (OSError, ValueError, HTTPException) as exc:
                log('无法取得完整索引 ' + mirror + ' ' + str(exc))
        else:
            raise RuntimeError('无法下载 Debian 11 arm64 软件包索引，请检查主机网络')
        board.transfer(root, [p.relative_to(root) for p in folder.rglob('*') if p.is_file()])
    return ['--apt-index', board.stage + '/bullseye']


def bullseye_apt(index, work):
    """Use only the private file repository, without changing any system apt state."""
    mirror = (index / 'mirror').read_text().strip()
    if mirror not in BULLSEYE_MIRRORS:
        raise ValueError('Invalid Debian mirror')
    lists = work / 'lists'
    (lists / 'partial').mkdir(parents=True)
    source = work / 'bullseye.list'
    source.write_text('deb [arch=arm64 signed-by=/usr/share/keyrings/debian-archive-keyring.gpg '
                      'by-hash=no targets=Packages] ' + index.as_uri() + ' bullseye main\n')
    # Desktop appstream installs these optional targets independently of
    # sources.list. Disable them only for this private two-file repository.
    config = work / 'packages-only.conf'
    targets = ('DEP-11', 'DEP-11-icons-small', 'DEP-11-icons', 'DEP-11-icons-hidpi',
               'DEP-11-icons-large', 'DEP-11-icons-large-hidpi')
    config.write_text(''.join('#clear Acquire::IndexTargets::deb::' + t + ';\n' for t in targets)
                      + '#clear APT::Update::Post-Invoke-Success;\n')
    options = ['-c', str(config), '-o', 'Dir::Etc::sourcelist=' + str(source), '-o', 'Dir::Etc::sourceparts=-',
               '-o', 'Dir::State::lists=' + str(lists), '-o', 'Dir::Cache::pkgcache=',
               '-o', 'Dir::Cache::srcpkgcache=', '-o', 'Acquire::Languages=none']
    run('apt-get', *options, '-o', 'APT::Update::Error-Mode=any', 'update')
    if not any(lists.glob('*_bullseye_main_binary-arm64_Packages*')):
        raise RuntimeError('Debian 11 软件包索引验签或加载失败')
    return options, mirror


def fetch_deb(row, destination):
    """Retry only known Debian mirrors, keeping the same target-authenticated digest."""
    url = row['url']
    origin = next((m for m in BULLSEYE_MIRRORS if url.startswith(m + '/pool/main/')), None)
    urls = [url]
    if origin:
        urls.extend(m + url[len(origin):] for m in BULLSEYE_MIRRORS if m != origin)
    for candidate in urls:
        try:
            fetch(candidate, destination, row['sha256'])
            return
        except (OSError, ValueError, HTTPException):
            if candidate == urls[-1]:
                raise


def apt_downloads(output, vendor_files=(), *, options=(), index=None, mirror=None):
    # apt-get --print-uris usually provides MD5 only. Use SHA256 from the
    # target's signed apt indices, including epochs encoded as %3a.
    wanted = {}
    for line in output.splitlines():
        if not line.startswith("'"):
            continue
        url, name, *_ = shlex.split(line)
        if url.startswith('file:'):
            local = Path(unquote(urlparse(url).path)).resolve()
            if local in vendor_files:
                continue
            if not index or not local.is_relative_to(index / 'pool/main'):
                raise ValueError('Include local apt packages via --deb-dir: ' + str(local))
            url = mirror + '/' + str(local.relative_to(index))
        if Path(name).name != name or not name.endswith('.deb'):
            raise ValueError('Bad .deb filename: ' + name)
        package, version, arch = unquote(name[:-4]).split('_')
        wanted[(package, version, arch)] = dict(name=name, url=url)
    if not wanted:
        return []
    specs = [pkg + '=' + ver for pkg, ver, _ in wanted]
    records = run('apt-cache', *options, 'show', *specs, capture=True)
    for paragraph in records.split('\n\n'):
        info = dict(line.split(': ', 1) for line in paragraph.splitlines()
                    if not line.startswith(' ') and ': ' in line)
        item = wanted.get((info.get('Package'), info.get('Version'), info.get('Architecture')))
        if item and info.get('SHA256'):
            item['sha256'] = info['SHA256']
    for item in wanted.values():
        if not re.fullmatch('[0-9a-f]{64}', item.get('sha256', '')):
            raise RuntimeError('Missing apt SHA256: ' + item['name'])
    return list(wanted.values())


def plan(role, vendor=None, *, apt_index=None, wifi_ap80=False):
    if wifi_ap80 and role != 'arm':
        raise ValueError('Only the ARM host runs the 80 MHz hotspot')
    target = machine(role)
    names, files = packages(target), debs(vendor)
    with tempfile.TemporaryDirectory() as cache:
        Path(cache, 'partial').mkdir()
        options, mirror = (), None
        if apt_index:
            if target.get('distro') != 'debian':
                raise ValueError('A relayed Bullseye index requires a Debian 11 Cat')
            apt_index = apt_index.resolve()
            options, mirror = bullseye_apt(apt_index, Path(cache))
        output = run(*APT, *options, '--print-uris', '--download-only', '-o', 'Debug::NoLocking=1',
                     '-o', 'Dir::Cache::archives=' + cache, 'install', *apt_targets(names, files),
                     capture=True)
        downloads = apt_downloads(output, files, options=options, index=apt_index, mirror=mirror)
        spec = dict(target=target, packages=names, downloads=downloads,
                    vendor={p.name: digest(p) for p in files})
        if wifi_ap80:
            # Extension-only installs skip the base dependency stage, so resolve
            # the AP tools independently against the original ARM inventory.
            # Each offline .deb is an explicit apt target. Resolve the AIC
            # tool separately so other radios also skip its dependencies.
            for key, tools in (('ap80', AP80), ('ap80_aic', (AIC_SWITCH,))):
                output = run(*APT, '--print-uris', '--download-only', '-o', 'Debug::NoLocking=1',
                             '-o', 'Dir::Cache::archives=' + cache, 'install', *tools, capture=True)
                spec[key] = apt_downloads(output)
    return spec


def upstream():
    script = (DRIVER / 'build_piper_uvc.sh').read_text()
    commit = re.search(r'^COMMIT=([a-f0-9]{40})$', script, re.M)[1]
    base = f'https://raw.githubusercontent.com/LubanCat/kernel/{commit}/drivers/media/usb/uvc/'
    for row in (DRIVER / 'upstream.sha256').read_text().splitlines():
        expected, name = row.split()
        yield base + name, name, expected


def assets(target, folder):
    if target['role'] == 'cat':
        if target.get('build_gs_usb'):
            from . import gsusb
            fetch(gsusb.SOURCE, folder / 'gs_usb.c', gsusb.SHA256)
        if target.get('camera') == 'dcxin':
            return  # Standard UVC device, no vendor SDK or patched kernel module.
        sdk = json.loads(SDK.read_text())
        fetch(sdk['url'], folder / sdk['filename'], sdk['sha256'])
        for url, name, expected in upstream():
            fetch(url, folder / 'upstream' / name, expected)
        return
    if 'tk-dev' in target['packages']:
        fetch(f'https://www.python.org/ftp/python/{PY_VERSION}/{PY_ARCHIVE}', folder / PY_ARCHIVE,
              os.environ.get('PIPER_PYTHON_SHA256'))
    if platform.machine() not in ('amd64', 'x86_64') or sys.platform != 'linux':
        raise RuntimeError('Build ARM wheels on a Linux x86_64 host with pip')
    glibc = 35 if target['release'] == '22.04' else 39
    platforms = [f'manylinux_2_{v}_x86_64' for v in range(glibc, 4, -1)]
    platforms += ['manylinux2014_x86_64', 'manylinux2010_x86_64', 'manylinux1_x86_64', 'linux_x86_64']
    tags = [arg for tag in platforms for arg in ('--platform', tag)]
    # The lock includes transitive dependencies. On Ubuntu 24.04 pip otherwise
    # evaluates OpenCV's NumPy markers for the 3.12 host, not the 3.10 target.
    # prepare_arm runs pip check in the target interpreter before publishing it.
    cmd = [sys.executable, '-m', 'pip', '--isolated', '--disable-pip-version-check', 'download',
           '--no-deps', '--timeout', '100', '--only-binary=:all:', *tags,
           '--python-version', '3.10', '--implementation', 'cp', '--abi', 'cp310',
           '-r', REQUIREMENTS, '--dest', folder / 'wheels']
    with tempfile.TemporaryFile(mode='w+t', encoding='utf-8', errors='replace') as err:
        try:
            run(*cmd, stderr=err)
        except subprocess.CalledProcessError:
            err.seek(0)
            detail = err.read()
            print(detail, file=sys.stderr, end='')
            if not re.search(r'timed out|timeout', detail, re.I):
                raise
            print('PyPI 下载超时，改用清华镜像，复用已下载的 wheel。', file=sys.stderr)
            run(*cmd, '--index-url', 'https://pypi.tuna.tsinghua.edu.cn/simple')


def inventory(folder):
    return {str(p.relative_to(folder)): digest(p) for p in sorted(folder.rglob('*'))
            if p.is_file() and p != folder / 'manifest.json'}


def _download_debs(rows, archives):
    for row in rows:
        if (Path(row['name']).name != row['name'] or not row['name'].endswith('.deb')
                or not re.fullmatch('[0-9a-f]{64}', row['sha256'])):
            raise ValueError('Invalid apt download plan')
        fetch_deb(row, archives / row['name'])


def bundle(spec, offline_dir, vendor=None):
    role = spec['target']['role']
    dest = offline_dir / role
    offline_dir.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError('Choose a fresh bundle directory: ' + str(dest))
    with tempfile.TemporaryDirectory(dir=offline_dir) as temp:
        folder = Path(temp) / role
        archives = folder / 'debs'
        archives.mkdir(parents=True)
        provided = debs(vendor)
        if {p.name: digest(p) for p in provided} != spec['vendor']:
            raise ValueError('Vendor packages do not match the target plan')
        for p in provided:
            shutil.copyfile(p, archives / p.name)
        _download_debs(spec['downloads'], archives)
        if 'ap80' in spec:
            if role != 'arm':
                raise ValueError('Invalid hotspot bundle target')
            # The ordinary installer installs every deb under debs/. Keep
            # optional packages separate but covered by the same file hashes.
            (folder / 'ap80').mkdir()
            _download_debs(spec['ap80'], folder / 'ap80')
            if spec.get('ap80_aic'):
                (folder / 'ap80/aic').mkdir()
                _download_debs(spec['ap80_aic'], folder / 'ap80/aic')
        assets(dict(spec['target'], packages=spec['packages']), folder)
        manifest = dict(target=spec['target'], packages=spec['packages'], files=inventory(folder),
                        requirements=digest(REQUIREMENTS) if role == 'arm' else None)
        (folder / 'manifest.json').write_text(json.dumps(manifest, indent=2))
        folder.rename(dest)
    print('Prepared dependencies for this specific target:', dest)
    print('manifest.json SHA256:', digest(dest / 'manifest.json'))


def verify_bundle(folder, target, expected=None):
    if expected and digest(folder / 'manifest.json') != expected:
        raise ValueError('Unexpected offline manifest SHA256')
    if folder.is_symlink() or any(path.is_symlink() for path in folder.rglob('*')):
        raise ValueError('Offline media cannot contain symlinks')
    meta = json.loads((folder / 'manifest.json').read_text())
    if meta['target'] != target:
        raise ValueError('Offline bundle architecture, release, kernel or role mismatch')
    if meta['files'] != inventory(folder):
        raise ValueError('Offline bundle missing or changed files')
    required = set(packages(target))
    if (required - set(meta['packages']) or
            (target.get('camera') == 'dcxin' and 'ffmpeg' in meta['packages'] and 'ffmpeg' not in required)):
        raise ValueError('Target dependencies changed, regenerate the plan and bundle')
    if target['role'] == 'arm' and meta['requirements'] != digest(REQUIREMENTS):
        raise ValueError('ARM requirements changed, rebuild the wheelhouse')
    return meta['packages']


def install_packages(names, files, offline, **kwargs):
    args = APT.copy()
    if offline:
        # The plan was resolved without upgrading requested packages. Its
        # transitive dependencies, however, may require newer versions. Here
        # each such .deb becomes an explicit apt target, so --no-upgrade
        # would wrongly prevent installing the versions in the plan.
        args.remove('--no-upgrade')
        # apt can resolve absolute local .debs and the dpkg status database,
        # but must not try network mirrors, even if a dependency is missing.
        args += ['-o', 'Dir::Etc::sourcelist=/dev/null', '-o', 'Dir::Etc::sourceparts=-',
                 '-o', 'Dir::Cache::pkgcache=', '-o', 'Dir::Cache::srcpkgcache=']
    run(*args, 'install', *apt_targets(names, files), **kwargs)


def ensure_ap80(offline_dir, *, aic=False):
    """Install only absent AP tools, before releasing the host's Wi-Fi uplink."""
    def missing():
        tools = [name for name in AP80 if not os.access('/usr/sbin/' + name, os.X_OK)]
        if aic and not os.access('/usr/sbin/usb_modeswitch', os.X_OK):
            tools.append(AIC_SWITCH)
        return tools

    names = missing()
    if not names:
        return
    target = machine('arm')
    files = []
    if offline_dir:
        folder = absolute(offline_dir) / 'arm'
        verify_bundle(folder, target)
        groups = []
        if any(name in AP80 for name in names):
            groups.append(folder / 'ap80')
        if AIC_SWITCH in names:
            groups.append(folder / 'ap80/aic')
        for optional in groups:
            if not optional.is_dir() or not (archives := debs(optional)):
                raise RuntimeError('缺少 ' + '、'.join(names) + '，请勾选 80 MHz 独立热点并重新制作离线包')
            files.extend(archives)
        # The two plans can share a dependency.
        files = list({p.name: p for p in files}.values())
    else:
        run('apt-get', 'update', capture=True, timeout=900)
    # This step runs inside deploy.node, whose stdout is a single JSON response.
    install_packages(names, files, offline=bool(offline_dir), capture=True,
                     env={'NEEDRESTART_MODE':'l'}, timeout=900)
    remaining = missing()
    if remaining:
        raise RuntimeError('安装后仍缺少热点工具 ' + '、'.join(remaining))


def system_files(role, destination):
    """Mapping consumed by the installer's backup/atomic replacement step."""
    if role != 'cat':
        return {}
    build = Path(destination) / '.piper-build'
    root = '/opt/piper-cat-rgb-uvc/'
    files = {
        root + 'piper_uvc.ko': (build / 'uvc/build/piper_uvc.ko', 0o600),
        root + 'camera_bindings.py': (DRIVER / 'camera_bindings.py', 0o600),
        '/etc/systemd/system/piper-cat-rgb-uvc.service': (DRIVER / 'piper-cat-rgb-uvc.service', 0o644),
    }
    if (build / 'standard-uvc').exists():
        files = {}
    for name in ('usb_status', 'uvc-work', 'bulk_queue_probe'):
        files['/opt/piper-camera-monitor/' + name] = (build / 'monitor' / name, 0o755)
    return files


def check_cat_hevc(user):
    """Check the system GStreamer stack with the video service's privileges."""
    try:
        account = pwd.getpwnam(user)
        video = grp.getgrnam('video').gr_gid
    except KeyError as exc:
        raise RuntimeError('Check the Cat video service account and video group') from exc
    if not account.pw_uid:
        raise ValueError('Expected non-root Cat video service user')
    env = dict(HOME=account.pw_dir, USER=user, PATH='/usr/bin:/bin', LC_ALL='C.UTF-8')

    def probe(label, *cmd):
        try:
            return subprocess.run(list(cmd), check=True, timeout=20, cwd='/', env=env, user=account.pw_uid,
                                  group=account.pw_gid, extra_groups=[video], text=True, errors='replace',
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            detail = (getattr(exc, 'stderr', None) or str(exc))[-450:]
            raise RuntimeError(f'Cat H.265 预检失败（{label}，账户 {user}） {detail}') from exc

    for test in ('-r', '-w'):
        probe('/dev/mpp_service', '/usr/bin/test', test, '/dev/mpp_service')
    probe('gst-launch-1.0', '/usr/bin/gst-launch-1.0', '--version')
    for name in HEVC_ELEMENTS:
        probe(name, '/usr/bin/gst-inspect-1.0', name)
    # The Rockchip GStreamer plugin encodes. A standard FFmpeg build can
    # correct the full-range flag and remux MP4 without decoding the stream.
    filters = probe('ffmpeg', '/usr/bin/ffmpeg', '-hide_banner', '-bsfs')
    if 'hevc_metadata' not in filters.split():
        raise RuntimeError('Cat H.265 预检失败，/usr/bin/ffmpeg 缺少 hevc_metadata，已保留现有程序')
    probe('ffprobe', '/usr/bin/ffprobe', '-version')
    print('Cat H.265 依赖预检通过。GStreamer MPP 硬编，FFmpeg 原样封装并修正全范围标识。')


def build_cat(dest, folder, kernel, *, standard_uvc=False):
    node = dest / 'piper_wired_node'
    tools = node / 'tools'
    build = dest / '.piper-build'
    if not standard_uvc and not Path('/usr/include/rockchip/rk_mpi.h').is_file():
        raise RuntimeError('Install matching RK3588 librockchip-mpp-dev headers and library')
    if not Path('/usr/include/jpeglib.h').is_file():
        raise RuntimeError('Missing jpeglib.h (Debian libjpeg62-turbo-dev / Ubuntu libjpeg-turbo8-dev)')
    if standard_uvc:
        run('/usr/bin/python3', '-I', '-B', '-c',
            "import sys; sys.path.insert(0, sys.argv[1]); import native_hdf5, numpy, msgpack, PIL.Image", node)
        build.mkdir(parents=True, exist_ok=True)
        (build / 'standard-uvc').touch()
    else:
        sdk = json.loads(SDK.read_text())
        wheel = folder / sdk['filename']
        if digest(wheel) != sdk['sha256']:
            raise ValueError('RealSense wheel SHA256 mismatch')
        headers = Path('/lib/modules') / kernel / 'build'
        if not (headers / 'Makefile').is_file():
            raise RuntimeError('Missing matching LubanCat kernel headers: ' + str(headers))
        uvc = build / 'uvc'
        uvc.mkdir(parents=True)
        for name in ('upstream.sha256', 'piper_uvc.patch', 'build_piper_uvc.sh'):
            shutil.copyfile(DRIVER / name, uvc / name)
        (uvc / 'upstream').mkdir()
        for _, name, expected in upstream():
            file = folder / 'upstream' / name
            if digest(file) != expected:
                raise ValueError('UVC source SHA256 mismatch: ' + name)
            shutil.copyfile(file, uvc / 'upstream' / name)
        # The SDK is imported directly by wired_video_node, not installed with pip.
        # Refuse a dirty staging tree rather than merging two ABI versions.
        if (tools / 'realsense_sdk').exists() or (tools / wheel.name).exists():
            raise FileExistsError('Use a clean source staging directory: ' + str(tools))
        shutil.copyfile(wheel, tools / wheel.name)
        try:
            run('/usr/bin/python3', '-I', tools / 'unpack_realsense_sdk.py')
        finally:
            (tools / wheel.name).unlink(missing_ok=True)
        run('/usr/bin/python3', '-I', '-c',
            "import sys; sys.path[:0] = sys.argv[1:]; import native_hdf5, numpy, msgpack, PIL, pyrealsense2;"
            " assert pyrealsense2.__file__.startswith(sys.argv[1] + '/')",
            tools / 'realsense_sdk', node)
        run('sh', uvc / 'build_piper_uvc.sh', env={'KDIR': str(headers), 'PIPER_OFFLINE': '1'})
        kmod = uvc / 'build/piper_uvc.ko'
        vermagic = run('modinfo', '-F', 'vermagic', kmod, capture=True).split()
        if not vermagic or vermagic[0] != kernel:
            raise RuntimeError('piper_uvc.ko does not match running kernel ' + kernel)
    run('sh', node / 'build_v4l2_capture.sh', *(['--dcxin'] if standard_uvc else []))
    monitor = build / 'monitor/src'
    shutil.copytree(ROOT / 'cat/system-config/opt/piper-camera-monitor/src', monitor)
    run('sh', monitor / 'build.sh')
    for path, _ in system_files('cat', dest).values():
        if not path.is_file() or not path.stat().st_size:
            raise RuntimeError('Missing build output: ' + str(path))
    linked = run('ldd', node / 'v4l2_capture', capture=True)
    if 'not found' in linked or (not standard_uvc and 'librockchip_mpp' not in linked) or 'libjpeg' not in linked:
        raise RuntimeError('MPP or JPEG linkage failed: ' + linked)


def python310(folder, build):
    exe = shutil.which('python3.10')
    if exe:
        return Path(exe)
    # Ubuntu 24.04 no longer includes CPython 3.10. Use a private prefix,
    # never alter /usr/bin/python3 or update-alternatives.
    root = Path('/opt/piper-python')
    root.mkdir(parents=True, exist_ok=True)
    prefix = root / PY_VERSION
    exe = prefix / 'bin/python3.10'
    if exe.is_file():
        return exe
    if prefix.exists():
        raise FileExistsError('Incomplete CPython installation: ' + str(prefix))
    build.mkdir(parents=True)
    run('tar', '--no-same-owner', '-xf', folder / PY_ARCHIVE, '-C', build)
    source = build / ('Python-' + PY_VERSION)
    run('./configure', '--prefix=' + str(prefix), '--with-ensurepip=install', cwd=source)
    run('make', '-j' + str(min(os.cpu_count() or 2, 6)), cwd=source)
    try:
        run('make', 'altinstall', cwd=source)
        run(exe, '-I', '-c', 'import tkinter, ssl, sqlite3, ctypes, venv, lzma, bz2')
    except BaseException:
        shutil.rmtree(prefix, ignore_errors=True)
        raise
    return exe


ARM_CHECK = """
import sys, importlib.metadata as metadata
if sys.version_info[:2] != (3, 10):
    raise RuntimeError('Python 3.10 required')
for pin in sys.argv[1:]:
    name, version = pin.split('==')
    if metadata.version(name) != version:
        raise RuntimeError('Environment requires ' + pin)
import tkinter, can, numpy, cv2, h5py, msgpack, PIL.ImageTk, pyrealsense2, av, pyarrow.parquet
av.codec.Codec('libx265', 'w')
av.codec.Codec('hevc', 'r')
av.codec.Codec('h264', 'r')
av.codec.Codec('mjpeg', 'r')
from piper_sdk.protocol.protocol_v3.piper_protocol_v3 import C_PiperParserV3
"""


def prepare_arm(dest, folder, user, home):
    account = pwd.getpwnam(user)
    if account.pw_uid == 0 or not home.samefile(account.pw_dir):
        raise ValueError('Expected target user and matching non-root home')
    base = home / 'piper_teleop_cat'
    active = base / '.venv-py310'
    pins = [line.strip() for line in REQUIREMENTS.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith('#')]

    def as_user(*cmd):
        # Never execute a user-writable interpreter or pip package as root.
        subprocess.run([str(arg) for arg in cmd], check=True, cwd=home, user=account.pw_uid,
                       group=account.pw_gid, extra_groups=[], env=dict(
                           HOME=str(home), USER=user, PATH='/usr/bin:/bin', LC_ALL='C.UTF-8',
                           PIP_CONFIG_FILE='/dev/null', PIP_DISABLE_PIP_VERSION_CHECK='1'))

    def check(venv):
        python = venv / 'bin/python'
        as_user(python, '-I', '-c', ARM_CHECK, *pins)
        as_user(python, '-I', '-m', 'pip', 'check')

    if active.exists() or active.is_symlink():
        try:
            check(active)
        except (subprocess.CalledProcessError, OSError) as error:
            raise RuntimeError('Existing ARM venv failed validation and was preserved: ' + str(active)) from error
        return
    exe = python310(folder, dest / '.piper-build/python')
    as_user('/usr/bin/mkdir', '-p', base)
    # A venv cannot safely be moved after installation (absolute shebangs).
    # Build at its final versioned path and publish a symlink only after checks.
    venv = base / ('.venv-py310-' + os.urandom(8).hex())
    as_user('/usr/bin/mkdir', '-m', '755', venv)
    try:
        as_user(exe, '-I', '-m', 'venv', venv)
        with tempfile.TemporaryDirectory(dir='/tmp') as td:
            temp = Path(td)
            temp.chmod(0o755)
            wheels = []
            for src in sorted((folder / 'wheels').glob('*.whl')):
                item = temp / src.name
                shutil.copyfile(src, item)
                item.chmod(0o644)
                wheels.append(item)
            if not wheels:
                raise RuntimeError('No ARM wheels found')
            as_user(venv / 'bin/python', '-I', '-m', 'pip', 'install',
                    '--no-index', '--no-deps', *wheels)
        check(venv)
        as_user('/usr/bin/ln', '-sT', venv.name, active)
    except BaseException:
        as_user('/usr/bin/python3', '-I', '-c', 'import sys, shutil; shutil.rmtree(sys.argv[1])', venv)
        raise


def prepare(args):
    if os.geteuid() != 0:
        raise PermissionError('Run prepare as root on the target machine')
    target = machine(args.role)
    if args.action == 'prepare':
        dest = args.destination.resolve()
        if not (dest / ('piper_wired_node' if args.role == 'cat' else 'piper_teleop_cat_door')).is_dir():
            raise ValueError('Stage the application source in --destination first')
    if args.offline:
        folder = args.offline_dir / args.role
        names = verify_bundle(folder, target, args.manifest_sha256)
        files = debs(folder / 'debs') if (folder / 'debs').exists() else []
        install_packages(names, files, offline=True)
    else:
        run('apt-get', 'update')
        names = packages(target)
        install_packages(names, debs(args.deb_dir), offline=False)
    if args.action == 'bootstrap':
        if args.role == 'arm':
            run('/usr/bin/python3', '-I', '-c', 'import tkinter, PIL.ImageTk')
        return

    def build(cache):
        if args.role == 'cat':
            if target.get('build_gs_usb'):
                from . import gsusb
                gsusb.build(cache, dest, target['kernel'])
            if target.get('camera') == 'dcxin':
                check_cat_hevc(args.user or 'cat')
                build_cat(dest, cache, target['kernel'], standard_uvc=True)
            else:
                build_cat(dest, cache, target['kernel'])
        else:
            prepare_arm(dest, cache, args.user or 'arm', args.home)

    if args.offline:
        build(folder)
    elif args.role == 'arm' and (args.home / 'piper_teleop_cat/.venv-py310').is_dir():
        # Validate the actual installed interpreter and every pinned dependency first.
        # prepare_arm never consumes a wheel when the existing venv is present.
        build(args.offline_dir)
    else:
        args.offline_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=args.offline_dir, prefix='online-' + args.role + '-') as td:
            assets(dict(target, packages=names), Path(td))
            build(Path(td))


def absolute(value):
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError('Expected absolute path')
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_subparsers(dest='action', required=True)
    for name in ('plan', 'bundle', 'bootstrap', 'prepare'):
        p = actions.add_parser(name)
        p.add_argument('--role', required=True, choices=('arm', 'cat'))
        p.add_argument('--deb-dir', type=absolute)
        if name in ('plan', 'bundle'):
            p.add_argument('--wifi-ap80', action='store_true', help='Include the optional ARM 80 MHz hotspot tools')
        if name != 'plan':
            p.add_argument('--offline-dir', type=absolute, required=True)
        if name == 'plan':
            p.add_argument('--output', type=absolute, required=True)
            p.add_argument('--apt-index', type=absolute, help='Temporary relayed Bullseye repository')
        elif name == 'bundle':
            p.add_argument('--plan', type=absolute, help='JSON from plan, default: resolve on this machine')
        else:
            p.add_argument('--offline', action='store_true')
            p.add_argument('--manifest-sha256', help='Expected SHA256 from the trusted bundle host')
            if name == 'prepare':
                p.add_argument('--destination', type=absolute, required=True)
                p.add_argument('--user', help='Target account (default: arm or cat, by role)')
                p.add_argument('--home', type=absolute, default=Path('/home/arm'))
    args = parser.parse_args(argv)
    if getattr(args, 'wifi_ap80', False) and args.role != 'arm':
        parser.error('--wifi-ap80 requires --role arm')
    if args.action == 'plan':
        args.output.write_text(json.dumps(plan(args.role, args.deb_dir, apt_index=args.apt_index,
                                               wifi_ap80=args.wifi_ap80), indent=2))
        print('plan SHA256:', digest(args.output))
    elif args.action == 'bundle':
        spec = (json.loads(args.plan.read_text()) if args.plan else
                plan(args.role, args.deb_dir, wifi_ap80=args.wifi_ap80))
        if spec['target']['role'] != args.role:
            parser.error('Wrong role in target plan')
        if args.wifi_ap80 and 'ap80' not in spec:
            parser.error('Recreate the ARM plan with --wifi-ap80')
        bundle(spec, args.offline_dir, args.deb_dir)
    else:
        if args.manifest_sha256 and not args.offline:
            parser.error('--manifest-sha256 requires --offline')
        if args.deb_dir and args.offline:
            parser.error('Include vendor debs during plan and bundle, not offline prepare')
        prepare(args)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as e:
        sys.exit('Dependency preparation failed: ' + str(e))
