"""Host-side Cat joystick protocol and quality gates. No devices or SSH."""
import hmac
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import numpy as np

import base_feed
import base_feed_ui as ui
from base_quality import CAT_REFERENCE, COMMAND_TIME, HOST_REFERENCE, inspect_base
from library import Library


class File(dict):
    def __init__(self, local=True):
        super().__init__({'base/command': np.ones((4, 3)), COMMAND_TIME: np.array([1., 2., 3., 4.]),
                          CAT_REFERENCE: np.array([1.3, 2.01, 3.01, 4.01]),
                          HOST_REFERENCE: np.array([.99, 2.01, 3.01, 4.01])})
        self.attrs = dict(base_command_source='cat_local', base_command_reference=CAT_REFERENCE) if local else {}


class BaseQualityTests(unittest.TestCase):
    def check(self, f, **cfg):
        report = {'issues': []}
        inspect_base(f, cfg, report, 4)
        json.dumps(report, allow_nan=False)
        return report

    def test_local_time_uses_cat_can_with_exact_boundary(self):
        report = self.check(File())
        self.assertAlmostEqual(report['base_command_age_ms']['max'], 300.)
        self.assertEqual(report['issues'], [])
        self.assertEqual(report['base_command_frames_future'], 0)
        old = self.check(File(False))
        self.assertAlmostEqual(old['base_command_age_ms']['max'], 10.)
        self.assertEqual(old['issues'], [])

    def test_future_missing_stale(self):
        f = File()
        f[COMMAND_TIME][1:] = [2.0101, np.nan, 3.7]
        f['base/command'][0, 1] = np.inf
        report = self.check(f, base_command_max_age_s=1.)
        self.assertEqual(report['base_command_frames_future'], 1)
        self.assertEqual(report['base_command_frames_missing'], 2)
        self.assertEqual(report['base_command_frames_stale'], 1)
        self.assertEqual(len(report['issues']), 3)
        f[COMMAND_TIME][:] = np.nan
        self.assertEqual(self.check(f)['base_command_frames_missing'], 4)

    def test_missing_or_mismatched_data(self):
        for key in (CAT_REFERENCE, COMMAND_TIME, 'base/command'):
            f = File()
            f[key] = f[key][:3]
            self.assertTrue(self.check(f)['issues'])
            del f[key]
            self.assertTrue(self.check(f)['issues'])
        f = File()
        f.attrs['base_command_reference'] = HOST_REFERENCE
        self.assertTrue(self.check(f)['issues'])
        self.assertTrue(self.check(File(False), base_command_source='cat_local')['issues'])
        disabled = File(False)
        del disabled['base/command']
        self.assertFalse(self.check(disabled)['issues'])


