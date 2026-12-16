"""Stream aligned DCXIN JPEG frames through the RK3588 JPEG and HEVC engines.

Only this episode's writer touches HDF5. Each lane has its own bounded pair of
pipes. A seekable anonymous file lets the MP4 muxer patch mdat at EOS. Publish
finished blocks to HDF5 throughout recording and release their backing pages.
"""
import ctypes
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
import select
import subprocess
import time
from fractions import Fraction

import numpy as np


BLOCK = 128 * 1024
FPS = 30
GOP = 15
QP = 26
PREFIX = 8 * BLOCK
IMAGES = 'observations/images/'
_libc = ctypes.CDLL(None, use_errno=True)


class HardwareVideoError(RuntimeError):
    pass


@contextmanager
def _video_io(name):
    """Classify only pipe, child process and anonymous memfd operations here."""
    try:
        yield
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise HardwareVideoError(f'{name} 硬编管线异常 {error}') from error


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise HardwareVideoError('H.265 视频收尾超时')
    return remaining


def _release(fd, pos, size):
    # A service using mlockall(MCL_FUTURE) cannot use MADV_REMOVE on new
    # mappings. Operate directly on the anonymous Linux memfd, never on an
    # HDF5 file. KEEP_SIZE | PUNCH_HOLE preserves the muxer's file offsets.
    if _libc.fallocate(fd, 0x01 | 0x02, ctypes.c_longlong(pos), ctypes.c_longlong(size)):
        raise HardwareVideoError('硬编缓存释放失败 ' + os.strerror(ctypes.get_errno()))


def hardware_enabled(cfg):
    return (cfg.get('recording_codec') == 'rk3588_mpp'
            and cfg.get('recording_host') == 'cat'
            and cfg.get('connection_profile') in ('usb_rndis', 'ethernet', 'wifi')
            and (cfg['width'], cfg['height'], cfg['fps']) == (1280, 720, FPS)
            and len(cfg['cameras']) == 3
            and all(c.get('pixel_format') == 'MJPG' and c.get('identity_method') == 'uvc_port'
                    for c in cfg['cameras']))


def _encoder():
    # No automatic decoder/encoder selection, no leaky queue, no videorate.
    return ('/usr/bin/gst-launch-1.0 -q fdsrc fd=0 blocksize=65536 ! jpegparse ! '
            f'capssetter caps=image/jpeg,framerate={FPS}/1 ! '
            'mppjpegdec format=NV12 ignore-error=false ! video/x-raw,format=NV12 ! '
            f'mpph265enc rc-mode=fixqp qp-init={QP} gop={GOP} ! h265parse ! '
            'video/x-h265,stream-format=byte-stream,alignment=au ! fdsink fd=1 sync=false').split()


def _muxer(fd):
    # DCXIN JPEG contains full-range YCbCr. MPP keeps those sample values but
    # omits the range flag. Set the HEVC VUI while remuxing, without encoding.
    return ['/usr/bin/ffmpeg', '-nostdin', '-loglevel', 'error', '-xerror',
            '-probesize', '65536', '-analyzeduration', '1', '-r', str(FPS),
            '-f', 'hevc', '-i', 'pipe:0', '-map', '0:v:0', '-c:v', 'copy',
            '-bsf:v', 'hevc_metadata=video_full_range_flag=1:matrix_coefficients=5:'
            'colour_primaries=6:transfer_characteristics=6',
            '-tag:v', 'hvc1', '-video_track_timescale', str(FPS * 1000),
            '-flush_packets', '1', '-f', 'mp4', '-y', f'/proc/self/fd/{fd}']


def _worker(args, **kwargs):
    # The video service normally owns CPUs 4-7. Leave 6-7 for camera capture.
    cores = os.sched_getaffinity(0) & {4, 5}
    if cores:
        args = ['/usr/bin/taskset', '-c', ','.join(map(str, sorted(cores))), *args]
    return subprocess.Popen(args, bufsize=0, stderr=subprocess.PIPE, **kwargs)


