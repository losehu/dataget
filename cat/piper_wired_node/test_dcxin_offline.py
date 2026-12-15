"""No devices or SDK required. Run from cat/piper_wired_node with python3 -B test_dcxin_offline.py."""
from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from camera_usb import dcxin_port, require_usb3, usb_status
from local_capture import LocalCameras
import wired_video_node as video


def dcxin(port, name='cam0'):
    ident = 'dcxin-' + port
    return dict(name=name, identity_method='uvc_port', usb_path=port, usb_vid='1bcf',
                usb_pid='2d50', serial=ident, factory_serial=ident, pixel_format='MJPG')


class CaptureBuildTests(unittest.TestCase):
    def test_native_and_extracted_jpeg_abis(self):
        # Exercise the real shell branches without relying on host JPEG or MPP.
        script = Path(__file__).with_name('build_v4l2_capture.sh').read_text()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            build = root/'build.sh'
            build.write_text(script.replace('/usr/include/jpeglib.h', 'system-jpeglib.h'))
            gcc = root/'gcc'
            gcc.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > flags\ntouch v4l2_capture.new\n')
            gcc.chmod(0o755)
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ['PATH'])
            link = root/'jpegdev/usr/lib/aarch64-linux-gnu/libjpeg.so'
            link.parent.mkdir(parents=True)
            for name, flag in [('libjpeg.so.62.3.0', '-l:libjpeg.so.62'),
                               ('libjpeg.so.8', '-l:libjpeg.so.8'), (None, '-ljpeg')]:
                with self.subTest(abi=name):
                    if name:
                        link.unlink(missing_ok=True)
                        link.symlink_to(name)
                    else:
                        (root/'system-jpeglib.h').touch()
                    subprocess.run(['sh', str(build)], check=True, env=env, capture_output=True)
                    args = (root/'flags').read_text().splitlines()
                    self.assertEqual(args[-2:], [flag, '-lrockchip_mpp'])
                    self.assertIn('-DPIPER_MPP', args)
                    subprocess.run(['sh', str(build), '--dcxin'], check=True, env=env, capture_output=True)
                    native = (root/'flags').read_text().splitlines()
                    self.assertEqual(native, [a for a in args if a not in ('-DPIPER_MPP', '-lrockchip_mpp')])
            typo = subprocess.run(['sh', str(build), '--dcxin-typo'], env=env, capture_output=True)
            self.assertEqual(typo.returncode, 2)

    @unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('gcc') and
                         Path('/usr/include/jpeglib.h').exists(), 'requires Linux V4L2 and libjpeg headers')
    def test_native_binary_accepts_probe_and_mjpeg_without_mpp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('build_v4l2_capture.sh', 'v4l2_capture.c'):
                shutil.copyfile(Path(__file__).with_name(name), root/name)
            subprocess.run(['sh', str(root/'build_v4l2_capture.sh'), '--dcxin'], check=True)
            helper = root/'v4l2_capture'
            linked = subprocess.check_output(['ldd', helper], text=True)
            self.assertNotIn('librockchip_mpp', linked)
            self.assertNotIn('not found', linked)
            # A nonexistent device exercises argument parsing without opening a camera.
            missing = str(root/'absent')
            for args in (['--probe', missing], [missing, '1280', '720', '30', '--mjpeg']):
                result = subprocess.run([helper, *args], capture_output=True)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b'open camera', result.stderr)


class UsbTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cameras = [dcxin('2-1.1'), dcxin('2-1.4', 'cam1')]
        for number, camera in enumerate(self.cameras):
            port = camera['usb_path']
            usb = self.root/'bus/usb/devices'/port
            usb.mkdir(parents=True)
            for name, value in [('idVendor','1bcf'), ('idProduct','2d50'),
                                ('serial','01.00.000'), ('speed','5000')]:
                (usb/name).write_text(value + '\n')
            iface = usb/(port + ':1.0')
            iface.mkdir()
            (iface/'driver').symlink_to(self.root/'drivers/uvcvideo')
            for i in (number * 2, number * 2 + 1):
                node = self.root/'class/video4linux'/('video%d' % i)
                node.mkdir(parents=True)
                (node/'device').symlink_to(iface)

    def test_matching_ports_and_metadata_nodes(self):
        def probe(args, **kwargs):
            capture = args[-1] in ('/dev/video0','/dev/video2')
            return subprocess.CompletedProcess(args, 0, json.dumps(dict(capture=capture, formats=['MJPG'])))
        resolve = video._dcxin_device
        with patch.object(video.subprocess, 'run', side_effect=probe), \
             patch.object(video, 'factory_identities', side_effect=AssertionError), \
             patch.object(video, '_dcxin_device', side_effect=lambda camera: resolve(camera, self.root)):
            paths = [video.camera_device(c) for c in self.cameras]
        self.assertEqual(paths, ['/dev/video0', '/dev/video2'])
        for path, camera in zip(paths, self.cameras):
            info = usb_status(path, self.root, camera=camera)
            self.assertEqual(info['usb_path'], camera['usb_path'])
            self.assertEqual(info['usb_serial'], '01.00.000')
        with self.assertRaises(RuntimeError):
            usb_status(paths[1], self.root, camera=self.cameras[0])

    def test_wrong_hardware_and_duplicate_capture_nodes(self):
        c = self.cameras[0]
        result = subprocess.CompletedProcess([], 0, '{"capture":true,"formats":["MJPG"]}')
        with patch.object(video.subprocess, 'run', return_value=result):
            with self.assertRaisesRegex(RuntimeError, '实际 2'):
                video._dcxin_device(c, self.root)
            result.stdout = '{"capture":true,"formats":["YUYV"]}'
            with self.assertRaisesRegex(RuntimeError, '实际 0'):
                video._dcxin_device(c, self.root)
        (self.root/'bus/usb/devices/2-1.1/idProduct').write_text('0000')
        with self.assertRaisesRegex(RuntimeError, 'DCXIN'):
            video._dcxin_device(c, self.root)

    def test_tampered_bindings(self):
        c = self.cameras[0]
        for changes in [dict(serial='01.00.000'), dict(factory_serial='dcxin-2-1.4'),
                        dict(usb_path='../2-1.1'), dict(usb_vid='8086'), dict(pixel_format='YUYV')]:
            with self.assertRaises(ValueError):
                dcxin_port(dict(c, **changes))
        with self.assertRaisesRegex(ValueError, '重复'):
            LocalCameras(dict(cameras=[c, dict(c,name='cam1')], width=1280,height=720,fps=30))
        with self.assertRaisesRegex(RuntimeError, 'USB 3'):
            require_usb3({'cam0': {'usb_speed_mbps': 480}}, dict(cameras=[c], require_usb3=True))