class DirectBaseTests(unittest.TestCase):
    def setUp(self):
        from wired_cameras import Cameras
        self.viewer = v = object.__new__(Cameras)
        v.closed, v._ended = threading.Event(), threading.Event()
        v.errors, v.split_preview = {}, True
        v._base_status, v.want_base_status = None, False
        v.nonce = b'n'*32
        self.key = b'k'*32
        self.now = time.monotonic()
        self.link = NS(key=self.key, clock=NS(local=lambda stamp: stamp-self.offset))
        self.offset = 90000.
        self.cfg = dict(enabled=True, source_mode='cat_local', require_for_record=True,
                        max_age_s=.3, control_stream=False)
        self.app = NS(cameras=v, window=Mock())
        with patch.object(ui, 'settings', return_value=('unused', self.cfg)), \
                patch.object(ui.tk, 'Label'), patch.object(ui, '_spawn') as spawn, \
                patch.object(base_feed, 'Reader') as reader:
            ui.start(self.app)
            reader.assert_not_called()
            spawn.assert_not_called()
        self.assertTrue(v.want_base_status)

    def send(self, *rows, wrong_nonce=False):
        packets = []
        for row in rows:
            body = json.dumps(dict(type='BASE_STATUS', t=self.now+self.offset, ready=True,
                                   age_ms=12, latency_ms=2, hz=50, u=[.25, 0, -.1], error=None)
                              | row).encode()
            nonce = b'f'*32 if wrong_nonce else self.viewer.nonce
            mac = hmac.digest(self.key, b'base-status-v1'+nonce+body, 'sha256')
            packets.extend([len(body).to_bytes(4, 'big'), body, mac])
        self.viewer.exact = Mock(side_effect=packets + [EOFError('end')])
        with self.assertRaises(EOFError):
            self.viewer._read_terminal(self.link)

    def test_no_shared_memory_or_host_feed(self):
        with tempfile.TemporaryDirectory() as temp:
            settings = Path(temp)/'base_velocity.json'
            settings.write_text(json.dumps(self.cfg))
            with patch.object(base_feed, 'Reader') as reader, patch.object(base_feed, 'Feed') as feed, \
                    patch('sys.argv', ['base_feed.py', '--settings', str(settings)]):
                self.assertIsNone(base_feed.reader_for_app(temp))
                self.assertEqual(base_feed.main(), 0)
                reader.assert_not_called()
                feed.assert_not_called()
        self.assertEqual(ui.quality_settings(self.app),
                         dict(base_command_source='cat_local', base_command_required=True,
                              base_command_max_age_s=.3, base_command_control_stream=False))
        ui.close(self.app)

    def test_readiness_clock_mapping_and_reconnect(self):
        self.assertTrue(ui.record_block_reason(self.app))
        self.send({})
        self.viewer.preview_error = 'preview reconnecting'
        ui.tick(self.app)
        text = self.app.base_feed['shown']
        self.assertIn('RK3588', text)
        self.assertIn('50.0 Hz', text)
        self.assertIn('+0.25', text)
        self.assertIsNone(ui.record_block_reason(self.app))
        with patch.object(ui.time, 'monotonic', return_value=self.now+2):
            self.assertIn('超时', ui.record_block_reason(self.app))
        self.viewer._ended.set()
        self.assertTrue(ui.record_block_reason(self.app))
        self.app.cameras = None
        self.assertTrue(ui.record_block_reason(self.app))
        replacement = self.app.cameras = NS(base_status=Mock(return_value=None))
        ui.tick(self.app)
        replacement.base_status.assert_called_once()
        self.assertNotIn('+0.25', self.app.base_feed['shown'])

    def test_reject_old_session_stale_disabled_malformed_and_reordered(self):
        with self.assertRaisesRegex(ValueError, '校验失败'):
            self.send({}, wrong_nonce=True)
        for bad in ({'ready': False}, {'age_ms': None}, {'age_ms': 301}, {'age_ms': -1},
                    {'error': 'offline'}, {'ready': 1}, {'age_ms': float('nan')},
                    {'t': self.now+self.offset-5}, {'t': self.now+self.offset+5}):
            self.send(bad)
            self.assertIsNotNone(ui.record_block_reason(self.app), bad)
        self.send({'ready': False}, {'t': self.now+self.offset-.02})
        self.assertTrue(ui.record_block_reason(self.app))

    def test_refused_start_does_not_stop_motion_or_create_missing_file(self):
        self.check_refused_start(ui.quality_settings(self.app))

    def test_host_and_board_source_mismatch_is_quality_only(self):
        self.check_refused_start({})

    def check_refused_start(self, settings):
        import remote_recorder as remote
        old = dict(t=1., t_send=1.1, base_cmd=[0.,0.,0.], base_cmd_t=1.)
        ctrl = NS(lock=threading.Lock(), history=[old], request_stop=Mock())
        link = NS(healthy=lambda: True, last_status={}, clock=NS(offset=.1, uncertainty=.001))
        sent = []
        def send(msg):
            sent.append(msg)
            link.last_status = dict(acquisition=dict(record=dict(
                request=msg['request'], done=True, frames=0, quality_only=True,
                start_rejected=True, error='底盘手柄直采超时')))
        cams = NS(errors={}, capture_snapshot=lambda: {}, send_record=send)
        with patch.object(remote, 'require_storage'), patch.object(remote, 'require_usb3'), \
                patch.object(remote, 'get_link', return_value=link):
            ep = remote.RemoteEpisode(settings, 'test', cams, ctrl, episode_id=12)
            self.assertTrue(ep.done.wait(2))
        self.assertEqual([m['type'] for m in sent], ['START'])
        self.assertEqual(sent[0]['cfg'], settings)
        fields = {'t', 't_send'} if settings else set(old)
        self.assertEqual(set(sent[0]['history'][0]), fields)
        self.assertIn('base_cmd', old)
        self.assertTrue(ep.start_rejected and ep.quality_only)
        ctrl.request_stop.assert_not_called()
        catalog = Mock()
        Library.pending(catalog, ep)
        catalog.cancel.assert_called_once_with(12, '底盘手柄直采超时')
