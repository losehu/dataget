"""Camera adapter preserving the original recorder's buffers and health contract."""
from collections import deque
import hmac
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
CAPTURE_REFRESH_TIMEOUT = .060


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
        self.keepalive=None
        self.network_slack = 0.
        self.link_label = '有线'
        self.thread = threading.Thread(target=self.run, name='Ethernet-cameras', daemon=True)
        self.thread.start()

    def exact(self, count):
        chunks = []
        while count and not self.closed.is_set():
            try:
                block = self.socket.recv(count)
            except socket.timeout:
                if self.cfg.get('record_on_nvidia'):continue
                raise
            if not block:
                raise EOFError(self.link_label + '视频连接断开')
            chunks.append(block)
            count -= len(block)
        if count:
            raise EOFError('视频采集已停止')
        return b''.join(chunks)

    def run(self):
        previous = {}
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
            # Only the preview crosses the wireless link. Cat checks the
            # freshness of the original frames before sending each status.
            oldest = CAPTURE_MAX_AGE + self.network_slack
            earliest = -.005 - (timing['clock_uncertainty'] if self.network_slack else 0.)
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if self.closed.is_set():
                self.socket.close()
                return
            compact_preview = (self.cfg.get('record_on_nvidia')
                               and profile in ('usb_rndis', 'ethernet', 'wifi'))
            if compact_preview:
                self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_RCVBUF,65536)
            self.socket.settimeout(2)
            self.socket.bind((stream_cfg['local_ip'], 0))
            self.socket.connect((stream_cfg['peer_ip'], link.cfg['video_port']))
            nonce=self.exact(32);self.nonce=nonce
            self.socket.sendall(hmac.digest(link.key, b'video-auth'+nonce, 'sha256'))
            self.socket.sendall(mode_request(self.cfg,link.key,nonce))
            if self.cfg.get('record_on_nvidia'):
                self.keepalive=threading.Thread(target=self.send_keepalive,daemon=True)
                self.keepalive.start()
            while not self.closed.is_set():
                length = struct.unpack('!I', self.exact(4))[0]
                if not 1 <= length <= 4096:
                    raise ValueError('视频帧头长度异常')
                body = self.exact(length)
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
                        expected = (480, height * 480 // width, 75)
                    dimension_ok = (header['width'], header['height'], header.get('jpeg_quality')) == expected
                    if (header['serial'] != camera['serial'] or not dimension_ok or header['format'] != 'JPEG'
                            or not 1 <= header['size'] <= width*height*4):
                        raise ValueError('远程相机身份或图像格式不符')
                    if camera.get('factory_serial') and header.get('factory_serial') != camera['factory_serial']:
                        raise ValueError('远程相机身份标识不符')
                    raw = self.exact(header['size'])
                signature = self.exact(32)
                if not hmac.compare_digest(hmac.digest(link.key, body+raw, 'sha256'), signature):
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
                with self.lock:
                    self.buffers[name].append(item)
                    count = self.counters[name]
                    count['frames'] += 1
                    if name in previous:
                        count['skipped'] += max(0, item['number']-previous[name]-1)
                        count['backwards'] += int(item['number'] <= previous[name])
                    previous[name] = item['number']
        except Exception as error:
            if not self.closed.is_set():
                self.errors['wired'] = str(error) or type(error).__name__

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
            return {name: f for name, f in result.items()
                    if f['clock_valid'] and now - f['arrival_t'] <= limit}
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

    def send_record(self,message):
        if self.closed.is_set() or self.errors or self.socket is None or self.nonce is None:
            raise RuntimeError('LubanCat 记录控制连接尚未就绪')
        body=json.dumps(message,separators=(',',':'),allow_nan=True).encode()
        if not 1<=len(body)<=1048576:raise ValueError('Recording command too large')
        link=get_link();packet=struct.pack('!I',len(body))+body+hmac.digest(link.key,b'video-command'+self.nonce+body,'sha256')
        with self.tx_lock:self.socket.sendall(packet)

    def send_keepalive(self):
        try:
            while not self.closed.wait(.25):
                self.send_record({'type':'KEEPALIVE'})
        except (RuntimeError,OSError) as error:
            if not self.closed.is_set():self.errors['recording_connection']=str(error)

    def close(self):
        self.closed.set()
        if self.socket:
            try:
                self.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.socket.close()
        self.thread.join(3)
        if self.keepalive:self.keepalive.join(1)
