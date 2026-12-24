"""Real TCP and JPEG previews on loopback, without CAN, cameras, motion or disk recording."""
from contextlib import nullcontext
from datetime import datetime
import hmac
import importlib.util
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch


CAT = Path(__file__).resolve().parents[2] / 'cat' / 'piper_wired_node'
KEY = b'k' * 32
HOST = '127.0.0.1'


def load(name):
    spec = importlib.util.spec_from_file_location('test_cat_' + name, CAT / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def camera(index):
    port = '1-1.' + str(index + 2)
    return dict(name='cam%d' % index, role=('wrist', 'top_left', 'top_right')[index],
                serial='dcxin-' + port, factory_serial='dcxin-' + port, usb_path=port,
                identity_method='uvc_port', pixel_format='MJPG', usb_vid='1bcf', usb_pid='2d50')


class CaptureFailure(RuntimeError):
    pass


class NotReady(RuntimeError):
    pass


class PreviewIntegration(unittest.TestCase):
    def setUp(self):
        from PIL import Image
        import wired_cameras
        self.arm = wired_cameras
        self.cfg = dict(cameras=[camera(i) for i in range(3)], width=1280, height=720, fps=30,
                        camera_usb_mbps=480, record_on_nvidia=True)
        data = io.BytesIO()
        Image.new('RGB', (1280, 720), 'green').save(data, format='JPEG')
        self.jpeg = data.getvalue()
        self.number = 0
        self.unplug = threading.Event()
        self.pause_preview = threading.Event()
        self.capture = NS(lock=threading.Lock(), latest=self.latest, close=Mock(),
                          buffers={c['name']: [] for c in self.cfg['cameras']})
        self.recorder = Mock()
        self.recorder.status.return_value = {}
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / 'config.json').write_text(json.dumps(self.cfg))
        self.server = socket.socket()
        self.addCleanup(self.server.close)
        self.server.bind((HOST, 0))
        self.server.listen(2)
        self.server.settimeout(.5)
        self.profile = dict(connection_profile='wifi', local_ip=HOST, peer_ip=HOST,
                            video_port=self.server.getsockname()[1])
        self.link = NS(cfg=self.profile, key=KEY, last_status={}, healthy=lambda: True,
                       require_ready=lambda: None, clock=NS(local=lambda t: t, uncertainty=.001))
        # Cat modules have the same names as several client modules. Only patch
        # during the isolated import and keep the two mode implementations separate.
        capture = NS(CameraFailure=CaptureFailure, CameraNotReady=NotReady,
                     LocalCameras=Mock(return_value=self.capture),
                     local_event=lambda status: self.link.last_status.update(acquisition=status))
        with patch.dict(sys.modules, board_library=load('board_library'),
                        storage=NS(LOCAL=root)):
            catalog_service=load('catalog_service')
        self.catalog_root=root
        with patch.dict(sys.modules, catalog_service=catalog_service, local_capture=capture, camera_modes=load('camera_modes'),
                        local_recorder=NS(LocalRecorder=Mock(return_value=self.recorder)),
                        wired_common=NS(ROOT=root, assert_wired=lambda _: None, config=None, key_bytes=None),
                        transport_profiles=NS(endpoint_profiles=None)):
            self.cat = load('preview_service')
        self.cat.camera_memory = nullcontext
        for choose, nothing in (('synchronized_preview_set', None), ('wrist_schedule', [])):
            frames = getattr(self.cat, choose)
            setattr(self.cat, choose, lambda *a, frames=frames, nothing=nothing, **kw: (
                nothing if self.pause_preview.is_set() else frames(*a, **kw)))
        self.shutdown = threading.Event()
        self.exceptions = []

    def latest(self):
        if self.unplug.is_set():
            raise CaptureFailure('腕部相机（cam0）采集进程已退出')
        with self.capture.lock:
            stamp = time.monotonic()
            self.number += 1
            for c in self.cfg['cameras']:
                self.capture.buffers[c['name']][:] = [
                    dict(t=stamp, arrival_t=stamp, number=self.number, flags=0x2000, clock_valid=True,
                         width=1280, height=720, jpeg=self.jpeg, capture_pixel_format='MJPG',
                         factory_serial=c['factory_serial'], usb_speed_mbps=480, usb_path=c['usb_path'])]
            return {name: items[-1] for name, items in self.capture.buffers.items()}

    def serve(self, split=True):
        def run():
            try:
                while not self.shutdown.is_set():
                    try:
                        conn, addr = self.server.accept()
                    except socket.timeout:
                        continue
                    with conn:
                        self.cat.session(conn, addr, [self.profile], KEY, self.shutdown,
                                         server=self.server if split else None)
                    break
            except Exception as error:
                self.exceptions.append(error)

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()
        self.addCleanup(self.worker.join, 4)
        self.addCleanup(self.shutdown.set)

    def wait_for(self, condition, seconds=5):
        deadline = time.monotonic() + seconds
        while not condition():
            if time.monotonic() >= deadline:
                self.fail('Timed out: Cat %r, ARM %r' %
                          (self.exceptions, getattr(getattr(self, 'viewer', None), 'errors', {})))
            time.sleep(.01)

    def begin(self, split=True):
        self.serve(split)
        hooks = patch.multiple(self.arm, get_link=lambda: self.link, assert_wired=lambda _: None)
        hooks.start()
        self.addCleanup(hooks.stop)
        self.viewer = viewer = self.arm.Cameras(self.cfg)
        self.addCleanup(lambda: viewer.close() if not viewer.closed.is_set() else None)
        return viewer

    def connect(self, split=True):
        viewer = self.begin(split)
        self.wait_for(lambda: len(viewer.previews()) == 3)
        self.assertEqual(viewer.split_preview, split)
        shape = (216, 384, 3) if split and self.profile['connection_profile'] == 'wifi' else (270, 480, 3)
        self.assertTrue(all(f['rgb'].shape == shape for f in viewer.previews().values()))
        return viewer

    def test_board_catalog_round_trip(self):
        from board_catalog import BoardCatalog
        import h5py
        self.recorder.lock=threading.Lock()
        viewer=self.connect()
        ui=BoardCatalog('/mnt/piper_cat',lambda:viewer)
        self.addCleanup(ui.close)
        reserve_time = datetime.fromisoformat('2026-12-22T23:59:59+08:00')
        with patch('board_catalog.datetime') as clock:
            clock.now.return_value = reserve_time
            idx=ui.reserve()
        file=self.catalog_root/'raw'/('episode_%06d.pending.hdf5'%idx)
        file.parent.mkdir(exist_ok=True)
        with h5py.File(file,'w') as f:
            f.attrs.update(episode_id=idx,complete=True,quality_checked=True)
            f.create_dataset('action',data=[1,2,3])
        self.recorder.report=dict(request='abc',path=str(file),quality=dict(issues=[]),frames=3)
        self.assertEqual(viewer.catalog_rpc('report',request='abc')['result']['frames'],3)
        row=ui.pending(NS(episode_id=idx,start_rejected=False,request='abc',quality=dict(issues=[])))
        saved = ui.decide(row,True)
        self.assertEqual(saved['status'],'accepted')
        self.assertEqual(datetime.fromisoformat(saved['created']), reserve_time)
        self.assertEqual(ui.decide(row,True)['status'],'accepted')
        self.assertEqual(ui.counts()['accepted'],1)
        with self.assertRaises(RuntimeError):
            ui.decide(row,False)
        self.assertFalse(viewer.errors)

    def test_wired_split_preserves_existing_dimensions(self):
        self.profile['connection_profile'] = 'ethernet'
        self.connect()

    def test_cat_joystick_status_is_opt_in_and_independent_of_preview(self):
        import base_feed_ui

        live = threading.Event()
        live.set()

        def report():
            ok = live.is_set()
            return dict(type='BASE_STATUS', t=time.monotonic(), ready=ok,
                        age_ms=5. if ok else None, u=[.2, .3, -.5] if ok else None,
                        hz=50., latency_ms=1., error=None if ok else '工控机手柄源未连接')

        self.recorder.base_status.side_effect = report
        viewer = self.connect()
        self.worker.join(.35)  # At least one regular KEEPALIVE, no subscriber yet.
        self.recorder.base_status.assert_not_called()
        cfg = dict(enabled=True, source_mode='cat_local', require_for_record=True)
        app = NS(window=Mock(), cameras=viewer)
        with patch.object(base_feed_ui, 'settings', return_value=('unused', cfg)), \
                patch.object(base_feed_ui.tk, 'Label'), patch.object(base_feed_ui, '_spawn') as spawn:
            base_feed_ui.start(app)
            self.addCleanup(base_feed_ui.close, app)
            spawn.assert_not_called()
        self.wait_for(lambda: base_feed_ui.record_block_reason(app) is None)
        base_feed_ui.tick(app)
        self.assertIn('RK3588', app.base_feed['shown'])
        self.assertIn('-0.50', app.base_feed['shown'])
        primary = viewer.socket
        generation = viewer.preview_generation
        self.pause_preview.set()
        viewer.preview_socket.shutdown(socket.SHUT_RDWR)
        self.wait_for(lambda: viewer.preview_generation > generation)
        live.clear()
        self.wait_for(lambda: '工控机手柄源未连接' in (base_feed_ui.record_block_reason(app) or ''))
        base_feed_ui.tick(app)
        self.assertNotIn('-0.50', app.base_feed['shown'])
        live.set()
        self.wait_for(lambda: base_feed_ui.record_block_reason(app) is None)
        self.assertFalse(viewer.previews())
        self.assertIs(viewer.socket, primary)
        self.assertFalse(viewer.errors)
        viewer.require_capture_ready()
        request = dict(type='START', request='a'*32, cfg=base_feed_ui.quality_settings(app))
        viewer.send_record(request)
        self.wait_for(lambda: self.recorder.command.called)
        self.recorder.command.assert_called_once_with(request)
        self.assertEqual(request['cfg']['base_command_source'], 'cat_local')
        self.recorder.fail.assert_not_called()
        self.unplug.set()
        self.wait_for(lambda: '腕部相机' in str(viewer.errors))
        self.assertTrue(base_feed_ui.record_block_reason(app))

    def test_preview_outage_does_not_interrupt_recording_or_keepalive(self):
        viewer = self.connect()
        before = {name: f['number'] for name, f in viewer.previews().items()}
        primary, preview = viewer.socket, viewer.preview_socket
        self.assertIsNot(primary, preview)
        self.pause_preview.set()
        preview.shutdown(socket.SHUT_RDWR)
        packet = dict(type='SAMPLES', samples=[], request='1' * 32)
        viewer.send_record(packet)
        self.wait_for(lambda: self.recorder.command.called)
        self.recorder.command.assert_called_once_with(packet)
        # No thumbnails or further commands for longer than Cat's entire lease.
        # Only the client's periodic signed KEEPALIVE can keep this session alive.
        self.worker.join(2.3)
        self.assertTrue(self.worker.is_alive(), self.exceptions)
        self.assertEqual(viewer.previews(), {})
        viewer.require_capture_ready()
        self.recorder.fail.assert_not_called()
        self.capture.close.assert_not_called()
        self.pause_preview.clear()
        self.wait_for(lambda: all(viewer.previews().get(n, {}).get('number', -1) > number
                                  for n, number in before.items()))
        self.assertIsNot(viewer.preview_socket, preview)
        self.assertIs(viewer.socket, primary)
        self.assertFalse(viewer.errors)
        self.cat.LocalCameras.assert_called_once()
        self.cat.LocalRecorder.assert_called_once()
        viewer.close()
        self.worker.join(4)
        self.assertFalse(self.worker.is_alive())
        self.assertFalse(self.exceptions)
        self.capture.close.assert_called_once()
        self.recorder.close.assert_called_once()

    def test_camera_failure_still_reaches_client_on_primary(self):
        viewer = self.connect()
        self.pause_preview.set()
        viewer.preview_socket.shutdown(socket.SHUT_RDWR)
        self.unplug.set()
        self.wait_for(lambda: '腕部相机' in str(viewer.errors))
        self.worker.join(4)
        self.assertFalse(self.worker.is_alive())
        self.capture.close.assert_called_once()
        self.recorder.close.assert_called_once()

    def test_preview_signed_with_primary_key_cannot_publish_or_kill_recording(self):
        # The first preview peer uses the wrong key. Hold its replacement until
        # we've checked that no frame was accepted and recording commands work.
        original = self.cat.preview_loop
        keys, retry, resume = [], threading.Event(), threading.Event()

        def miskey_first(conn, key, *args, **kwargs):
            keys.append(key)
            if len(keys) == 1:
                key = KEY
            else:
                retry.set()
                resume.wait(3)
            return original(conn, key, *args, **kwargs)

        self.cat.preview_loop = miskey_first
        viewer = self.begin()
        self.addCleanup(resume.set)
        self.assertTrue(retry.wait(5), (viewer.errors, self.exceptions))
        self.assertNotEqual(keys[0], KEY)
        self.assertNotEqual(keys[0], keys[1])
        self.assertTrue(all(v['frames'] == 0 for v in viewer.counter_snapshot().values()))
        viewer.send_record(dict(type='SAMPLES', samples=[]))
        self.wait_for(lambda: self.recorder.command.called)
        resume.set()
        self.wait_for(lambda: len(viewer.previews()) == 3)
        self.cat.LocalRecorder.assert_called_once()
        self.recorder.fail.assert_not_called()

    def test_new_client_accepts_old_single_socket_endpoint(self):
        viewer = self.connect(split=False)
        viewer.send_record(dict(type='SAMPLES', samples=[]))
        self.wait_for(lambda: self.recorder.command.called)
        self.assertFalse(viewer.errors)

    def test_old_client_can_use_new_endpoint_on_one_connection(self):
        self.serve()
        with socket.create_connection(self.server.getsockname(), timeout=3) as conn:
            nonce = self.cat.exact(conn, 32)
            self.assertTrue(nonce.startswith(b'PIPER2PV'))
            conn.sendall(hmac.digest(KEY, b'video-auth' + nonce, 'sha256')
                         + self.arm.mode_request(self.cfg, KEY, nonce))
            size = int.from_bytes(self.cat.exact(conn, 4), 'big')
            body = self.cat.exact(conn, size)
            header = json.loads(body)
            raw = self.cat.exact(conn, header['size'])
            self.assertEqual(hmac.digest(KEY, body + raw, 'sha256'), self.cat.exact(conn, 32))
            self.assertEqual((header['width'], header['height']), (480, 270))


if __name__ == '__main__':
    unittest.main()
