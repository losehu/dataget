"""Exercise camera negotiation and the writer boundary without opening devices."""
import copy
import hmac
import importlib.util
import io
import itertools
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import camera_modes as cat
from camera_roles import camera_manifest

HERE = Path(__file__).resolve().parent
KEY, NONCE = b'k'*32, b'n'*32


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


arm_path = HERE.parents[1]/'arm/piper_teleop_cat_door/camera_modes.py'
arm = load('arm_camera_modes', arm_path) if arm_path.is_file() else cat


def device(i):
    port = ('2-1.1','2-1.4','3-2')[i]
    return dict(name='cam%d' % i, role=('wrist','top_left','top_right')[i],
                identity_method='uvc_port', usb_vid='1bcf', usb_pid='2d50', pixel_format='MJPG',
                serial='dcxin-'+port, factory_serial='dcxin-'+port, usb_path=port,
                preview_rotation_cw=0, stored_rotation_cw=0, display_order=i)


def sign(body):
    return hmac.digest(KEY, b'video-mode'+NONCE+body, 'sha256')


class CameraViewTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(width=1280,height=720,fps=30,cameras=[device(0),device(1)])
        self.views = {'cam0':dict(usb_path='2-1.4',preview_rotation_cw=270),
                      'cam1':dict(usb_path='2-1.1',preview_rotation_cw=90)}
        self.updated = dict(self.cfg,cameras=arm.remap_views(self.cfg['cameras'],self.views))

    def exchange(self, source, target):
        packet = arm.mode_request(source, KEY, NONCE)
        self.assertEqual(int.from_bytes(packet[:4], 'big'),len(packet)-36)
        self.assertLessEqual(len(packet)-36,1024)
        return dict(target, **cat.verify_mode(packet[4:-32], packet[-32:], KEY, NONCE, target))

    def test_every_registered_permutation_is_session_local(self):
        for indices in ((0,1),(0,2),(1,2),(0,1,2)):
            cams = [device(i) for i in indices]
            saved = copy.deepcopy(cams)
            for order in itertools.permutations(cams):
                views = {c['name']:dict(usb_path=d['usb_path'], preview_rotation_cw=(j+1)*90)
                         for j,(c,d) in enumerate(zip(cams,order))}
                mapped = arm.remap_views(cams, views)
                received = self.exchange(dict(self.cfg,cameras=mapped),dict(self.cfg,cameras=cams))
                self.assertEqual(received['cameras'], mapped)
                for c,before,physical in zip(mapped,cams,order):
                    for k in ('name','role','display_order','stored_rotation_cw'):
                        self.assertEqual(c[k], before[k])
                    for k in ('usb_path','serial','factory_serial'):
                        self.assertEqual(c[k], physical[k])
                self.assertEqual(cams,saved)
        self.assertEqual(self.exchange(self.cfg, self.cfg), self.cfg)

    def test_reject_unregistered_hardware_fields_and_duplicate_views(self):
        changes = [dict(usb_path='2-1.1'),dict(usb_path='../../video0'),dict(usb_path='1-9'),
                   dict(name='cam2'),dict(role='wrist'),dict(usb_vid='1bcf'),dict(serial='new'),
                   dict(usb_path=[]),dict(video_device='/dev/video0')]
        changes.extend(dict(preview_rotation_cw=v) for v in [True,90.,'90',-90,45,360])
        for change in changes:
            views = dict(self.views,cam0=dict(self.views['cam0'], **change))
            with self.subTest(change=change), self.assertRaises(ValueError):
                arm.remap_views(self.cfg['cameras'],views)
            self.reject_signed(views=views)
        for views in [None, {}, {'cam0': self.views['cam0']}, dict(self.views,cam2={})]:
            self.reject_signed(views=views)
        self.reject_signed(cameras=self.cfg['cameras'])
        self.reject_signed(views=self.views,video_device='/dev/video0')
        for change in [dict(usb_pid='bad'),dict(role='top_left'),dict(factory_serial='01.00.000'),
                       dict(stored_rotation_cw=90),dict(rgb_profiles={'faked':1})]:
            local = dict(self.cfg,cameras=[dict(device(0),**change),device(1)])
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.exchange(self.updated,local)

    def reject_signed(self, **extra):
        body = json.dumps(dict(protocol=2, mode='1280x720_30',pixel_format='MJPG', **extra)).encode()
        with self.assertRaises(ValueError):
            cat.verify_mode(body, sign(body), KEY, NONCE, self.cfg)

    def test_authentication_duplicate_keys_and_legacy_clients(self):
        body = arm.mode_request(self.updated,KEY,NONCE)[4:-32]
        with self.assertRaises(ValueError):
            cat.verify_mode(body.replace(b'270',b'180'), sign(body), KEY, NONCE,self.cfg)
        with self.assertRaises(ValueError):
            cat.verify_mode(body, sign(body), KEY, b'other', self.cfg)
        duplicate = body.replace(b'"cam0":', b'"cam0":{},"cam0":')
        with self.assertRaises(ValueError):
            cat.verify_mode(duplicate, sign(duplicate), KEY, NONCE, self.cfg)
        legacy = b'{"mode":"1280x720_30","protocol":2,"pixel_format":"MJPG"}'
        self.assertEqual(cat.verify_mode(legacy, sign(legacy), KEY, NONCE, self.cfg),
                         dict(width=1280,height=720,fps=30))
        d435 = dict(self.cfg,cameras=[dict(name='cam0',serial='real')])
        self.assertEqual(self.exchange(d435,d435),d435)
        extra = json.dumps(dict(protocol=2,mode='1280x720_30',views=self.views)).encode()
        with self.assertRaises(ValueError):
            cat.verify_mode(extra,sign(extra),KEY,NONCE,d435)

    def test_handshake_binds_capture_and_writer_without_changing_cat_file(self):
        packet = arm.mode_request(self.updated,KEY,NONCE)
        conn = Mock()
        conn.getsockname.return_value = ('localhost', 45441)
        conn.recv.side_effect = io.BytesIO(hmac.digest(KEY,b'video-auth'+NONCE,'sha256')+packet).read
        profiles = [dict(local_ip='localhost',peer_ip='viewer')]
        with tempfile.TemporaryDirectory() as temp, patch.dict(sys.modules, {
                'local_recorder': Mock(), 'local_capture': Mock(), 'recorder': Mock(), 'numpy': Mock()}):
            preview = load('test_preview', HERE/'preview_service.py')
            recorder = load('test_writer', HERE/'local_recorder.py')
            preview.ROOT = recorder.DATA = Path(temp)
            config = Path(temp)/'config.json'
            config.write_text(json.dumps(self.cfg))
            class EndHandshake(Exception):
                pass
            preview.LocalRecorder.side_effect = EndHandshake
            with patch.object(preview,'assert_wired'), patch.object(preview.secrets,'token_bytes',return_value=NONCE):
                with self.assertRaises(EndHandshake):
                    preview.session(conn,('viewer',1234),profiles,KEY,threading.Event())
            negotiated = preview.LocalCameras.call_args.args[0]
            self.assertEqual(negotiated,self.updated)
            self.assertEqual(json.loads(config.read_text()),self.cfg)
            writer = recorder.LocalRecorder(Mock(cfg=negotiated),'usb_rndis')
            message = dict(type='START',request='1'*32,task='test',diagnostic=True,
                           cfg=dict(self.cfg,data_root='/mnt/piper_cat'))
            with self.assertRaisesRegex(ValueError,'identities'):
                writer.command(message)
            message['cfg'].update(copy.deepcopy(self.updated))
            message['cfg']['cameras'][0]['factory_serial'] = 'forged'
            message['cfg']['cameras'][0]['video_device'] = '/dev/video99'
            writer.command(message)
            saved = recorder.Episode.call_args.args[0]
            self.assertEqual(saved['cameras'],self.updated['cameras'])
            self.assertEqual(camera_manifest(saved),camera_manifest(self.updated))
            self.assertIsNot(saved['cameras'],negotiated['cameras'])


if __name__ == '__main__':
    unittest.main()