def _probe(fd, frames, timeout):
    # Read the sample table and the beginning of the stream only. ARM decodes
    # every access unit on the local copy before acknowledging the move.
    proc = subprocess.run(['/usr/bin/ffprobe', '-v', 'error', '-probesize', '32768',
                           '-analyzeduration', '1', '-show_entries',
                           'stream=codec_name,width,height,nb_frames,avg_frame_rate,start_pts,'
                           'time_base,duration_ts,color_range,pix_fmt', '-of', 'json',
                           f'/proc/self/fd/{fd}'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          pass_fds=(fd,), timeout=timeout, check=True)
    s, = json.loads(proc.stdout)['streams']
    if not (s['codec_name'] == 'hevc' and (s['width'], s['height']) == (1280, 720)
            and int(s['nb_frames']) == frames and Fraction(s['avg_frame_rate']) == FPS
            and int(s['start_pts']) == 0
            and Fraction(s['time_base']) * int(s['duration_ts']) * FPS == frames
            and s['pix_fmt'] in ('yuvj420p', 'yuv420p') and s['color_range'] == 'pc'):
        raise HardwareVideoError('MP4 帧数、时间轴或图像格式不匹配 ' + str(s))
    return s['pix_fmt']


class _Lane:
    def __init__(self, name):
        self.name = name
        self.fd = self.encoder = self.mux = None
        self.frames = self.offset = 0

    def start(self):
        try:
            self.fd = os.memfd_create('piper-' + self.name)
            self.encoder = _worker(_encoder(), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            try:
                self.mux = _worker(_muxer(self.fd), stdin=self.encoder.stdout,
                                   stdout=subprocess.DEVNULL, pass_fds=(self.fd,))
            finally:
                self.encoder.stdout.close()
            os.set_blocking(self.encoder.stdin.fileno(), False)
            for child in (self.encoder, self.mux):
                os.set_blocking(child.stderr.fileno(), False)
        except (AttributeError, OSError, subprocess.SubprocessError, ValueError) as error:
            raise HardwareVideoError(f'{self.name} 无法启动硬编进程 {error}') from error

    def check(self, ending=False):
        for child in (self.encoder, self.mux):
            with _video_io(self.name):
                code = child.poll()
                message = child.stderr.read(4096)
            if message or (code is not None and (code != 0 or not ending)):
                detail = (message or b'').decode(errors='replace').strip()[-480:]
                raise HardwareVideoError(f'{self.name} 硬编管线异常 ({code}) {detail}')

    def append(self, jpeg):
        if not (jpeg[:2] == b'\xff\xd8' and jpeg[-2:] == b'\xff\xd9'):
            raise HardwareVideoError(self.name + ' 不完整的 MJPEG 帧')
        view = memoryview(jpeg)
        deadline = time.monotonic() + 1
        try:
            fd = self.encoder.stdin.fileno()
            while view:
                try:
                    written = os.write(fd, view)
                    if not written:
                        raise HardwareVideoError(self.name + ' 硬编输入中断')
                    view = view[written:]
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                        self.check()
                        raise HardwareVideoError(self.name + ' 硬编输入超时')
        except (OSError, ValueError) as error:
            self.check()
            raise HardwareVideoError(f'{self.name} 硬编进程中断 {error}') from error
        self.frames += 1

    def drain(self, ds, final=False, deadline=None):
        # FFmpeg's normal MP4 layout appends sample bytes, then moov. It
        # rewrites the size of mdat near offset 0 only after the last packet.
        with _video_io(self.name):
            size = os.fstat(self.fd).st_size
        end = size if final else size // BLOCK * BLOCK
        if end < self.offset:
            raise HardwareVideoError(self.name + ' MP4 被截断')
        if end > self.offset:
            ds.resize(end, axis=0)
        while self.offset < end:
            if deadline is not None:
                _remaining(deadline)
            pos = self.offset
            n = min(end - pos, BLOCK)
            with _video_io(self.name):
                data = os.pread(self.fd, n, pos)
            if len(data) != n:
                raise HardwareVideoError(self.name + ' MP4 读取不完整')
            ds[pos:pos+n] = np.frombuffer(data, dtype='u1')
            if pos >= PREFIX and not final:
                _release(self.fd, pos, n)
            self.offset += n
        if final:
            if not size:
                raise HardwareVideoError(self.name + ' MP4 为空')
            with _video_io(self.name):
                header = os.pread(self.fd, min(size, BLOCK), 0)
            if header[4:8] != b'ftyp' or b'mdat' not in header[:128]:
                raise HardwareVideoError(self.name + ' MP4 文件头异常')
            ds[:len(header)] = np.frombuffer(header, dtype='u1')

    def close(self):
        children = [p for p in (self.encoder, self.mux) if p is not None]
        # Try every cleanup even when a child pipe broke. Cleanup errors belong
        # to the video, not to the disk holding the episode.
        with _video_io(self.name), ExitStack() as cleanup:
            if self.fd is not None:
                cleanup.callback(os.close, self.fd)
                self.fd = None
            for child in children:
                cleanup.callback(child.wait, timeout=.3)
                for stream in (child.stdin, child.stdout, child.stderr):
                    if stream is not None:
                        cleanup.callback(stream.close)
            for child in children:
                if child.poll() is None:
                    cleanup.callback(child.kill)


class HardwareHEVC:
    def __init__(self, cfg):
        if not hardware_enabled(cfg):
            raise HardwareVideoError('当前采集模式不支持硬编')
        self.lanes = {cam['name']: _Lane(cam['name']) for cam in cfg['cameras']}
        if len(self.lanes) != 3:
            raise HardwareVideoError('相机编号重复')

    def start(self, f):
        f.attrs.update(image_encoding=f'H.265 HEVC RK3588 MPP fixed QP {QP}, MP4 per camera',
                       image_transport='camera MJPEG to local MPP JPEG decoder and HEVC encoder')
        for name, lane in self.lanes.items():
            f.create_dataset(IMAGES + name, (0,), maxshape=(None,), chunks=(BLOCK,), dtype='uint8')
            lane.start()

    def append(self, name, jpeg):
        self.lanes[name].append(jpeg)

    def drain(self, f):
        for name, lane in self.lanes.items():
            lane.check()
            lane.drain(f[IMAGES + name])

    def finish(self, f, frames, *, deadline=None):
        # Bound muxing for all episodes. The additional deadline for an aborted
        # episode also covers final HDF5 writes and the digest readback loop.
        mux_deadline = time.monotonic() + 6
        if deadline is not None:
            mux_deadline = min(mux_deadline, deadline)
        for lane in self.lanes.values():
            if frames < 1 or lane.frames != frames:
                raise HardwareVideoError(lane.name + ' 图像与动作帧数不匹配')
            with _video_io(lane.name):
                lane.encoder.stdin.close()
        formats = {}
        for name, lane in self.lanes.items():
            try:
                for child in (lane.encoder, lane.mux):
                    child.wait(timeout=_remaining(mux_deadline))
                lane.check(ending=True)
                formats[name] = _probe(lane.fd, frames, _remaining(mux_deadline))
            except (OSError, subprocess.SubprocessError, KeyError, ValueError,
                    TypeError, ZeroDivisionError) as error:
                raise HardwareVideoError(f'{name} MP4 收尾校验失败 {error}') from error
        # All muxes must finish before any eMMC readback consumes time.
        for name, lane in self.lanes.items():
            if deadline is not None:
                _remaining(deadline)
            ds = f[IMAGES + name]
            lane.drain(ds, final=True, deadline=deadline)
            sha = hashlib.sha256()
            for offset in range(0, len(ds), 1 << 20):
                if deadline is not None:
                    _remaining(deadline)
                sha.update(ds[offset:offset+(1 << 20)].tobytes())
            if deadline is not None:
                _remaining(deadline)
            ds.attrs.update(video_codec='hevc', video_container='mp4', video_frames=frames,
                            video_sha256=sha.hexdigest(), video_gop=GOP, video_pix_fmt=formats[name],
                            video_encoder='mpph265enc', video_rate_control='fixqp',
                            video_qp=QP, video_range='full')

    def close(self):
        with ExitStack() as cleanup:
            for lane in self.lanes.values():
                cleanup.callback(lane.close)
