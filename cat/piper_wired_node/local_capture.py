"""LubanCat capture buffers are independent of the network preview consumer."""
from collections import deque
import fcntl
import json
from pathlib import Path
import socket
import subprocess
import threading
import time

from wired_common import ROOT
from camera_roles import ROLE_DEFAULTS
from camera_usb import dcxin_port, usb_status

PIPE_BYTES = 1 << 20

EVENT_SOCKET=str(ROOT/'local-events.sock')


class CameraFailure(RuntimeError):
    """One capture stream failed and this preview session must close."""


class CameraNotReady(RuntimeError):
    def __init__(self, detail):
        # Older ARM clients use the exact message to allow startup warmup.
        super().__init__('LubanCat 本地相机尚未就绪或采集超时')
        self.camera_detail = detail


def camera_label(camera):
    name = camera['name']
    role = camera.get('role', ROLE_DEFAULTS.get(name, {}).get('role'))
    label = {'wrist': '腕部相机', 'top_left': '左上相机', 'top_right': '右上相机'}.get(
        role, camera.get('label') or '相机')
    port = camera.get('usb_path')
    return f'{label}（{name}' + (f'，USB {port}' if port else '') + '）'


def camera_reason(error, process=None):
    if isinstance(error, EOFError):
        if process is not None and process.poll() is not None:
            return '采集进程已退出'
        return '采集进程已停止输出画面'
    if isinstance(error, FileNotFoundError):
        if Path(error.filename or '').name == 'v4l2_capture':
            return '找不到采集程序'
        return '未识别，请检查相机连接'
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        return '等待相机响应超时'
    if isinstance(error, PermissionError):
        return '没有访问相机的权限'
    if isinstance(error, ValueError):
        return '采集数据格式异常'
    action = '无法启动' if process is None else '采集中断'
    return action + '，' + (' '.join(str(error).split()) or type(error).__name__)[:125]


def local_event(message):
    with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as sock:
        sock.settimeout(.02)
        sock.sendto(json.dumps(message,separators=(',',':'),allow_nan=False).encode(),EVENT_SOCKET)


class LocalCameras:
    def __init__(self,cfg):
        from wired_video_node import factory_identities,camera_device,read_exact
        from camera_modes import selected_mode
        selected_mode(cfg)
        self.cfg=cfg;self.lock=threading.Lock();self.closed=threading.Event()
        self.errors={};self.processes=[];self.threads=[]
        self.labels={c['name']:camera_label(c) for c in cfg['cameras']}
        self.buffers={c['name']:deque(maxlen=120) for c in cfg['cameras']}
        self.counters={c['name']:dict(frames=0,skipped=0,backwards=0) for c in cfg['cameras']}
        cameras = cfg['cameras']
        ports = [dcxin_port(c) for c in cameras if c.get('identity_method') == 'uvc_port']
        if len(set(ports)) != len(ports) or len(self.buffers) != len(cameras):
            raise ValueError('采集视角或 DCXIN 端口重复')
        rs_count = len(cameras) - len(ports)
        identities = factory_identities(rs_count) if rs_count else {}
        try:
            for camera in cameras:
                native = camera.get('identity_method') == 'uvc_port'
                try:
                    device = camera_device(camera, identities)
                    usb = usb_status(device, camera=camera)
                    # Buffer the JPEG pipe to avoid reading the frame header one byte at a time.
                    process = subprocess.Popen(
                        [str(ROOT/'v4l2_capture'), device, str(cfg['width']), str(cfg['height']),
                         str(cfg['fps']), '--mjpeg' if native else '--jpeg'],
                        stdout=subprocess.PIPE, bufsize=64 * 1024,
                    )
                except Exception as error:
                    raise CameraFailure(self.labels[camera['name']] + camera_reason(error)) from error
                self.processes.append(process)
                # A 64 KiB pipe holds a quarter of a 720p JPEG, so every frame needed
                # 4-5 reads (each re-taking the GIL) and the encoder blocked whenever
                # the reader was late.  1 MiB holds 3+ frames: one write, one read.
                try:fcntl.fcntl(process.stdout.fileno(),getattr(fcntl,'F_SETPIPE_SZ',1031),PIPE_BYTES)
                except OSError:pass
                def capture(camera=camera,process=process,usb=usb,native=native,device=device):
                    previous=None
                    try:
                        while not self.closed.is_set():
                            line = process.stdout.readline(256)
                            if not line:
                                raise EOFError('V4L2 camera capture ended before the next frame')
                            size,stamp,number,flags=line.decode().split();size=int(size)
                            if not 1<=size<=cfg['width']*cfg['height']*4:raise ValueError('Invalid capture size')
                            raw=read_exact(process.stdout,size);stamp=float(stamp);number=int(number);flags=int(flags)
                            arrival=time.monotonic()
                            if native and previous is None:
                                # A reconnect can reassign /dev/videoN between probe and open.
                                if usb_status(device, camera=camera) != usb:
                                    raise RuntimeError('DCXIN 相机在开启期间发生变化，请检查 USB 连接')
                            frame=dict(t=stamp,arrival_t=arrival,number=number,flags=flags,jpeg=raw,
                                width=cfg['width'],height=cfg['height'],clock_valid=(flags&0xE000)==0x2000 and -.005<=arrival-stamp<=.2,
                                device_ms=stamp*1000,domain='v4l2.kernel_monotonic.cat_local',clock_uncertainty_ms=0.0,
                                factory_serial=camera.get('factory_serial',''),**usb)
                            if native:
                                frame['capture_pixel_format'] = 'MJPG'
                            with self.lock:
                                self.buffers[camera['name']].append(frame)
                                count=self.counters[camera['name']];count['frames']+=1
                                if previous is not None:
                                    count['skipped']+=max(0,number-previous-1);count['backwards']+=int(number<=previous)
                                previous=number
                    except Exception as error:
                        if not self.closed.is_set():
                            reason = camera_reason(error, process)
                            with self.lock:self.errors[camera['name']]=reason
                thread=threading.Thread(target=capture,daemon=True);thread.start();self.threads.append(thread)
        except Exception:
            self.close();raise
    def latest(self):
        labels = getattr(self, 'labels', {})
        with self.lock:
            if self.errors:
                raise CameraFailure('；'.join(labels.get(n,n)+why for n,why in self.errors.items()))
            frames={name:values[-1] for name,values in self.buffers.items() if values}
        now = time.monotonic()
        pending = []
        for name in self.buffers:
            frame = frames.get(name)
            if frame is None:
                pending.append(labels.get(name,name)+'尚未收到首帧')
            elif now-frame['arrival_t']>.2:
                pending.append(labels.get(name,name)+'超过 200 毫秒未更新')
            elif not frame['clock_valid']:
                pending.append(labels.get(name,name)+'图像时间戳异常')
        if pending:
            raise CameraNotReady('；'.join(pending))
        return frames
    def counter_snapshot(self):
        with self.lock:return {name:dict(count) for name,count in self.counters.items()}
    def close(self):
        self.closed.set()
        for process in self.processes:
            if process.poll() is None:process.terminate()
        for process in self.processes:
            try:process.wait(timeout=2)
            except subprocess.TimeoutExpired:process.kill();process.wait()
        for thread in self.threads:thread.join(.3)
