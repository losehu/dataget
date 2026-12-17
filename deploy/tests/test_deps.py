"""No package manager, hardware, network or privileged command runs here."""
import io
import json
import shutil
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from deploy import deps


CAT = dict(role='cat', arch='arm64', release='22.04', kernel='6.1.84-rk3588')
DCXIN = dict(CAT, camera='dcxin')
BULLSEYE = dict(DCXIN, distro='debian', release='11', kernel='5.10.160')
ARM = dict(role='arm', arch='amd64', release='24.04', kernel='6.8-test')


class Dependencies(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.run = self.mock(deps, 'run')
        self.proc = self.mock(deps.subprocess, 'run')
        self.web = self.mock(deps, 'urlopen')
        self.web.side_effect = AssertionError('unexpected network attempt')

    def mock(self, obj, attr):
        p = patch.object(obj, attr)
        self.addCleanup(p.stop)
        return p.start()

    def test_role_dependencies(self):
        with patch.object(deps.shutil, 'which', return_value=None):
            arm = deps.packages(ARM)
            self.assertTrue(set('python3-tk python3-pil python3-pil.imagetk openssh-client sshfs tk-dev'.split())
                            <= set(arm))
            self.assertNotIn('python3.10-venv', arm)
            self.assertIn('python3.10-venv', deps.packages(dict(ARM, release='22.04')))
        cat = deps.packages(CAT)
        self.assertIn('librockchip-mpp-dev', cat)
        self.assertIn('linux-headers-' + CAT['kernel'], cat)
        self.assertNotIn('python3-pip', cat)
        self.assertNotIn('python3-h5py', cat)
        hevc = {'gstreamer1.0-tools', 'gstreamer1.0-rockchip1', 'gstreamer1.0-plugins-base',
                'gstreamer1.0-plugins-good', 'gstreamer1.0-plugins-bad'}
        self.assertTrue(hevc <= set(deps.packages(DCXIN)))
        self.assertFalse(hevc.intersection(cat))
        self.assertFalse(hevc.intersection(arm))
        self.assertNotIn('linux-headers-' + CAT['kernel'], deps.packages(DCXIN))
        self.assertNotIn('hostapd', arm)
        self.assertNotIn('hostapd', cat)
        self.assertNotIn('usb-modeswitch', arm)

    def test_ap80_tools_only_missing_on_arm(self):
        with patch.object(deps.os, 'access', return_value=True):
            deps.ensure_ap80('')
            deps.ensure_ap80('/unused/old/bundle')
        self.run.assert_not_called()
        with patch.object(deps.os, 'access', side_effect=[False, True, True, True]), \
                patch.object(deps, 'machine', return_value=ARM) as machine:
            deps.ensure_ap80('')
        machine.assert_called_once_with('arm')
        refresh, install = self.run.call_args_list
        self.assertEqual(refresh.args, ('apt-get', 'update'))
        self.assertEqual(install.args[-2:], ('install', 'hostapd'))
        self.assertIn('--no-upgrade', install.args)
        self.assertTrue(refresh.kwargs['capture'] and install.kwargs['capture'])
        with self.assertRaises(ValueError):
            deps.plan('cat', wifi_ap80=True)

    def test_only_aic_checks_and_installs_mode_switch_tool(self):
        def available(path, mode):
            return path != '/usr/sbin/usb_modeswitch' or self.run.called

        with patch.object(deps.os, 'access', side_effect=available) as access, \
                patch.object(deps, 'machine', return_value=ARM):
            deps.ensure_ap80('')
            self.run.assert_not_called()
            self.assertEqual(access.call_count, 2)
            deps.ensure_ap80('', aic=True)
            self.assertEqual(self.run.call_args.args[-2:], ('install', 'usb-modeswitch'))
            deps.ensure_ap80('/unused/old/bundle', aic=True)
            self.assertEqual(self.run.call_count, 2)

    def test_ap80_bundle_for_extension_only_and_regular_bootstrap(self):
        self.mock(deps.shutil, 'which').return_value = '/usr/bin/python3.10'
        def apt(*cmd, **kwargs):
            if 'hostapd' in cmd and '--print-uris' in cmd:
                self.assertIn('iw', cmd)
                self.assertNotIn('usb-modeswitch', cmd)
                return "'https://mirror.invalid/hostapd.deb' hostapd_1_amd64.deb 3 MD5Sum:no"
            if 'usb-modeswitch' in cmd and '--print-uris' in cmd:
                return ("'https://mirror.invalid/switch.deb' usb-modeswitch_1_amd64.deb 3 MD5Sum:no\n"
                        "'https://mirror.invalid/data.deb' usb-modeswitch-data_1_all.deb 3 MD5Sum:no")
            if cmd[0] == 'apt-cache':
                return '\n\n'.join(f'Package: {pkg}\nArchitecture: {arch}\nVersion: 1\nSHA256: ' + 'a'*64
                                    for pkg, arch in [('hostapd', 'amd64'), ('usb-modeswitch', 'amd64'),
                                                      ('usb-modeswitch-data', 'all')])
            if cmd[0] == 'dpkg-deb':
                return cmd[2].name.split('_')[0]
            return ''

        self.run.side_effect = apt
        with patch.object(deps, 'machine', return_value=ARM), patch.object(deps, 'assets'), \
                patch.object(deps, 'fetch_deb', side_effect=lambda row, path: path.write_bytes(b'deb')):
            plan = self.tmp/'target.json'
            deps.main(['plan','--role','arm','--wifi-ap80','--output',str(plan)])
            spec = json.loads(plan.read_text())
            self.assertEqual(spec['downloads'], [])
            self.assertEqual(spec['ap80'][0]['sha256'], 'a'*64)
            deps.main(['bundle','--role','arm','--plan',str(plan),'--offline-dir',str(self.tmp)])
            payload = self.tmp/'arm/ap80/hostapd_1_amd64.deb'
            self.assertTrue(payload.is_file())
            switch = (self.tmp/'arm/ap80/aic/usb-modeswitch_1_amd64.deb').resolve()
            data = switch.parent/'usb-modeswitch-data_1_all.deb'
            self.assertTrue(switch.is_file() and data.is_file())
            self.run.reset_mock()
            with patch.object(deps.os, 'geteuid', return_value=0):
                deps.main(['bootstrap','--role','arm','--offline-dir',str(self.tmp),'--offline'])
            self.assertFalse(any('hostapd' in str(c.args) for c in self.run.call_args_list))
            self.assertFalse(any('usb-modeswitch' in str(c.args) for c in self.run.call_args_list))
            self.run.reset_mock()
            with patch.object(deps.os, 'access', side_effect=[False, True, True, True]):
                deps.ensure_ap80(self.tmp)
            apt_cmd = self.run.call_args.args
            self.assertIn('Dir::Etc::sourcelist=/dev/null', apt_cmd)
            self.assertIn(payload.resolve(), apt_cmd)
            self.assertNotIn(switch, apt_cmd)
            self.assertNotIn(data, apt_cmd)
            self.assertFalse(any('update' in c.args for c in self.run.call_args_list))
            for missing_base in (False, True):
                self.run.reset_mock()
                with patch.object(deps.os, 'access', side_effect=[not missing_base, True, False] + [True]*3):
                    deps.ensure_ap80(self.tmp, aic=True)
                apt_cmd = self.run.call_args.args
                self.assertEqual(payload.resolve() in apt_cmd, missing_base)
                self.assertIn(switch, apt_cmd)
                self.assertIn(data, apt_cmd)
                self.assertIn('Dir::Etc::sourcelist=/dev/null', apt_cmd)
                self.assertFalse(any('update' in c.args for c in self.run.call_args_list))
            self.run.reset_mock()
            payload.write_bytes(b'changed')
            with patch.object(deps.os, 'access', return_value=False), self.assertRaisesRegex(ValueError,'changed'):
                deps.ensure_ap80(self.tmp)
            self.run.assert_not_called()

    def test_old_arm_bundle_only_needs_refresh_for_missing_ap80_tools(self):
        self.mock(deps.shutil, 'which').return_value = '/usr/bin/python3.10'
        with patch.object(deps, 'machine', return_value=ARM), patch.object(deps, 'assets'):
            self.run.return_value = ''
            spec = deps.plan('arm')
            self.assertNotIn('ap80', spec)
            deps.bundle(spec, self.tmp)
            self.assertEqual(deps.verify_bundle(self.tmp/'arm',ARM), spec['packages'])
            self.run.reset_mock()
            with patch.object(deps.os, 'access', return_value=False), self.assertRaisesRegex(RuntimeError, '80 MHz'):
                deps.ensure_ap80(self.tmp)
            with patch.object(deps.os, 'access', side_effect=[True, True, False]), \
                    self.assertRaisesRegex(RuntimeError, 'usb-modeswitch'):
                deps.ensure_ap80(self.tmp, aic=True)
            self.run.assert_not_called()

    def test_bullseye_plan_and_bundle_use_cat_runtime_without_ubuntu_binaries(self):
        self.run.side_effect = lambda *cmd, **kw: 'arm64' if cmd[0] == 'dpkg' else ''
        with patch.object(Path, 'read_text', return_value='ID=debian\nVERSION_ID="11"\n'), \
                patch.object(deps.platform, 'release', return_value='5.10.160'), \
                patch('deploy.cameras.dcxin_ports', return_value=['8-1.1', '8-1.2', '8-1.4']), \
                patch.object(deps, 'ffmpeg_tools_present', return_value=True):
            spec = deps.plan('cat')
        self.assertEqual(spec['target'], BULLSEYE)
        apt = self.run.call_args.args
        for pkg in ['libjpeg62-turbo-dev', 'libhdf5-103-1', 'python3-pil', 'python3-numpy',
                    'python3-msgpack', 'gstreamer1.0-rockchip1']:
            self.assertIn(pkg, apt)
        for pkg in ['libjpeg-turbo8-dev', 'linux-headers-5.10.160', 'python3-h5py', 'ffmpeg']:
            self.assertNotIn(pkg, apt)
        self.assertIn('--no-upgrade', apt)
        deps.bundle(spec, self.tmp)
        self.web.assert_not_called()
        with patch.object(deps, 'ffmpeg_tools_present', return_value=True):
            self.assertEqual(deps.verify_bundle(self.tmp/'cat', BULLSEYE), spec['packages'])
        with self.assertRaisesRegex(ValueError, 'release'):
            deps.verify_bundle(self.tmp/'cat', dict(DCXIN, kernel=BULLSEYE['kernel']))

    def test_bullseye_does_not_fall_back_to_realsense_or_allow_unrelated_hosts(self):
        self.run.return_value = 'arm64'
        with patch.object(Path, 'read_text', return_value='ID=debian\nVERSION_ID="11"\n'), \
                patch('deploy.cameras.dcxin_ports', return_value=[]):
            with self.assertRaisesRegex(RuntimeError, 'DCXIN'):
                deps.machine('cat')
            self.run.return_value = 'amd64'
            with self.assertRaisesRegex(RuntimeError, 'ARM'):
                deps.machine('arm')
        self.run.return_value = 'arm64'
        with patch.object(Path, 'read_text', return_value='ID=debian\nVERSION_ID="12"\n'), \
                patch('deploy.cameras.dcxin_ports', return_value=['8-1.1']):
            with self.assertRaisesRegex(RuntimeError, 'Debian 11'):
                deps.machine('cat')

    def test_dcxin_verify_native_hdf5_before_build(self):
        self.run.side_effect = subprocess.CalledProcessError(1, 'import native_hdf5')
        with patch.object(Path, 'is_file', return_value=True), self.assertRaises(subprocess.CalledProcessError):
            deps.build_cat(self.tmp, self.tmp, BULLSEYE['kernel'], standard_uvc=True)
        cmd = self.run.call_args.args
        self.assertEqual(cmd[:4], ('/usr/bin/python3', '-I', '-B', '-c'))
        self.assertIn('import native_hdf5', cmd[4])
        self.assertEqual(cmd[5], self.tmp/'piper_wired_node')
        self.assertFalse((self.tmp/'.piper-build/standard-uvc').exists())

    def test_preserve_vendor_ffmpeg_while_supporting_clean_images(self):
        with patch.object(deps, 'ffmpeg_tools_present', return_value=False):
            names = deps.packages(DCXIN)
            self.assertIn('ffmpeg', names)
            self.assertNotIn('ffmpeg', deps.packages(ARM))
            self.assertNotIn('ffmpeg', deps.packages(CAT))
            deps.bundle(dict(target=DCXIN, packages=names, vendor={}, downloads=[]), self.tmp)
            self.assertEqual(deps.verify_bundle(self.tmp/'cat', DCXIN), names)
        with patch.object(deps, 'ffmpeg_tools_present', return_value=True):
            names = deps.packages(DCXIN)
            self.assertNotIn('ffmpeg', names)
            with self.assertRaisesRegex(ValueError, 'regenerate'):
                deps.verify_bundle(self.tmp/'cat', DCXIN)
            self.run.return_value = 'ffmpeg'
            with self.assertRaisesRegex(ValueError, 'ffmpeg'):
                deps.apt_targets(names, [self.tmp/'ffmpeg.deb'])

    def test_dcxin_offline_and_online_check_hardware_as_target_user(self):
        self.run.return_value = ''
        stage = self.tmp / 'stage'
        (stage / 'piper_wired_node').mkdir(parents=True)
        args = ['prepare', '--role', 'cat', '--offline-dir', str(self.tmp), '--destination', str(stage)]
        with patch.object(deps.os, 'geteuid', return_value=0), patch.object(deps, 'machine', return_value=DCXIN), \
                patch.object(deps, 'build_cat') as build, patch.object(deps, 'check_cat_hevc') as check:
            spec = deps.plan('cat')
            self.assertIn('gstreamer1.0-rockchip1', self.run.call_args.args)
            deps.bundle(spec, self.tmp)
            self.assertEqual(deps.verify_bundle(self.tmp/'cat', DCXIN), deps.packages(DCXIN))
            deps.main([*args, '--offline', '--user', 'board'])
            check.assert_called_once_with('board')
            build.assert_called_once_with(stage.resolve(), self.tmp/'cat', CAT['kernel'], standard_uvc=True)
            self.assertIn('gstreamer1.0-rockchip1', self.run.call_args.args)
            self.assertIn('Dir::Etc::sourcelist=/dev/null', self.run.call_args.args)
            check.reset_mock()
            build.reset_mock()
            check.side_effect = RuntimeError('mpph265enc unavailable')
            with self.assertRaisesRegex(RuntimeError, 'mpph265enc'):
                deps.main(args)
            check.assert_called_once_with('cat')
            build.assert_not_called()
            self.assertIn('gstreamer1.0-rockchip1', self.run.call_args.args)
            manifest = self.tmp/'cat/manifest.json'
            data = json.loads(manifest.read_text())
            data['packages'].remove('gstreamer1.0-rockchip1')
            manifest.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, 'regenerate'):
                deps.verify_bundle(self.tmp/'cat', DCXIN)

    def test_hevc_probe_checks_individual_elements_and_device_as_service_user(self):
        account = SimpleNamespace(pw_uid=1123, pw_gid=1124, pw_dir='/home/board')
        with patch.object(deps.pwd, 'getpwnam', return_value=account), \
                patch.object(deps.grp, 'getgrnam', return_value=SimpleNamespace(gr_gid=44)):
            self.proc.return_value = SimpleNamespace(stdout='Bitstream filters:\nhevc_metadata\n')
            deps.check_cat_hevc('board')
            commands = [call.args[0] for call in self.proc.call_args_list]
            self.assertIn(['/usr/bin/test', '-r', '/dev/mpp_service'], commands)
            self.assertIn(['/usr/bin/test', '-w', '/dev/mpp_service'], commands)
            self.assertIn(['/usr/bin/gst-launch-1.0', '--version'], commands)
            self.assertEqual([cmd[1:] for cmd in commands if cmd[0] == '/usr/bin/gst-inspect-1.0'],
                             [[name] for name in deps.HEVC_ELEMENTS])
            self.assertTrue({'fdsrc', 'jpegparse', 'capssetter', 'mppjpegdec', 'mpph265enc', 'h265parse',
                             'fdsink'} <= set(deps.HEVC_ELEMENTS))
            self.assertIn(['/usr/bin/ffprobe', '-version'], commands)
            self.assertIn(['/usr/bin/ffmpeg', '-hide_banner', '-bsfs'], commands)
            for call in self.proc.call_args_list:
                self.assertEqual(call.kwargs['user'], 1123)
                self.assertEqual(call.kwargs['group'], 1124)
                self.assertEqual(call.kwargs['extra_groups'], [44])

            def fail_encoder(cmd, **kwargs):
                if cmd == ['/usr/bin/gst-inspect-1.0', 'mpph265enc']:
                    raise subprocess.CalledProcessError(1, cmd, stderr='No such element')
                return SimpleNamespace(stdout='')

            self.proc.return_value = SimpleNamespace(stdout='other_hevc_metadata')
            with self.assertRaisesRegex(RuntimeError, 'hevc_metadata'):
                deps.check_cat_hevc('board')
            self.proc.side_effect = fail_encoder
            with self.assertRaisesRegex(RuntimeError, 'mpph265enc.*No such element'):
                deps.check_cat_hevc('board')
            account.pw_uid = 0
            with self.assertRaisesRegex(ValueError, 'non-root'):
                deps.check_cat_hevc('root')

    def test_sha_from_target_index_not_weak_apt_output(self):
        text = """Reading package lists
'https://mirror.invalid/pool/test_1.0_arm64.deb' test_2%3a1.0_arm64.deb 53 MD5Sum:bad
'file:/tmp/vendor.deb' vendor_1_arm64.deb 30 MD5Sum:a
"""
        self.run.return_value = 'Package: test\nArchitecture: arm64\nVersion: 2:1.0\nSHA256: ' + '0' * 64
        result = deps.apt_downloads(text, [Path('/tmp/vendor.deb').resolve()])
        self.assertEqual(result, [dict(name='test_2%3a1.0_arm64.deb',
                                      url='https://mirror.invalid/pool/test_1.0_arm64.deb',
                                      sha256='0' * 64)])
        self.run.assert_called_once_with('apt-cache', 'show', 'test=2:1.0', capture=True)
        self.run.return_value = 'Package: test\n'
        with self.assertRaisesRegex(RuntimeError, 'SHA256'):
            deps.apt_downloads(text, [Path('/tmp/vendor.deb').resolve()])
        with self.assertRaisesRegex(ValueError, 'local apt'):
            deps.apt_downloads(text)

    def test_relay_index_mirror_retry_and_no_relay_when_not_needed(self):
        board = Mock(stage='/var/tmp/stage')
        board.py.return_value = '0'
        self.assertEqual(deps.relay_index(board, Mock()), [])
        board.transfer.assert_not_called()
        board.py.return_value = '1'
        release = 'Codename: bullseye\nSHA256:\n ' + 'a' * 64 + '  13 ' + deps.BULLSEYE_PACKAGES + '\n'

        def fake_fetch(url, path, sha=None):
            if url.startswith(deps.BULLSEYE_MIRRORS[0]):
                raise OSError('offline')
            self.assertTrue(url.startswith(deps.BULLSEYE_MIRRORS[1]))
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.name == 'InRelease':
                path.write_text(release)
            else:
                self.assertEqual(sha, 'a' * 64)
                path.write_bytes(b'Packages data')

        def transfer(root, paths):
            self.assertEqual(set(paths), {Path('bullseye/mirror'), Path('bullseye/dists/bullseye/InRelease'),
                                          Path('bullseye/dists/bullseye') / deps.BULLSEYE_PACKAGES})
            self.assertEqual((root/'bullseye/mirror').read_text(), deps.BULLSEYE_MIRRORS[1])

        board.transfer.side_effect = transfer
        with patch.object(deps, 'fetch', side_effect=fake_fetch):
            self.assertEqual(deps.relay_index(board, Mock()), ['--apt-index', board.stage+'/bullseye'])
        board.transfer.assert_called_once()

    def test_isolated_apt_verifies_before_planning_and_uses_same_lists_for_hashes(self):
        index = self.tmp.resolve() / 'bullseye'
        index.mkdir()
        mirror = deps.BULLSEYE_MIRRORS[0]
        (index/'mirror').write_text(mirror)
        filename = 'pool/main/x/xxx/xxx_1.0_arm64.deb'
        sha = 'b' * 64
        roots = []

        def apt(*cmd, **kwargs):
            opts = dict(arg.split('=', 1) for arg in cmd if '=' in arg)
            self.assertEqual(opts['Dir::Etc::sourceparts'], '-')
            rules = Path(cmd[cmd.index('-c')+1]).read_text().splitlines()
            for suffix in ['', '-icons-small', '-icons', '-icons-hidpi', '-icons-large', '-icons-large-hidpi']:
                self.assertIn('#clear Acquire::IndexTargets::deb::DEP-11' + suffix + ';', rules)
            self.assertIn('#clear APT::Update::Post-Invoke-Success;', rules)
            sources = Path(opts['Dir::Etc::sourcelist']).read_text()
            self.assertIn('signed-by=/usr/share/keyrings/debian-archive-keyring.gpg', sources)
            self.assertNotIn('trusted=yes', sources)
            self.assertIn(index.as_uri(), sources)
            lists = Path(opts['Dir::State::lists'])
            self.assertNotEqual(lists, Path('/var/lib/apt/lists'))
            if 'update' in cmd:
                roots.append(lists)
                (lists/'repo_dists_bullseye_main_binary-arm64_Packages.lz4').touch()
                return ''
            self.assertEqual(roots, [lists])
            if cmd[0] == 'apt-cache':
                return 'Package: xxx\nVersion: 1.0\nArchitecture: arm64\nSHA256: ' + sha
            return f"'file:{index}/{filename}' xxx_1.0_arm64.deb 200 MD5Sum:no\n"

        self.run.side_effect = apt
        with patch.object(deps, 'machine', return_value=BULLSEYE):
            result = deps.plan('cat', apt_index=index)
        self.assertFalse(roots[0].exists())
        self.assertEqual(result['downloads'], [dict(url=mirror+'/'+filename, name='xxx_1.0_arm64.deb', sha256=sha)])
        self.assertEqual(self.run.call_count, 3)
        self.run.reset_mock()
        self.run.side_effect = subprocess.CalledProcessError(100, 'apt-get update')
        with patch.object(deps, 'machine', return_value=BULLSEYE), self.assertRaises(subprocess.CalledProcessError):
            deps.plan('cat', apt_index=index)
        self.run.assert_called_once()
        with patch.object(deps, 'machine', return_value=DCXIN), self.assertRaisesRegex(ValueError, 'Debian'):
            deps.plan('cat', apt_index=index)
        with self.assertRaisesRegex(ValueError, 'local apt'):
            deps.apt_downloads(f"'file:{index}/pool/main/../../../x.deb' x_1_arm64.deb 10",
                               index=index, mirror=mirror)

    def test_debian_package_fallback_keeps_hash_no_other_origin_redirected(self):
        path = '/pool/main/x/xxx/xxx_1.0_arm64.deb'
        row = dict(url=deps.BULLSEYE_MIRRORS[0] + path, sha256='c'*64)
        with patch.object(deps, 'fetch', side_effect=[OSError(), ValueError(), None]) as fetch:
            deps.fetch_deb(row, self.tmp/'xxx.deb')
            self.assertEqual([call.args for call in fetch.call_args_list], [
                (mirror + path, self.tmp/'xxx.deb', row['sha256']) for mirror in deps.BULLSEYE_MIRRORS])
        with patch.object(deps, 'fetch', side_effect=OSError()) as fetch, self.assertRaises(OSError):
            deps.fetch_deb(dict(row, url='https://example.invalid/' + path), self.tmp/'xxx.deb')
        fetch.assert_called_once()

    def test_target_plan_is_local_only(self):
        self.run.return_value = '0 upgraded, 0 newly installed'
        with patch.object(deps, 'machine', return_value=CAT):
            result = deps.plan('cat')
        self.assertEqual(result['target'], CAT)
        self.assertEqual(result['downloads'], [])
        args = self.run.call_args.args
        self.assertIn('--print-uris', args)
        self.assertIn('--download-only', args)
        self.assertNotIn('update', args)
        self.web.assert_not_called()

    def test_integrity_and_failure_are_atomic(self):
        self.web.side_effect = [io.BytesIO(b'tampered')]
        target = self.tmp / 'asset'
        target.write_bytes(b'original')
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            deps.fetch('https://mirror.invalid/test', target, '0' * 64)
        self.assertEqual(target.read_bytes(), b'original')
        spec = dict(target=CAT, packages=deps.packages(CAT), vendor={}, downloads=[])
        with patch.object(deps, 'assets', side_effect=OSError('missing wheel')):
            with self.assertRaises(OSError):
                deps.bundle(spec, self.tmp)
        self.assertFalse((self.tmp / 'cat').exists())
        spec['downloads'] = [dict(name='../bad.deb', sha256='a' * 64)]
        with self.assertRaisesRegex(ValueError, 'Invalid apt'):
            deps.bundle(spec, self.tmp)

    def make_bundle(self):
        spec = dict(target=CAT, packages=deps.packages(CAT), vendor={}, downloads=[])
        with patch.object(deps, 'assets', side_effect=lambda _, d: (d / 'fake').write_bytes(b'payload')):
            deps.bundle(spec, self.tmp)
        return self.tmp / 'cat'

    def test_offline_wrong_kernel_tampering_and_replacement(self):
        folder = self.make_bundle()
        fingerprint = deps.digest(folder / 'manifest.json')
        self.assertEqual(deps.verify_bundle(folder, CAT, fingerprint), deps.packages(CAT))
        with self.assertRaisesRegex(ValueError, 'kernel'):
            deps.verify_bundle(folder, dict(CAT, kernel='wrong'))
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            deps.verify_bundle(folder, CAT, '0' * 64)
        (folder / 'fake').write_text('bad')
        with self.assertRaisesRegex(ValueError, 'changed'):
            deps.verify_bundle(folder, CAT)
        (folder / 'link').symlink_to(folder / 'fake')
        with self.assertRaisesRegex(ValueError, 'symlinks'):
            deps.verify_bundle(folder, CAT)

    def test_offline_prepare_disables_sources_and_never_updates(self):
        self.make_bundle()
        (self.tmp / 'stage/piper_wired_node').mkdir(parents=True)
        args = ['prepare', '--role', 'cat', '--offline', '--offline-dir', str(self.tmp),
                '--destination', str(self.tmp / 'stage')]
        with patch.object(deps.os, 'geteuid', return_value=0), patch.object(deps, 'machine', return_value=CAT), \
                patch.object(deps, 'build_cat') as build:
            deps.main(args)
            build.assert_called_once_with((self.tmp / 'stage').resolve(), self.tmp / 'cat', CAT['kernel'])
        self.web.assert_not_called()
        self.assertEqual(self.run.call_count, 1)
        apt = self.run.call_args.args
        self.assertIn('Dir::Etc::sourceparts=-', apt)
        self.assertIn('Dir::Etc::sourcelist=/dev/null', apt)
        self.assertNotIn('update', apt)
        self.assertIn('--no-remove', apt)
        self.assertNotIn('--no-upgrade', apt)

    def test_bootstrap_installs_system_gui_without_build(self):
        args = ['bootstrap', '--role', 'arm', '--offline-dir', str(self.tmp)]
        with patch.object(deps.os, 'geteuid', return_value=0), patch.object(deps, 'machine', return_value=ARM), \
                patch.object(deps, 'assets') as assets:
            deps.main(args)
        assets.assert_not_called()
        self.assertIn('python3-pil.imagetk', self.run.call_args_list[1].args)
        self.assertIn('import tkinter, PIL.ImageTk', self.run.call_args_list[-1].args)

    def test_sdk_and_upstream_pins_in_deploy_sources(self):
        with patch.object(deps, 'fetch') as fetch:
            deps.assets(CAT, self.tmp)
        self.assertEqual(fetch.call_count, 13)
        for call in fetch.call_args_list:
            url, path, sha = call.args
            self.assertTrue(url.startswith('https://'))
            self.assertRegex(sha, '^[0-9a-f]{64}$')
            self.assertTrue(path.is_relative_to(self.tmp))
        self.assertIn('aarch64.whl', fetch.call_args_list[0].args[1].name)
        outputs = deps.system_files('cat', self.tmp)
        self.assertEqual(len(outputs), 6)
        self.assertEqual(outputs['/opt/piper-cat-rgb-uvc/piper_uvc.ko'][1], 0o600)
        self.assertEqual(outputs['/opt/piper-camera-monitor/uvc-work'][1], 0o755)
        self.assertEqual(deps.system_files('arm', self.tmp), {})

    def test_cat_relay_contains_build_and_runtime_files(self):
        from deploy import layout, transport

        remote = self.tmp / 'remote'
        for rel in transport.deploy_files():
            if rel.parts[0] in ('deploy', 'cat'):
                (remote / rel.parent).mkdir(parents=True, exist_ok=True)
                shutil.copyfile(deps.ROOT / rel, remote / rel)
        self.assertFalse((remote / 'arm').exists())
        for rel in ('uvc-driver/piper_uvc.patch', 'uvc-driver/upstream.sha256',
                    'uvc-driver/build_piper_uvc.sh', 'uvc-driver/camera_bindings.py',
                    'uvc-driver/piper-cat-rgb-uvc.service', 'system-config/etc/init.d/.usb_config',
                    'system-config/opt/piper-camera-monitor/src/uvc_work.c',
                    'system-config/opt/piper-camera-monitor/src/build.sh',
                    'system-config/opt/piper-camera-monitor/src/usb_status.c',
                    'system-config/opt/piper-camera-monitor/src/bulk_queue_probe.c'):
            self.assertTrue((remote / 'cat' / rel).is_file(), rel)
        stage, home = self.tmp / 'stage', self.tmp / 'home'
        with patch.object(layout, 'ROOT', remote):
            layout.stage_sources('cat', stage)
        node = stage / 'piper_wired_node'
        for rel in ('tools/realsense_sdk_wheel.json', 'tools/unpack_realsense_sdk.py', 'hardware_hevc.py',
                    'native_hdf5.py', 'v4l2_capture.c', 'build_v4l2_capture.sh'):
            self.assertTrue((node / rel).is_file(), rel)
        extension = node / 'tools/realsense_sdk/pyrealsense2/ext.so'
        extension.parent.mkdir(parents=True)
        extension.write_bytes(b'extension')
        (node / 'v4l2_capture').write_bytes(b'capture')
        plan = dict(arm_user='arm', cat_user='cat', arm_home='/home/arm', cat_home='/home/cat',
                    arm_uid=1000, arm_gid=1000, base=False)
        with patch.object(layout, 'configs', return_value=({}, {})):
            outputs = {path.relative_to(home): (value, mode)
                       for path, value, mode in layout.application('cat', plan, home, stage)}
        self.assertEqual(outputs[extension.relative_to(stage)][0], extension)
        self.assertEqual(outputs[Path('piper_wired_node/v4l2_capture')][1], 0o755)
        self.assertIn(Path('piper_wired_node/hardware_hevc.py'), outputs)
        self.assertIn(Path('piper_archive/archive_serve.py'), outputs)

    def test_cat_build_and_driver_kernel_validation(self):
        sdk = json.loads(deps.SDK.read_text())
        assets = self.tmp / 'cache'
        (assets / 'upstream').mkdir(parents=True)
        (assets / sdk['filename']).write_bytes(b'sdk')
        checksums = {sdk['filename']: sdk['sha256']}
        for _, name, sha in deps.upstream():
            checksums[name] = sha
            (assets / 'upstream' / name).write_bytes(b'source')

        original_is_file = Path.is_file

        def simulate_file(p):
            return str(p).startswith(('/lib/modules/', '/usr/include/')) or original_is_file(p)

        def tool(*cmd, **kwargs):
            if cmd[0] == 'modinfo':
                return module_kernel + ' SMP'
            if cmd[0] == 'ldd':
                return 'librockchip_mpp.so libjpeg.so'
            if cmd[0] == 'sh':
                script = cmd[1]
                if script.name == 'build_piper_uvc.sh':
                    self.assertEqual(kwargs['env']['PIPER_OFFLINE'], '1')
                    (script.parent / 'build').mkdir()
                    (script.parent / 'build/piper_uvc.ko').write_bytes(b'ko')
                elif script.name == 'build_v4l2_capture.sh':
                    (script.parent / 'v4l2_capture').write_bytes(b'mpp')
                elif script.name == 'build.sh':
                    for item in ('uvc-work', 'usb_status', 'bulk_queue_probe'):
                        (script.parents[1] / item).write_bytes(b'probe')

        self.run.side_effect = tool
        with patch.object(Path, 'is_file', simulate_file), \
                patch.object(deps, 'digest', side_effect=lambda p: checksums[p.name]):
            stage = self.tmp / 'success'
            (stage / 'piper_wired_node/tools').mkdir(parents=True)
            module_kernel = CAT['kernel']
            deps.build_cat(stage, assets, CAT['kernel'])
            self.assertTrue((stage / 'piper_wired_node/v4l2_capture').is_file())
            self.assertFalse((stage / 'piper_wired_node/tools' / sdk['filename']).exists())
            self.assertTrue(all(path.exists() for path, _ in deps.system_files('cat', stage).values()))
            stage = self.tmp / 'invalid'
            (stage / 'piper_wired_node/tools').mkdir(parents=True)
            module_kernel = 'another-kernel'
            with self.assertRaisesRegex(RuntimeError, 'does not match'):
                deps.build_cat(stage, assets, CAT['kernel'])
            self.assertFalse((stage / 'piper_wired_node/v4l2_capture').exists())

    def test_wheel_download_targets_cp310_not_local_python(self):
        with patch.object(deps.platform, 'machine', return_value='x86_64'), \
                patch.object(deps.sys, 'platform', 'linux'):
            deps.assets(dict(ARM, packages=[]), self.tmp)
        args = self.run.call_args.args
        for key in ['download', '--no-deps', '--only-binary=:all:', '3.10', 'cp310', 'manylinux2014_x86_64']:
            self.assertIn(key, args)
        self.assertEqual(args[args.index('--timeout')+1], '100')

    def test_wheel_download_retries_only_timeout_in_same_directory(self):
        def fail(*args, **kwargs):
            if '--index-url' not in args:
                kwargs['stderr'].write(detail)
                raise subprocess.CalledProcessError(1, 'pip')

        self.run.side_effect = fail
        with patch.object(deps.platform, 'machine', return_value='x86_64'), \
                patch.object(deps.sys, 'platform', 'linux'), patch.object(deps.sys, 'stderr', io.StringIO()):
            detail = 'ReadTimeoutError: Read timed out.'
            deps.assets(dict(ARM, packages=[]), self.tmp)
            first, second = self.run.call_args_list
            self.assertIn(self.tmp/'wheels', first.args)
            self.assertEqual(second.args, (*first.args, '--index-url', 'https://pypi.tuna.tsinghua.edu.cn/simple'))
            self.run.reset_mock()
            detail = 'No matching distribution found'
            with self.assertRaises(subprocess.CalledProcessError):
                deps.assets(dict(ARM, packages=[]), self.tmp)
            self.run.assert_called_once()

    def test_existing_venv_never_modified(self):
        active = self.tmp / 'piper_teleop_cat/.venv-py310'
        active.mkdir(parents=True)
        account = SimpleNamespace(pw_uid=1123, pw_gid=1124, pw_dir=self.tmp)
        self.proc.side_effect = subprocess.CalledProcessError(1, 'pip check')
        with patch.object(deps.pwd, 'getpwnam', return_value=account):
            with self.assertRaisesRegex(RuntimeError, 'preserved'):
                deps.prepare_arm(self.tmp, self.tmp, 'operator', self.tmp)
        self.assertTrue(active.is_dir())
        self.assertEqual(self.proc.call_count, 1)
        self.assertEqual(self.proc.call_args.kwargs['user'], 1123)
        self.run.assert_not_called()

    def test_fresh_venv_published_after_checks(self):
        (self.tmp / 'wheels').mkdir()
        (self.tmp / 'wheels/dep.whl').write_bytes(b'wheel')
        account = SimpleNamespace(pw_uid=1123, pw_gid=1124, pw_dir=self.tmp)
        with patch.object(deps.pwd, 'getpwnam', return_value=account), \
                patch.object(deps, 'python310', return_value=Path('/opt/python3.10')):
            deps.prepare_arm(self.tmp, self.tmp, 'operator', self.tmp)
        commands = [call.args[0] for call in self.proc.call_args_list]
        self.assertEqual(commands[-1][0], '/usr/bin/ln')
        self.assertEqual(commands[-2][-2:], ['pip', 'check'])
        self.assertTrue(any('--no-index' in cmd and '--no-deps' in cmd for cmd in commands))
        self.assertTrue(all(call.kwargs['user'] == 1123 for call in self.proc.call_args_list))


if __name__ == '__main__':
    unittest.main()
