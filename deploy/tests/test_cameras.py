"""Offline camera enrollment with a fake RealSense SDK, sysfs tree and preview pipes."""
import base64
import copy
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from deploy import cameras

ROOT = Path(__file__).resolve().parents[2]
CAT = ROOT / 'cat/piper_wired_node'
MONITOR = ROOT / 'cat/system-config/opt/piper-camera-monitor'


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


with patch.object(sys, 'path', [str(CAT), str(MONITOR), *sys.path]), patch.dict(sys.modules):
    video = load(CAT / 'wired_video_node.py')
    roles = load(CAT / 'camera_roles.py')
    driver = load(ROOT / 'cat/uvc-driver/camera_bindings.py')
    monitor = load(MONITOR / 'monitor.py')


class CameraTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cfg = json.loads((CAT / 'config.json').read_text())
        self.devices = []
        self.assignments = {}
        for i, camera in enumerate(self.cfg['cameras']):
            row = dict(serial=camera['serial'], factory_serial=camera['factory_serial'],
                       usb_path='8-3.%d' % (i+1), usb_speed_mbps=5000,
                       rgb_profiles=camera['rgb_profiles'])
            self.devices.append(row)
            self.assignments[camera['name']] = dict(factory_serial=row['factory_serial'])
            self._usb_device(row, 13 - 2*i)

    def _usb_device(self, row, minor):
        port = row['usb_path']
        parent = self.root / port
        parent.mkdir()
        for key, value in dict(serial=row['serial'], speed='5000', idVendor='8086',
                               idProduct='0b3a').items():
            (parent/key).write_text(value)
        for suffix in (':1.3', ':1.4'):
            path = self.root/(port + suffix)
            path.mkdir()
            (path/'driver').symlink_to(self.root / 'uvcvideo')
        video = self.root/(port+':1.3')/'video4linux'/('video%d' % minor)
        video.mkdir(parents=True)
        (video/'index').write_text('0')
        (video/'dev').write_text('81:%d' % minor)

    def test_explicit_view_assignments_and_native_recording(self):
        self.assignments['cam1'], self.assignments['cam0'] = (
            self.assignments['cam0'], self.assignments['cam1'])
        self.assignments['cam0']['rotation'] = 270
        before = copy.deepcopy(self.devices)
        out = cameras.build_cameras(list(reversed(self.devices)), self.assignments)
        self.assertEqual([d['role'] for d in out], ['wrist', 'top_left', 'top_right'])
        self.assertEqual([d['preview_rotation_cw'] for d in out], [270, 0, 90])
        self.assertEqual([d['stored_rotation_cw'] for d in out], [0, 0, 0])
        self.assertEqual(out[0]['serial'], self.devices[1]['serial'])
        self.assertEqual(out[0]['rgb_profiles'], self.devices[1]['rgb_profiles'])
        self.assertEqual(roles.camera_manifest({'cameras': out})['display_order'],
                         ['cam1', 'cam0', 'cam2'])
        out[0]['rgb_profiles'].clear()
        self.assertEqual(self.devices, before)

    def test_refuse_invalid_or_ambiguous_bindings(self):
        for key, value in [('rotation', 45), ('rotation', True), ('factory_serial', 'other'),
                           ('factory_serial', self.devices[2]['factory_serial'])]:
            assignment = copy.deepcopy(self.assignments)
            assignment['cam0'][key] = value
            with self.assertRaises(ValueError):
                cameras.build_cameras(self.devices, assignment)
        for key, value in [('usb_path', self.devices[1]['usb_path']), ('serial', self.devices[1]['serial']),
                           ('usb_speed_mbps', 480), ('error', 'not ready'), ('rgb_profiles', {}),
                           ('usb_speed_mbps', float('nan')), ('usb_path', '../usb')]:
            with self.assertRaises(ValueError):
                cameras.build_cameras([dict(self.devices[0], **{key: value}), *self.devices[1:]],
                                      self.assignments)
        self.devices[0]['rgb_profiles']['640x480_30']['fx'] = float('inf')
        with self.assertRaises(ValueError):
            cameras.build_cameras(self.devices, self.assignments)

    def test_sdk_scan_reads_both_profiles_and_usb_identity(self):
        row = self.devices[0]
        info = SimpleNamespace(product_id='product', serial_number='serial', physical_port='path')
        rs = SimpleNamespace(camera_info=info, stream=SimpleNamespace(color=1),
                             format=SimpleNamespace(yuyv=2), rs2_fov=lambda intr: intr.fov)
        device = Mock()
        device.get_info.side_effect = {'product': '0B3A', 'serial': row['factory_serial'],
                                       'path': '/sys/devices/usb8/8-3/8-3.1/8-3.1:1.0/video4linux/video7'}.get
        profiles = []
        for intr in row['rgb_profiles'].values():
            p = Mock()
            p.stream_type.return_value = 1
            p.format.return_value = 2
            p.fps.return_value = intr['fps']
            p.width.return_value, p.height.return_value = intr['width'], intr['height']
            p.as_video_stream_profile.return_value = p
            p.get_intrinsics.return_value = SimpleNamespace(**intr)
            profiles.append(p)
        device.query_sensors.return_value = [SimpleNamespace(get_stream_profiles=lambda: profiles)]
        rs.context = lambda: SimpleNamespace(query_devices=lambda: [device])
        node = self.root/'video13'
        node.touch()
        with patch.object(video, 'camera_device', return_value=str(node)), \
                patch.object(video, 'usb_status', return_value=dict(usb_path=row['usb_path'],
                                                                   usb_serial=row['serial'],
                                                                   usb_speed_mbps=5000)):
            observed, = cameras._scan(rs, video, self.root)
            self.assertEqual({k: observed[k] for k in row}, row)
            self.assertEqual(observed['video_device'], str(node))
            profiles.pop()
            self.assertIn('error', cameras._scan(rs, video, self.root)[0])
        with self.assertRaises(RuntimeError):
            video.physical_usb_port('unknown')

    def test_probe_stock_driver_for_enrollment_only(self):
        row = self.devices[0]
        identities = {row['factory_serial']: row['usb_path']}
        node = self.root/'video13'
        node.mkdir()
        (node/'device').symlink_to(self.root/(row['usb_path']+':1.3'))
        probe = SimpleNamespace(returncode=0, stdout='{"capture":true,"formats":["YUYV"]}')
        def mirror(path):
            return self.root if str(path) == '/sys/bus/usb/devices' else Path(path)
        with patch.object(video, 'Path', side_effect=mirror), \
                patch.object(video.glob, 'glob', return_value=[str(node)]), \
                patch.object(video.subprocess, 'run', return_value=probe), \
                patch.dict(os.environ, {'PIPER_RGB_DRIVER': 'piper_uvc'}):
            self.assertEqual(video.camera_device(row, identities, check_driver=False), '/dev/video13')
            with self.assertRaises(RuntimeError):
                video.camera_device(row, identities)
            with self.assertRaisesRegex(RuntimeError, '序列号不匹配'):
                video.camera_device(dict(row, serial='changed'), identities, check_driver=False)

    def test_register_follows_new_ports_and_fails_closed(self):
        config, state = self.root/'config.json', self.root/'cameras.json'
        config.write_text(json.dumps(dict(cameras=cameras.build_cameras(self.devices, self.assignments))))
        notes = self.root/'kernel_notes'
        notes.write_bytes(b'kernel')
        boot = self.root/'boot_id'
        boot.write_text('boot')
        with patch.multiple(driver, USB=self.root, KERNEL_NOTES=notes, BOOT=boot,
                            require_no_camera_session=Mock(), require_rgb_unused=Mock()), \
                patch.multiple(monitor, USB_DEVICES=self.root, CAMERA_STATE=state):
            driver.register(config, state)
            roles = driver.read_state(state, across_boots=True)
            self.assertEqual([r['role'] for r in roles], ['cam2', 'cam1', 'cam0'])
            self.assertEqual(monitor.camera_ports()['cam1'], '8-3.2')
            original = state.read_bytes()
            (self.root/'8-3.2'/'speed').write_text('480')
            with self.assertRaises(RuntimeError):
                driver.register(config, state)
            self.assertEqual(original, state.read_bytes())
            (self.root/'8-3.2').rename(self.root/'7-1.1')
            self.assertEqual(monitor.camera_ports()['cam1'], '7-1.1')
            live = {r['role']: r['port'] for r in driver.connected_cameras(roles)}
            self.assertEqual(monitor.camera_ports(), live)
            notes.write_bytes(b'different kernel')
            with self.assertRaises(RuntimeError):
                driver.read_state(state, across_boots=True)

    def test_idle_required_before_preview(self):
        with patch.object(cameras.subprocess, 'run', return_value=SimpleNamespace(
                returncode=0, stdout='ActiveState=active')) as run:
            with self.assertRaises(RuntimeError):
                cameras._require_idle()
            self.assertEqual(run.call_args.args[0][:2], ['systemctl', 'show'])
            run.return_value = SimpleNamespace(returncode=4, stdout='LoadState=not-found\nActiveState=inactive')
            cameras._require_idle()
            run.return_value = SimpleNamespace(returncode=1, stdout='')
            with self.assertRaises(RuntimeError):
                cameras._require_idle()

    def test_preview_does_not_take_a_busy_device(self):
        folder = self.root/'12345'/'fd'
        folder.mkdir(parents=True)
        (folder/'15').symlink_to('/dev/video13')
        with patch.object(cameras, 'Path', return_value=self.root):
            with self.assertRaisesRegex(RuntimeError, '占用'):
                cameras._require_unused([{'video_device': '/dev/video13'}])
            cameras._require_unused([{'video_device': '/dev/video23'}])

    def test_preview_partial_pipe_reads_and_cleanup(self):
        frame = b'\xff\xd8preview\xff\xd9'
        packet = ('%d 1.00 21 8192\n' % len(frame)).encode() + frame
        buffer = bytearray(packet[:-1])
        self.assertEqual(list(cameras._jpeg_frames(buffer)), [])
        broken = packet[:-2] + b'XX'
        buffer.extend(packet[-1:] + broken + packet)
        self.assertEqual(list(cameras._jpeg_frames(buffer)), [frame, frame])
        with self.assertRaises(ValueError):
            list(cameras._jpeg_frames(bytearray(b'9999999 0 0 0\n')))
        children, seen = [], {}
        def start(*args, **kwargs):
            receive, send = os.pipe()
            child = Mock(stdout=os.fdopen(receive, 'rb', buffering=0))
            child.poll.return_value = None
            os.write(send, broken + packet)
            child.terminate.side_effect = lambda: os.close(send)
            children.append(child)
            return child
        def emit(msg):
            seen[msg['factory_serial']] = base64.b64decode(msg['jpeg'])
            if len(seen) == 3:
                raise BrokenPipeError()
        devices = [dict(d, video_device='/dev/video%d' % i) for i,d in enumerate(self.devices)]
        with patch.object(cameras.subprocess, 'Popen', side_effect=start):
            with self.assertRaises(BrokenPipeError):
                cameras.preview(devices, emit)
        self.assertEqual(seen, {row['factory_serial']: frame for row in devices})
        for child in children:
            child.terminate.assert_called_once()
            child.wait.assert_called_once()
            self.assertTrue(child.stdout.closed)


class DcxinTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.usb = self.root / 'bus/usb/devices'
        self.targets = {}
        for i in range(2):
            self.add_device(i)

    def add_device(self, index):
        port = '2-1.%d' % (index+1)
        parent = self.usb / port
        parent.mkdir(parents=True)
        for key, value in dict(idVendor='1bcf', idProduct='2D50', serial='01.00.000',
                               speed='5000').items():
            (parent/key).write_text(value + '\n')
        interface = parent / (port + ':1.0')
        interface.mkdir()
        (interface / 'driver').symlink_to(self.root / 'uvcvideo')
        for number in (index*2, index*2+1):
            node = self.root / 'class/video4linux' / ('video%d' % number)
            node.mkdir(parents=True)
            (node / 'device').symlink_to(interface)
        self.targets[port] = '/dev/video%d' % (index*2)

    def scan(self):
        # Exercise the real recording-side probe, using synthetic metadata
        # and capture nodes. Both cameras deliberately have the same serial.
        def probe(cmd, **kwargs):
            self.assertEqual(cmd[1], '--probe')
            rgb = cmd[2] in self.targets.values()
            return SimpleNamespace(returncode=0, stdout=json.dumps(
                dict(capture=rgb, formats=['MJPG'] if rgb else [])))
        dcxin_device, status = video._dcxin_device, video.usb_status
        stat = os.stat
        def device_stat(path, *args, **kwargs):
            if str(path) in self.targets.values():
                return SimpleNamespace(st_rdev=0)
            return stat(path, *args, **kwargs)
        mocks = dict(wired_video_node=video, pyrealsense2=None)
        with patch.object(cameras, 'USB_ROOT', self.usb), \
             patch.dict(sys.modules, mocks), patch.object(sys, 'path', list(sys.path)), \
             patch.object(video, '_dcxin_device', side_effect=lambda c: dcxin_device(c, self.root)), \
             patch.object(video, 'usb_status', side_effect=lambda path: status(path, self.root)), \
             patch.object(video, 'factory_identities', side_effect=AssertionError('SDK called')), \
             patch.object(video.subprocess, 'run', side_effect=probe), \
             patch.object(os, 'access', return_value=True), \
             patch.object(cameras.os, 'stat', side_effect=device_stat):
            return cameras.scan()

    def test_two_cameras_can_take_any_two_roles_without_intrinsics(self):
        self.assertEqual(cameras.dcxin_ports(self.usb), list(self.targets))
        rows = self.scan()
        self.assertEqual([d['video_device'] for d in rows], list(self.targets.values()))
        for omitted in cameras.ROLES:
            names = [k for k in cameras.ROLES if k != omitted]
            views = {name:dict(factory_serial=row['factory_serial'])
                     for name,row in zip(names, reversed(rows))}
            cfg = cameras.build_cameras(rows,views)
            self.assertEqual([d['name'] for d in cfg], names)
            self.assertEqual([d['usb_path'] for d in cfg], list(self.targets)[::-1])
            for d in cfg:
                self.assertEqual(d['serial'], 'dcxin-'+d['usb_path'])
                self.assertEqual(d['factory_serial'], d['serial'])
                self.assertNotIn('rgb_profiles', d)
                self.assertNotIn('video_device', d)
                self.assertEqual(d['pixel_format'], 'MJPG')
                self.assertEqual(d['stored_rotation_cw'], 0)

    def test_three_or_two_only_never_silently_omit_a_camera(self):
        self.add_device(2)
        rows = self.scan()
        views = {key:dict(factory_serial=row['factory_serial']) for key,row in zip(cameras.ROLES,rows)}
        self.assertEqual(len(cameras.build_cameras(rows, views)), 3)
        del views['cam2']
        with self.assertRaises(ValueError):
            cameras.build_cameras(rows,views)
        with self.assertRaises(ValueError):
            cameras.build_cameras(rows[:1], {'cam0':views['cam0']})
        with self.assertRaises(ValueError):
            cameras.build_cameras(rows[:2], dict(cam0=views['cam0'],cam2=views['cam0']))
        for key,value in [('usb_path','2-1.3'),('usb_vid','8086'),('pixel_format','YUYV'),
                          ('serial','01.00.000'),('identity_method','realsense_factory_serial')]:
            with self.subTest(field=key),self.assertRaises(ValueError):
                cameras.build_cameras([dict(rows[0], **{key:value}),rows[1]], views)

    def test_usb2_and_mixed_families(self):
        (self.usb/'2-1.1'/'speed').write_text('480')
        self.assertIn('USB 3',self.scan()[0]['error'])
        (self.usb/'2-1.1'/'idVendor').write_text('8086')
        (self.usb/'2-1.1'/'idProduct').write_text('0b3a')
        with self.assertRaisesRegex(RuntimeError, '混合'):
            self.scan()

    def test_preview_uses_native_mjpeg_on_each_capture_node(self):
        devices = self.scan()
        frame = b'\xff\xd8test\xff\xd9'
        packet = ('%d 2.00 8 8192\n' % len(frame)).encode() + frame
        seen, commands = {}, []
        def start(cmd, **kwargs):
            commands.append(cmd[1:])
            reader, writer = os.pipe()
            child = Mock(stdout=os.fdopen(reader, 'rb', buffering=0))
            child.poll.return_value = None
            os.write(writer, packet)
            child.terminate.side_effect = lambda: os.close(writer)
            return child
        def emit(row):
            seen[row['factory_serial']] = base64.b64decode(row['jpeg'])
            if len(seen) == 2:
                raise BrokenPipeError
        with patch.object(cameras.subprocess, 'Popen', side_effect=start):
            with self.assertRaises(BrokenPipeError):
                cameras.preview(devices, emit)
        self.assertEqual(commands, [[node,'1280','720','30','--mjpeg'] for node in self.targets.values()])
        self.assertEqual(seen, {'dcxin-'+p:frame for p in self.targets})


if __name__ == '__main__':
    unittest.main()
