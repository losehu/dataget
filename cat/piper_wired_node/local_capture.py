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
from camera_usb import dcxin_port, usb_status

PIPE_BYTES = 1 << 20

EVENT_SOCKET=str(ROOT/'local-events.sock')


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
                device = camera_device(camera, identities)
                usb = usb_status(device, camera=camera)
                # Buffer the JPEG pipe so parsing the frame header does not read one byte at a time.
                process = subprocess.Popen(
                    [str(ROOT/'v4l2_capture'), device, str(cfg['width']), str(cfg['height']),
                     str(cfg['fps']), '--mjpeg' if native else '--jpeg'],
                    stdout=subprocess.PIPE, bufsize=64 * 1024,
                )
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
                        if not self.closed.is_set():self.errors[camera['name']]=str(error)
                thread=threading.Thread(target=capture,daemon=True);thread.start();self.threads.append(thread)
        except Exception:
            self.close();raise
    def latest(self):
        if self.errors:raise RuntimeError('LubanCat 本地相机异常：'+str(self.errors))
        with self.lock:frames={name:values[-1] for name,values in self.buffers.items() if values}
        if len(frames)!=len(self.buffers) or any(time.monotonic()-f['arrival_t']>.2 or not f['clock_valid'] for f in frames.values()):
            raise RuntimeError('LubanCat 本地相机尚未就绪或采集超时')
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
