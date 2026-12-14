"""No package manager, hardware, network or privileged command runs here."""
import io
import json
import shutil
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from deploy import deps


CAT = dict(role='cat', arch='arm64', release='22.04', kernel='6.1.84-rk3588')
DCXIN = dict(CAT, camera='dcxin')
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
        for key in ['download', '--only-binary=:all:', '3.10', 'cp310', 'manylinux2014_x86_64']:
            self.assertIn(key, args)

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
