"""The independent control process and the optional camera profile are separate."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import camera_usb
import teleop
import wired_client


class ProfileTests(unittest.TestCase):
    def test_desktop_opt_in(self):
        for cfg, argv, worker in [
            ({}, [], False),
            ({'camera_usb_mbps': 480}, [], False),
            ({'use_motion_process': True}, [], True),
            ({'use_motion_process': True}, ['--diagnostic', '1'], False),
        ]:
            with self.subTest(cfg=cfg, args=argv), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp)/'config.json'
                path.write_text(json.dumps(cfg))
                with patch.object(sys, 'argv', ['teleop.py', '--config', str(path), *argv]), \
                     patch.object(wired_client, 'use_motion_process') as isolate, \
                     patch.object(teleop, 'ensure_startup_connection'), \
                     patch.object(teleop, 'check_interfaces'), patch.object(teleop, 'App'):
                    teleop.main()
                self.assertEqual(isolate.called, worker)

    def test_only_explicit_720p_mjpeg_allows_verified_usb2(self):
        cfg = dict(width=1280, height=720, fps=30, camera_usb_mbps=480,
                   cameras=[dict(name='cam0', pixel_format='MJPG', factory_serial='dcxin-1-1.2')])
        frames = {'cam0': dict(usb_speed_mbps=480, factory_serial='dcxin-1-1.2')}
        camera_usb.require_usb3(frames, cfg)
        for wrong in (dict(width=1920), dict(fps=60), dict(camera_usb_mbps=None, require_usb3=True)):
            with self.assertRaises(RuntimeError):
                camera_usb.require_usb3(frames, dict(cfg, **wrong))
        for wrong in (dict(usb_speed_mbps=5000), dict(factory_serial='another')):
            with self.assertRaises(RuntimeError):
                camera_usb.require_usb3({'cam0':dict(frames['cam0'], **wrong)}, cfg)
        self.assertNotEqual(camera_usb.usb_title(480)[1],
                            camera_usb.usb_title(480, expected_mbps=480)[1])
