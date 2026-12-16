"""Run in the collection venv. Set PIPER_TEST_TK=1 for the real Tk dialog."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from camera_modes import remap_views
from camera_views import ViewDialog, make_views, switch_views


def camera(n):
    port = '2-1.' + str(n+1)
    return dict(name='cam' + str(n), usb_path=port, identity_method='uvc_port',
                usb_vid='1bcf', usb_pid='2d50', pixel_format='MJPG',
                serial='dcxin-' + port, factory_serial='dcxin-' + port,
                preview_rotation_cw=0, role=('wrist', 'top_left', 'top_right')[n])


class FakeStream:
    def __init__(self, cfg):
        self.cfg, self.num, self.closed, self.errors = cfg, 0, False, {}

    def latest(self):
        self.num += 1
        return {c['name']: dict(number=self.num, usb_path=c['usb_path'], capture_pixel_format='MJPG')
                for c in self.cfg['cameras']}

    def require_capture_ready(self):
        assert self.num > 1

    def close(self):
        self.closed = True


class ViewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)/'config.json'
        self.cfg = dict(cameras=[camera(0), camera(2)], width=1920, height=1200, fps=30, task='kept')
        self.path.write_text(json.dumps(self.cfg))
        views = make_views([('cam0', '2-1.3', 270), ('cam2', '2-1.1', 90)])
        self.new = dict(self.cfg, cameras=remap_views(self.cfg['cameras'], views))
        self.stream = FakeStream(self.cfg)

    def test_switch_and_reopen(self):
        active, cfg, error = switch_views(self.stream, FakeStream, self.cfg, self.new, self.path)
        self.assertTrue(self.stream.closed)
        self.assertFalse(active.closed)
        self.assertFalse(error)
        self.assertEqual(json.loads(self.path.read_text()), cfg)
        self.assertEqual(cfg['task'], 'kept')
        self.assertEqual(cfg['cameras'][0]['usb_path'], '2-1.3')
        self.assertEqual(cfg['cameras'][0]['preview_rotation_cw'], 270)
        self.assertEqual(cfg['cameras'][0]['role'], 'wrist')

    def test_duplicate_does_not_reconnect(self):
        with self.assertRaises(ValueError):
            make_views([('cam0', '2-1.3', 0), ('cam0', '2-1.1', 90)])
        self.assertFalse(self.stream.closed)

    def test_wrong_frames_and_disk_failure_both_restore(self):
        for wrong_frames in (True, False):
            with self.subTest(wrong_frames=wrong_frames):
                bad = FakeStream(self.cfg if wrong_frames else self.new)
                old = FakeStream(self.cfg)
                with patch('camera_views.write_config', side_effect=OSError('disk full')) as write:
                    result, cfg, message = switch_views(self.stream, Mock(side_effect=[bad, old]),
                                                       self.cfg, self.new, self.path)
                    self.assertIs(result, old)
                    self.assertTrue(bad.closed)
                    self.assertFalse(old.closed)
                    self.assertIn('恢复', message)
                    self.assertEqual(cfg, self.cfg)
                    self.assertEqual(json.loads(self.path.read_text()), self.cfg)
                    self.assertEqual(write.call_count, int(not wrong_frames))

    @unittest.skipUnless(os.getenv('PIPER_TEST_TK') == '1', 'needs X session')
    def test_dialog_save_and_relabel(self):
        import tkinter as tk
        import numpy as np
        from camera_preview import CameraPane
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        images = self.stream.latest()
        for frame in images.values():
            frame['rgb'] = np.zeros((32, 16, 3), dtype=np.uint8)
        self.stream.latest = lambda: images
        panes = {c['name']: CameraPane(root, c) for c in self.cfg['cameras']}
        for name, pane in panes.items():
            pane.update_preview(images[name])
        panes['cam0'].update_preview(None)
        self.assertIsNone(panes['cam0'].image)
        self.assertIn('等待预览', panes['cam0'].title.cget('text'))
        self.assertIsNotNone(panes['cam2'].image)
        panes['cam0'].update_preview(images['cam0'])
        self.assertIsNotNone(panes['cam0'].image)
        self.assertNotIn('等待预览', panes['cam0'].title.cget('text'))
        app = SimpleNamespace(window=root, cfg=self.cfg, config_path=self.path, busy=False,
                              idle_for_setup=lambda:True, cameras=self.stream, camera_panes=panes,
                              jobs=SimpleNamespace(submit=lambda fn, done:done(fn(), None)),
                              start_button=Mock(), mode_selector=Mock(), transport_selector=Mock(),
                              preset_selector=Mock(), views_button=Mock(), close_after_views=False,
                              display_readouts=SimpleNamespace(details=None),log=Mock(),status=tk.StringVar(root))
        dialog = ViewDialog(app, FakeStream)
        dialog.win.withdraw()
        self.assertTrue(all(card[1].photo is not None for card in dialog.rows))
        dialog.rows[0][2].set('右上')
        dialog.save()
        self.assertIn('重复', dialog.note.get())
        dialog.rows[1][2].set('腕部')
        dialog.rows[1][3].set('270°')
        dialog.rows[0][3].set('90°')
        dialog.save()
        self.assertEqual(app.cfg, self.new)
        self.assertFalse(app.busy)
        self.assertEqual(panes['cam0'].camera['usb_path'], '2-1.3')
        self.assertIn('2-1.3', panes['cam0'].title_text)
        self.assertIsNone(panes['cam0'].shown_frame)
        self.assertIsNone(panes['cam0'].photo)


if __name__ == '__main__':
    unittest.main()
