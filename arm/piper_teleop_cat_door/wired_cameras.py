"""Camera adapter preserving the original recorder's buffers and health contract."""
from collections import deque
import hmac
import queue
import uuid
import json
import socket
import struct
import threading
import time

import cv2

from wired_client import get_link
from camera_modes import mode_request
from jpeg_frame import EncodedFrame, jpeg_dimensions
from wired_common import assert_wired, finite_number
from link_timing import timing as link_timing


CAPTURE_MAX_AGE = .2
PREVIEW_MAX_AGE = .7   # over WiFi the two fixed views refresh about 4 times a second
CAPTURE_REFRESH_TIMEOUT = .060

preview_listener = None   # called with (name, frame) for every valid preview


class CaptureNotReady(RuntimeError):
    """No complete fresh camera set yet. Fatal once motion preparation begins."""


class Cameras:
    def __init__(self, cfg):
        self.cfg = cfg
        self.buffers = {c['name']: deque(maxlen=8 if cfg.get('record_on_nvidia') else 120) for c in cfg['cameras']}
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.errors = {}
        self.counters = {c['name']: {'frames': 0, 'skipped': 0, 'backwards': 0} for c in cfg['cameras']}
        self.socket = None
        self.nonce=None
        self.tx_lock=threading.Lock()
        self.catalog_waiters = {}
        self.catalog_lock = threading.Lock()
        self.keepalive = self.preview_thread = self.preview_socket = None
        self.split_preview = False
        self.want_base_status = False
        self._base_status = None
        self.preview_generation = 0
        self.preview_error = ''
        self._ended = threading.Event()
        self.network_slack = 0.
        self.link_label = '有线'
        self.thread = threading.Thread(target=self.run, name='Ethernet-cameras', daemon=True)
        self.thread.start()

    def exact(self, count, *, sock=None, deadline=None):
        source = self.socket if sock is None else sock
        chunks = []
        while count and not self._ended.is_set() and not self.closed.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError('接收预览数据超时')
            try:
                block = source.recv(count)
            except socket.timeout:
                if self.cfg.get('record_on_nvidia'):continue
                raise
            if not block:
                if self.split_preview:
                    channel = '录制控制' if sock is None else '预览'
                    raise EOFError(self.link_label + channel + '连接断开')
                raise EOFError(self.link_label + '视频连接断开')
            chunks.append(block)
            count -= len(block)
        if count:
            raise EOFError('视频采集已停止')
        return b''.join(chunks)

    def run(self):
        try:
            link = get_link()
            link.require_ready()
            if self.closed.is_set():
                return
            stream_cfg=link.cfg
            profile = stream_cfg.get('connection_profile', 'ethernet')
            self.link_label = 'WiFi' if profile == 'wifi' else '有线'
            assert_wired(stream_cfg)
            timing = link_timing(profile)
            self.network_slack = timing['network_slack']
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if self.closed.is_set():
                self.socket.close()
                return
            compact_preview = (self.cfg.get('record_on_nvidia')
                               and profile in ('usb_rndis', 'ethernet', 'wifi'))
            if compact_preview:
                self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_RCVBUF,65536)
            if hasattr(socket, 'TCP_USER_TIMEOUT'):
                # A keepalive leaves every 250 ms. Without this a board that lost power
                # is noticed only after about two minutes of retransmissions.
                self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 6000)
            self.socket.settimeout(2)
            self.socket.bind((stream_cfg['local_ip'], 0))
            self.socket.connect((stream_cfg['peer_ip'], link.cfg['video_port']))
            nonce = self.nonce = self.exact(32, deadline=time.monotonic()+4)
            # An older endpoint sends an unmarked random challenge. Never
            # downgrade a negotiated session when the preview connection fails.
            self.split_preview = bool(compact_preview and nonce.startswith(b'PIPER2PV'))
            proof = b'video-split-v1' if self.split_preview else b'video-auth'
            self.socket.sendall(hmac.digest(link.key, proof+nonce, 'sha256'))
            self.socket.sendall(mode_request(self.cfg,link.key,nonce))
            if self.cfg.get('record_on_nvidia'):
                self.keepalive = threading.Thread(target=self.send_keepalive, name='record-keepalive', daemon=True)
                self.keepalive.start()
            if self.split_preview:
                self.preview_thread = threading.Thread(target=self._preview_loop, args=(link,),
                                                       name='camera-previews', daemon=True)
                self.preview_thread.start()
                print('视频已分流，录制控制和相机预览使用独立连接', flush=True)
                self._read_terminal(link)
            else:
                self._receive_images(link, self.socket, link.key, compact_preview)
        except Exception as error:
            if not self.closed.is_set():
                self.errors['wired'] = str(error) or type(error).__name__
        finally:
            self._ended.set()
            self._shutdown(self.preview_socket)
            self._shutdown(self.socket)

    def base_status(self):
        """Subscribe on this recording session only. Never wait for a thumbnail."""
        self.want_base_status = True
        if self.closed.is_set() or self._ended.is_set() or self.errors or not self.split_preview:
            return None
        return self._base_status

    def _read_terminal(self, link):
        # Camera failures retain their original wire format. Only a separate,
        # session-bound signature can authorize a joystick status update.
        latest = float('-inf')
        while not self._ended.is_set() and not self.closed.is_set():
            length = struct.unpack('!I', self.exact(4))[0]
            if not 1 <= length <= 1048576:
                raise ValueError('录制控制消息长度异常')
            deadline = time.monotonic()+2
            body = self.exact(length, deadline=deadline)
            signature = self.exact(32, deadline=deadline)
            if hmac.compare_digest(signature, hmac.digest(
                    link.key, b'catalog-v1'+self.nonce+body, 'sha256')):
                reply = json.loads(body)
                with self.catalog_lock:
                    waiter = self.catalog_waiters.pop(reply['token'], None)
                if waiter:
                    waiter.put_nowait(reply)
                continue
            if length > 4096:
                raise ValueError('录制状态消息长度异常')
            if self.want_base_status and hmac.compare_digest(
                    signature, hmac.digest(link.key, b'base-status-v1'+self.nonce+body, 'sha256')):
                try:
                    report = json.loads(body)
                    stamp = report['t']
                    if report['type'] != 'BASE_STATUS' or not finite_number(stamp) or stamp <= latest:
                        continue
                    # Never let a delayed TCP packet look new just because its
                    # recv() completed now. Cat sample ages stay in Cat time.
                    local = link.clock.local(stamp)
                    if not finite_number(local) or local > time.monotonic()+.01:
                        continue
                    latest = stamp
                    self._base_status = (local, report)
                except (ValueError, TypeError, KeyError, OverflowError):
                    self._base_status = None
                continue
            if not hmac.compare_digest(signature, hmac.digest(link.key, body, 'sha256')):
                raise ValueError('录制控制消息校验失败')
            raise RuntimeError(json.loads(body)['error'])

    def _preview_loop(self, link):
        cfg = link.cfg
        backoff = .15
        while not self._ended.is_set():
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    self.preview_socket = sock
                    if self._ended.is_set():
                        return
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
                    if cfg.get('connection_profile') == 'wifi':
                        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0x20)
                    sock.settimeout(2)
                    sock.bind((cfg['local_ip'], 0))
                    sock.connect((cfg['peer_ip'], cfg['video_port']))
                    sock.settimeout(.3)
                    challenge = self.exact(32, sock=sock, deadline=time.monotonic()+3)
                    session = self.nonce + challenge
                    sock.sendall(hmac.digest(link.key, b'preview-auth-v1'+session, 'sha256'))
                    key = hmac.digest(link.key, b'preview-key-v1'+session, 'sha256')
                    self._receive_images(link, sock, key, True)
            except Exception as error:
                if self._ended.is_set():
                    return
                if not self.preview_error:
                    backoff = .15
                self.preview_error = str(error) or type(error).__name__
                print('预览连接中断，仅重连预览  %s' % self.preview_error[:180], flush=True)
            finally:
                self.preview_socket = None
                with self.lock:
                    self.preview_generation += 1
                    for buf in self.buffers.values():
                        buf.clear()
            self._ended.wait(backoff)
            backoff = min(backoff * 2, 2.)

    def _receive_images(self, link, sock, signing_key, compact_preview):
        timing = link_timing(link.cfg.get('connection_profile', 'ethernet'))
        oldest = CAPTURE_MAX_AGE + self.network_slack
        earliest = -.005 - (timing['clock_uncertainty'] if self.network_slack else 0.)
        previous = {}
        last_valid = time.monotonic()

        def read(size):
            return self.exact(size, sock=sock, deadline=deadline)

        while not self._ended.is_set() and not self.closed.is_set():
            # Bound a whole packet, including a receiver trickling partial
            # headers. A live but consistently stale stream must recover too.
            deadline = last_valid + 3 if self.split_preview else None
            length = struct.unpack('!I', read(4))[0]
            if not 1 <= length <= 4096:
                raise ValueError('视频帧头长度异常')
            body = read(length)
            header = json.loads(body)
            if 'error' in header:
                raw = b''
            else:
                camera = next(c for c in self.cfg['cameras'] if c['name'] == header['name'])
                width,height=self.cfg['width'],self.cfg['height']
                if self.cfg.get('record_on_nvidia'):
                    if (not header.get('preview_only') or header.get('capture_width')!=width
                            or header.get('capture_height')!=height or header.get('capture_fps')!=self.cfg['fps']):
                        raise ValueError('预览对应的原始采集模式不符')
                native = camera.get('pixel_format') == 'MJPG'
                if native and (header.get('capture_pixel_format') != 'MJPG' or
                               header.get('usb_path') != camera['usb_path']):
                    raise ValueError('远程 MJPEG 相机采集格式或 USB 端口不符')
                expected = (width, height, None if native else 95)
                if compact_preview:
                    wireless = self.split_preview and link.cfg.get('connection_profile') == 'wifi'
                    edge, quality = (384, 60) if wireless else (480, 75)
                    expected = (edge, height * edge // width, quality)
                dimension_ok = (header['width'], header['height'], header.get('jpeg_quality')) == expected
                if (header['serial'] != camera['serial'] or not dimension_ok or header['format'] != 'JPEG'
                        or not 1 <= header['size'] <= width*height*4):
                    raise ValueError('远程相机身份或图像格式不符')
                if camera.get('factory_serial') and header.get('factory_serial') != camera['factory_serial']:
                    raise ValueError('远程相机身份标识不符')
                raw = read(header['size'])
            signature = read(32)
            if not hmac.compare_digest(hmac.digest(signing_key, body+raw, 'sha256'), signature):
                raise ValueError('视频帧校验失败')
            if 'error' in header:
                raise RuntimeError(header['error'])
            arrival = time.monotonic()
            stamp = link.clock.local(header['t'])
            valid = (link.healthy() and (header['flags'] & 0xE000) == 0x2000
                     and earliest <= arrival-stamp <= oldest)
            item = EncodedFrame({'t': stamp, 'arrival_t': arrival, 'clock_valid': valid,
                    'device_ms': header['t']*1000, 'domain': 'v4l2.kernel_monotonic.'+link.cfg.get('connection_profile','ethernet')+'_mapped',
                    'number': header['number'], 'width':header['width'],'height':header['height'],
                    'jpeg':raw,
                    'clock_uncertainty_ms': link.clock.uncertainty*1000})
            item.update({key: header.get(key) for key in
                         ('usb_speed_mbps', 'usb_path', 'usb_serial', 'factory_serial', 'capture_pixel_format')})
            name = header['name']
            # This packet is complete and authenticated. Decode a compact
            # preview once, before publishing it to any of the UI panes.
            # Full-resolution recording buffers stay encoded and strict.
            try:
                if jpeg_dimensions(raw) != (header['width'], header['height']):
                    raise ValueError('JPEG 尺寸不符')
                if compact_preview:
                    item = dict(item, rgb=item['rgb'])
            except (ValueError, cv2.error) as error:
                if not compact_preview:
                    raise
                with self.lock:
                    counter = self.counters[name]
                    drops = counter['preview_drops'] = counter.get('preview_drops', 0) + 1
                if drops == 1 or drops % 30 == 0:
                    print('丢弃损坏的预览 JPEG  相机=%s 帧=%d 累计=%d  %s' %
                          (name, header['number'], drops, str(error)[:160]), flush=True)
                continue
            if valid:
                last_valid = arrival
                if self.preview_error:
                    print('预览连接已恢复', flush=True)
                    self.preview_error = ''
            with self.lock:
                self.buffers[name].append(item)
                count = self.counters[name]
                count['frames'] += 1
                if name in previous:
                    count['skipped'] += max(0, item['number']-previous[name]-1)
                    count['backwards'] += int(item['number'] <= previous[name])
                previous[name] = item['number']
            listener = preview_listener
            if valid and compact_preview and listener is not None:
                try:
                    listener(name, item)
                except Exception as error:
                    print('预览处理异常：%s' % (str(error)[:160] or type(error).__name__), flush=True)

    def previews(self):
        """A stale thumbnail must not freeze other panes or count as live video."""
        return self.latest(preview_only=True)

    def latest(self, *, preview_only=False):
        if self.errors:
            raise RuntimeError(self.errors.get('wired') or self.errors.get('recording_connection')
                               or str(self.errors))
        with self.lock:
            result = {name: values[-1] for name, values in self.buffers.items() if values}
        limit = CAPTURE_MAX_AGE + self.network_slack
        now = time.monotonic()
        if preview_only and self.cfg.get('record_on_nvidia'):
            # Compact JPEGs arrive sequentially. A late thumbnail cannot
            # invalidate the other views. Never return a held image here.
            roles = {c['name']: c.get('role') for c in self.cfg['cameras']}
            slower = self.split_preview and self.network_slack and 'wrist' in roles.values()
            return {name: f for name, f in result.items() if f['clock_valid'] and now - f['arrival_t'] <=
                    (max(limit, PREVIEW_MAX_AGE) if slower and roles[name] != 'wrist' else limit)}
        elif len(result) != len(self.cfg['cameras']) or any(now-f['arrival_t'] > limit for f in result.values()):
            raise RuntimeError('等待 %d 台远程相机 / %s视频超时' % (len(self.cfg['cameras']), self.link_label))
        if any(not f['clock_valid'] for f in result.values()):
            raise RuntimeError(self.link_label + '时钟不稳定或帧时间戳异常，禁止采集')
        return result

    def counter_snapshot(self):
        with self.lock:
            return {name: dict(value) for name, value in self.counters.items()}

    def capture_snapshot(self, *, wait_for_refresh=True):
        if not self.cfg.get('record_on_nvidia'):
            return self.latest()
        link = get_link()
        limit = CAPTURE_MAX_AGE + link_timing(link.cfg.get('connection_profile'))['network_slack']
        deadline = time.monotonic() + (CAPTURE_REFRESH_TIMEOUT if wait_for_refresh else 0)
        while True:
            status = link.last_status.get('acquisition') or {}
            if not link.healthy() or status.get('profile') != link.cfg.get('connection_profile', 'ethernet'):
                raise RuntimeError('LubanCat 本地采集状态未就绪')
            now = time.monotonic()
            stamp = status.get('t')
            if status.get('error'):
                if status['error'] == 'LubanCat 本地相机尚未就绪或采集超时':
                    raise CaptureNotReady('LubanCat 相机采集端异常：' +
                                          str(status.get('camera_detail') or status['error']))
                raise RuntimeError('LubanCat 相机采集端异常：' + str(status['error']))
            if not finite_number(stamp) or now - link.clock.local(stamp) > limit:
                raise RuntimeError('LubanCat 本地采集状态心跳中断')
            if any(status.get(key) != self.cfg[key] for key in ('width', 'height', 'fps')):
                raise RuntimeError('LubanCat 本地采集模式不匹配')
            frames = status.get('cameras', {})
            delayed = []
            for camera in self.cfg['cameras']:
                name = camera['name']
                frame = frames.get(name)
                if not frame or frame.get('factory_serial') != camera.get('factory_serial'):
                    raise RuntimeError('LubanCat 本地相机身份不符或缺失：' + name)
                arrival = frame.get('arrival_t')
                if not finite_number(arrival) or not 0 <= stamp - arrival <= CAPTURE_MAX_AGE:
                    raise RuntimeError('LubanCat 本地相机采集端心跳异常：' + name)
                age = now - link.clock.local(arrival)
                if age > limit + CAPTURE_REFRESH_TIMEOUT:
                    raise RuntimeError('LubanCat 本地相机采集心跳超时：%s（%.0f ms）' % (name, age * 1000))
                if age > limit:
                    delayed.append('%s（%.0f ms）' % (name, age * 1000))
            if not delayed:
                return frames
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError('LubanCat 相机状态未及时刷新：' + '、'.join(delayed))
            time.sleep(min(.005, remaining))

    def require_capture_ready(self):
        from camera_usb import require_usb3
        require_usb3(self.capture_snapshot(wait_for_refresh=False), self.cfg)

    def catalog_rpc(self, op, **fields):
        token = uuid.uuid4().hex
        waiter = queue.Queue(1)
        with self.catalog_lock:
            self.catalog_waiters[token] = waiter
        try:
            self.send_record(dict(type='CATALOG', token=token, op=op, **fields))
            for _ in range(100):
                try:
                    reply = waiter.get(timeout=.1)
                except queue.Empty:
                    if self._ended.is_set() or self.closed.is_set():
                        break
                    continue
                if 'error' in reply:
                    raise RuntimeError(reply['error'])
                return reply
            raise RuntimeError('板端目录回复中断，请核对待审列表')
        finally:
            with self.catalog_lock:
                self.catalog_waiters.pop(token, None)

    def send_record(self,message):
        if self.closed.is_set() or self.errors or self.socket is None or self.nonce is None:
            raise RuntimeError('LubanCat 记录控制连接尚未就绪')
        body=json.dumps(message,separators=(',',':'),allow_nan=True).encode()
        if not 1<=len(body)<=1048576:raise ValueError('Recording command too large')
        link=get_link();packet=struct.pack('!I',len(body))+body+hmac.digest(link.key,b'video-command'+self.nonce+body,'sha256')
        with self.tx_lock:self.socket.sendall(packet)

    def send_keepalive(self):
        try:
            while not self._ended.wait(.25):
                import follow_gate
                packet = {'type':'KEEPALIVE', 'following':follow_gate.active()}
                if self.split_preview and self.want_base_status:
                    packet['base_status_v1'] = True
                self.send_record(packet)
        except (RuntimeError,OSError) as error:
            if not self.closed.is_set() and not self._ended.is_set():
                self.errors['recording_connection'] = str(error) or type(error).__name__
                self._shutdown(self.socket)

    @staticmethod
    def _shutdown(sock):
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self):
        self.closed.set()
        self._ended.set()
        self._shutdown(self.preview_socket)
        self._shutdown(self.socket)
        self.thread.join(3)
        if self.preview_thread:
            self.preview_thread.join(3)
        if self.keepalive:
            self.keepalive.join(1)
        if self.socket:
            self.socket.close()
