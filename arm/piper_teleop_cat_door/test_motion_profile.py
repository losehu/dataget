"""The independent control process and the optional camera profile are separate."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from camera_preview import CameraPane
import camera_usb
import teleop
import wired_client


class ProfileTests(unittest.TestCase):
    def test_preview_delay_shown_on_expected_speed_only(self):
        for expected, speed, delay in [(480, 480, True), (480, 5000, False),
                                       (None, 480, False), (None, 5000, True)]:
            with self.subTest(expected=expected, speed=speed):
                pane = Mock(expected_mbps=expected, shown_usb=None, title_text='cam0')
                CameraPane.update_usb(pane, speed, delayed=True)
                text, colour = pane.shown_usb
                self.assertEqual(text == '预览有延迟', delay)
                self.assertEqual(colour, '#ffbf66' if delay else '#ff4444')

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
                     patch.object(teleop, 'arm_locks'), patch.object(teleop, 'settle_leader_bus') as settle, \
                     patch.object(teleop, 'check_interfaces'), patch.object(teleop, 'App'):
                    teleop.main()
                settle.assert_called_once()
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
