"""Camera adapter preserving the original recorder's buffers and health contract."""
from collections import deque
import hmac
import json
import socket
import struct
import threading
import time

from wired_client import get_link
from camera_modes import mode_request
from jpeg_frame import EncodedFrame, jpeg_dimensions
from wired_common import assert_wired, finite_number
from transport_profiles import reduced_bandwidth, timing as link_timing


CAPTURE_MAX_AGE = .2
CAPTURE_REFRESH_TIMEOUT = .060


def network_slack(link):
    """Extra allowance only for time spent crossing the ARM<->LubanCat link (0 on wired)."""
    return link_timing(link.cfg.get('connection_profile', 'ethernet'))['network_slack']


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
                raise EOFError('有线视频连接断开')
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
            stream_cfg=link.cfg
            assert_wired(stream_cfg)
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            if self.cfg.get('record_on_nvidia') and reduced_bandwidth(link.cfg.get('connection_profile')):
                self.socket.setsockopt(socket.SOL_SOCKET,socket.SO_RCVBUF,65536)
            self.socket.settimeout(2)
            self.socket.bind((stream_cfg['local_ip'], 0))
            self.socket.connect((stream_cfg['peer_ip'], link.cfg['video_port']))
            if link_timing(link.cfg.get('connection_profile','ethernet'))['record_channel_priority']:
                # ARM→Cat 方向这条 TCP 只跑录制控制样本：每 8 ms 几百字节。有线往返不到 1 ms，
                # 下面两件事都看不见；WiFi 上它们各自会变成实打实的空洞：
                #   Nagle 会把这包压到上一包的 ACK 回来才发，叠加对端延迟 ACK 是 40 ms 级停顿；
                #   不标 DSCP 的报文落在 WMM 尽力而为队列，和后台流量一起排队。
                # 标 0xB8（DSCP EF），和跟随指令的 UDP 同级。TOS 是发送方各自设的：反向的
                # 预览图由 Cat 在 preview_service.py 标 0x20（CS1 后台），不受这里影响。
                self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.socket.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0xB8)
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
                    dimension_ok=(header['width'],header['height'],header.get('jpeg_quality'))==(width,height,95)
                    if self.cfg.get('record_on_nvidia') and reduced_bandwidth(link.cfg.get('connection_profile')):
                        dimension_ok=(header['width'],header['height'],header.get('jpeg_quality'))==(480,height*480//width,75)
                    if (header['serial'] != camera['serial'] or not dimension_ok or header['format'] != 'JPEG'
                            or not 1 <= header['size'] <= width*height*4):
                        raise ValueError('远程相机身份或图像格式不符')
                    if camera.get('factory_serial') and header.get('factory_serial') != camera['factory_serial']:
                        raise ValueError('远程相机出厂序列号不符')
                    raw = self.exact(header['size'])
                signature = self.exact(32)
                if not hmac.compare_digest(hmac.digest(link.key, body+raw, 'sha256'), signature):
                    raise ValueError('视频帧校验失败')
                if 'error' in header:
                    raise RuntimeError(header['error'])
                arrival = time.monotonic()
                stamp = link.clock.local(header['t'])
                slack = network_slack(link)
                valid = (link.healthy() and (header['flags'] & 0xE000) == 0x2000
                         and -.005-(link.max_uncertainty if slack else 0) <= arrival-stamp <= .2+slack)
                if jpeg_dimensions(raw) != (header['width'], header['height']):
                    raise ValueError('JPEG 尺寸不符')
                item = EncodedFrame({'t': stamp, 'arrival_t': arrival, 'clock_valid': valid,
                        'device_ms': header['t']*1000, 'domain': 'v4l2.kernel_monotonic.'+link.cfg.get('connection_profile','ethernet')+'_mapped',
                        'number': header['number'], 'width':header['width'],'height':header['height'],
                        'jpeg':raw,
                        'clock_uncertainty_ms': link.clock.uncertainty*1000})
                item.update({key: header.get(key) for key in
                             ('usb_speed_mbps', 'usb_path', 'usb_serial', 'factory_serial')})
                name = header['name']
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
                self.errors['wired'] = str(error)

    def latest(self):
        if self.errors:
            raise RuntimeError('有线摄像头: '+str(self.errors))
        with self.lock:
            result = {name: values[-1] for name, values in self.buffers.items() if values}
        limit = .2 + network_slack(get_link())
        if len(result) != len(self.cfg['cameras']) or any(time.monotonic()-f['arrival_t'] > limit for f in result.values()):
            raise RuntimeError('等待 %d 台远程相机 / 有线视频超时' % len(self.cfg['cameras']))
        if any(not f['clock_valid'] for f in result.values()):
            raise RuntimeError('有线时钟不稳定或帧时间戳异常，禁止采集')
        return result

    def counter_snapshot(self):
        with self.lock:
            return {name: dict(value) for name, value in self.counters.items()}

    def capture_snapshot(self, *, wait_for_refresh=True):
        if not self.cfg.get('record_on_nvidia'):
            return self.latest()
        link = get_link()
        slack = network_slack(link)  # status rides the link; Cat-local frame ages stay at CAPTURE_MAX_AGE
        deadline = time.monotonic() + (CAPTURE_REFRESH_TIMEOUT if wait_for_refresh else 0)
        while True:
            status = link.last_status.get('acquisition') or {}
            if not link.healthy() or status.get('profile') != link.cfg.get('connection_profile', 'ethernet'):
                raise RuntimeError('LubanCat 本地采集状态未就绪')
            now = time.monotonic()
            stamp = status.get('t')
            if status.get('error'):
                raise RuntimeError('LubanCat 相机采集端异常：' + str(status['error']))
            if not finite_number(stamp) or now - link.clock.local(stamp) > CAPTURE_MAX_AGE + slack:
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
                if age > CAPTURE_MAX_AGE + slack + CAPTURE_REFRESH_TIMEOUT:
                    raise RuntimeError('LubanCat 本地相机采集心跳超时：%s（%.0f ms）' % (name, age * 1000))
                if age > CAPTURE_MAX_AGE + slack:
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