class Child:
    def __init__(self, stamp, payload):
        self.done = threading.Event()
        self.stdout = self
        self.body = io.BytesIO(('%d %.9f 17 8192\n' % (len(payload), stamp)).encode() + payload)

    def fileno(self):
        raise OSError

    def readline(self, size):
        line = self.body.readline(size)
        if not line:
            self.done.wait(1)
        return line

    def read(self, size):
        return self.body.read(size)

    def poll(self):
        return 0 if self.done.is_set() else None

    def terminate(self):
        self.done.set()

    def wait(self, timeout):
        self.done.wait(timeout)


class FrameTests(unittest.TestCase):
    def test_native_stream_and_legacy(self):
        for count, width, height, flag in ((2,1280,720,'--mjpeg'), (3,1920,1080,'--mjpeg'),
                                          (2,1920,1200,'--mjpeg'), (3,640,480,'--jpeg')):
            devices = [dcxin('2-1.%d' % (i+1), 'cam%d' % i) if flag == '--mjpeg'
                       else dict(name='cam%d' % i) for i in range(count)]
            cfg = dict(width=width, height=height, fps=30, cameras=devices)
            payload = b'\xff\xd8\x00\xff\xd9'
            with self.subTest(width=width,height=height), ExitStack() as stack:
                stamp = time.monotonic()
                sdk = stack.enter_context(patch.object(video, 'factory_identities', return_value={}))
                stack.enter_context(patch.object(video, 'camera_device', return_value='/dev/video1'))
                stack.enter_context(patch('local_capture.usb_status', side_effect=lambda device,camera: dict(
                    usb_path=camera.get('usb_path'), usb_serial='01.00.000', usb_speed_mbps=5000)))
                command = stack.enter_context(patch('local_capture.subprocess.Popen',
                    side_effect=lambda *a, **kw: Child(stamp, payload)))
                live = LocalCameras(cfg)
                stack.callback(live.close)
                deadline = time.monotonic() + .15
                while not all(live.buffers.values()) and time.monotonic() < deadline:
                    time.sleep(.001)
                frames = live.latest()
                self.assertEqual(len(frames), count)
                self.assertEqual([c.args[0][-1] for c in command.call_args_list], [flag] * count)
                for c in devices:
                    frame = frames[c['name']]
                    self.assertEqual(frame['jpeg'], payload)
                    self.assertAlmostEqual(frame['t'], stamp, places=7)
                    self.assertTrue(frame['clock_valid'])
                    if flag == '--mjpeg':
                        self.assertEqual(frame['factory_serial'], c['factory_serial'])
                        self.assertEqual(frame['capture_pixel_format'], 'MJPG')
                        self.assertEqual(frame['usb_serial'], '01.00.000')
                self.assertEqual(sdk.call_count, int(flag == '--jpeg'))

    @unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('cc') and
                         Path('/usr/include/jpeglib.h').exists(), 'requires Linux V4L2 and libjpeg headers')
    def test_native_jpeg_parser(self):
        with tempfile.TemporaryDirectory() as work:
            exe = str(Path(work)/'parser')
            source = r"""
            #define main capture_main
            #include "v4l2_capture.c"
            #undef main
            #include <assert.h>
            int main(void) {
                unsigned char pixels[8*8*2] = {0}, *encoded = NULL;
                size_t n = encode_software(pixels, 8, 8, &encoded);
                assert(native_jpeg_size(encoded, n, 8, 8) == n);
                assert(!native_jpeg_size(encoded, n, 8, 9));
                assert(!native_jpeg_size(encoded, n-1, 8, 8));
                unsigned char *padded = calloc(n+2, 1);
                memcpy(padded, encoded, n);
                assert(native_jpeg_size(padded, n+2, 8, 8) == n);
                padded[4] = 255;
                assert(!native_jpeg_size(padded, n+2, 8, 8));
                free(padded); free(encoded);
                return 0;
            }"""
            subprocess.run(['cc', '-Wall', '-Wextra', '-x', 'c', '-', '-ljpeg', '-o', exe],
                           cwd=Path(__file__).resolve().parent, input=source, text=True, check=True)
            subprocess.run([exe], check=True)


if __name__ == '__main__':
    unittest.main()
