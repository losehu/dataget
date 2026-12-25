"""Stream aligned DCXIN JPEG frames through the RK3588 JPEG and HEVC engines.

Only this episode's writer touches HDF5. Each lane has its own thread and pipes.
A picture is kept until its coded form has reached the muxer, so an encoder that
dies is replaced and continues with the first picture not yet stored. Damaged
pictures are found before encoding and replaced by a neighbour. A seekable anonymous file lets the MP4 muxer patch mdat at EOS. Publish
finished blocks to HDF5 throughout recording and release their backing pages.
"""
import ctypes
from collections import deque
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
import select
import subprocess
import threading
import time
from fractions import Fraction

import numpy as np

import jpeg_check


BLOCK = 128 * 1024
FPS = 30
GOP = 15
QP = 26
PREFIX = 8 * BLOCK
IMAGES = 'observations/images/'
BACKLOG = 90            # pictures a lane may hold, 3 s: a restart needs well under 1 s
IN_FLIGHT = 1           # pictures inside the encoder. mppjpegdec gives up with "failed to send
                        # packet" when several arrive while the encoder behind it still opens
QUIET = 8               # waiting pictures that a working encoder never exceeds
STALL = 2.              # seconds without output while more than QUIET wait
MAX_RESTARTS = 12       # per camera and recording; a damaged picture takes two
MAX_REPLACED = 5
FIRST_WAIT = 15         # pictures to wait for a sound one when the first is damaged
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


def _pinned(args):
    # The video service normally owns CPUs 4-7. Leave 6-7 for camera capture.
    cores = os.sched_getaffinity(0) & {4, 5}
    return ['/usr/bin/taskset', '-c', ','.join(map(str, sorted(cores))), *args] if cores else args


def _worker(args, **kwargs):
    return subprocess.Popen(_pinned(args), bufsize=0, stderr=subprocess.PIPE, **kwargs)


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


class _AccessUnits:
    """Split an Annex B HEVC stream into pictures.

    A picture is complete only once the next one begins. Whatever an encoder
    leaves behind when it dies is therefore never mistaken for a whole picture.
    """
    def __init__(self):
        self.data = bytearray()
        self.scan = 0
        self.picture = False

    def feed(self, data):
        self.data += data
        units = []
        while True:
            pos = self.data.find(b'\0\0\1', self.scan)
            if pos < 0:
                self.scan = max(0, len(self.data) - 2)
                return units
            if len(self.data) < pos + 6:
                self.scan = pos
                return units
            kind = self.data[pos+3] >> 1 & 0x3f
            coded = kind < 32
            begins = (self.data[pos+5] & 0x80) if coded else (
                kind in (32, 33, 34, 35, 39) or 41 <= kind <= 44 or 48 <= kind <= 55)
            if self.picture and begins:
                # A fourth zero byte before the start code belongs to it.
                cut = pos - 1 if self.data[pos-1] == 0 else pos
                units.append(bytes(self.data[:cut]))
                del self.data[:cut]
                pos -= cut
                self.picture = False
            self.picture = self.picture or coded
            self.scan = pos + 3

    def rest(self):
        return bytes(self.data) if self.picture else b''


def _sound(jpeg):
    """Does the hardware turn this single picture into exactly one coded picture?"""
    try:
        done = subprocess.run(_pinned(_encoder()), input=jpeg, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=2)
    except subprocess.TimeoutExpired:
        return False
    units = _AccessUnits()
    return not (done.returncode or done.stderr or units.feed(done.stdout)) and bool(units.rest())


class _Lane:
    def __init__(self, name, sound=None):
        self.name = name
        self.sound = sound           # None: damage is only noticed if the hardware stops
        self.checked = 0
        self.fd = self.encoder = self.mux = self.thread = self.error = None
        self.frames = self.offset = 0
        self.pending = deque()       # pictures done..frames, not in the muxer yet
        self.done = 0
        self.last = None             # the newest picture that is in the muxer
        self.ending = self.stopping = False
        self.restarts, self.replaced = [], []
        self.suspect_end = self.fruitless = 0
        self.lock = threading.Lock()
        self.wake = ()

    def start(self):
        try:
            self.fd = os.memfd_create('piper-' + self.name)
            self.mux = _worker(_muxer(self.fd), stdin=subprocess.PIPE,
                               stdout=subprocess.DEVNULL, pass_fds=(self.fd,))
            os.set_blocking(self.mux.stderr.fileno(), False)
            self.wake = os.pipe()
            for end in self.wake:
                os.set_blocking(end, False)
            self._open()
            self.thread = threading.Thread(target=self._run, name='hevc-' + self.name, daemon=True)
            self.thread.start()
        except (AttributeError, OSError, subprocess.SubprocessError, ValueError) as error:
            raise HardwareVideoError(f'{self.name} 无法启动硬编进程 {error}') from error

    def _open(self):
        with self.lock:
            if self.stopping:
                raise HardwareVideoError(self.name + ' 硬编已停止')
            self.encoder = _worker(_encoder(), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        for stream in (self.encoder.stdin, self.encoder.stdout, self.encoder.stderr):
            os.set_blocking(stream.fileno(), False)

    def _signal(self):
        try:
            os.write(self.wake[1], b'x')
        except BlockingIOError:
            pass                                   # it is already awake

    def check(self):
        if self.error is not None:
            raise HardwareVideoError(str(self.error)) from self.error
        with _video_io(self.name):
            code = self.mux.poll()
            message = self.mux.stderr.read(4096)
        if message or (code is not None and (code != 0 or not self.ending)):
            detail = (message or b'').decode(errors='replace').strip()[-480:]
            raise HardwareVideoError(f'{self.name} 硬编封装异常 ({code}) {detail}')

    def append(self, jpeg):
        if not (jpeg[:2] == b'\xff\xd8' and jpeg[-2:] == b'\xff\xd9'):
            raise HardwareVideoError(self.name + ' 不完整的 MJPEG 帧')
        if self.frames - self.done >= BACKLOG or self.error is not None:
            self.check()
            raise HardwareVideoError(self.name + ' 硬编输入超时')
        self.pending.append(jpeg)
        self.frames += 1                           # published after the picture itself
        self._signal()

    def end(self):
        self.ending = True
        self._signal()

    def join(self, timeout):
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise HardwareVideoError(self.name + ' H.265 视频收尾超时')
        self.check()

    def _run(self):
        try:
            while not self._encode():
                self._open()
            self.mux.stdin.close()
        except HardwareVideoError as error:
            self.error = error
        except Exception as error:                 # noqa: BLE001 - belongs to this video only
            self.error = HardwareVideoError(f'{self.name} 硬编管线异常 {error}')

    def _store(self, unit):
        if not self.pending:
            raise HardwareVideoError(self.name + ' 硬编输出多于输入')
        view = memoryview(unit)
        while view:
            view = view[os.write(self.mux.stdin.fileno(), view):]
        self.last = self.pending.popleft()
        self.done += 1

    def _replace(self, index, jpeg, reason=''):
        if jpeg is None or len(self.replaced) >= MAX_REPLACED:
            raise HardwareVideoError(f'{self.name} 连续收到损坏的图像，请检查相机的 USB 线 {reason}'.rstrip())
        self.pending[index - self.done] = jpeg
        self.replaced.append(index)
        print('%s damaged picture %d replaced' % (self.name, index + 1), flush=True)

    def _inspect(self, frames, ending):
        """Check the next picture once. False: wait, nothing sound to put in its place yet."""
        index = self.checked
        if self.sound is not None and not self.sound(self.pending[index - self.done]):
            before = self.pending[index - self.done - 1] if index > self.done else self.last
            if before is None:
                before = next((self.pending[i] for i in range(index + 1, frames) if self.sound(self.pending[i])), None)
                if before is None and not ending and frames - index < FIRST_WAIT:
                    return False
            self._replace(index, before)
        self.checked += 1
        return True

    def _encode(self):
        """Feed one encoder process. True: everything is stored. False: use another."""
        encoder, units = self.encoder, _AccessUnits()
        stdin, stdout, stderr = (s.fileno() for s in (encoder.stdin, encoder.stdout, encoder.stderr))
        sent, view, message, closed, reading = self.done, None, b'', False, [stdout, stderr]
        moved = time.monotonic()
        failed_at = None
        while stdout in reading:
            if self.stopping:
                raise HardwareVideoError(self.name + ' 硬编已停止')
            ending, frames = self.ending, self.frames
            coded = self.done + units.picture       # the newest one is out, but not known to be complete
            if (view is None and sent < frames and not closed and sent - coded < IN_FLIGHT
                    and (sent < self.checked or self._inspect(frames, ending))):
                view = memoryview(self.pending[sent - self.done])
            if view is None and ending and sent == frames and not closed:
                encoder.stdin.close()
                closed = True
            wanted = [stdin] if view is not None and not closed else []
            readable, writable, _ = select.select([*reading, self.wake[0]], wanted, [], .25)
            now = time.monotonic()
            if self.wake[0] in readable:
                os.read(self.wake[0], 4096)
            if stderr in readable:
                data = os.read(stderr, 4096)
                message += data
                if not data:
                    reading.remove(stderr)
            if stdout in readable:
                data = os.read(stdout, 65536)
                if not data:
                    reading.remove(stdout)
                for unit in units.feed(data):
                    self._store(unit)
                    moved = now
            if writable and failed_at is None:
                try:
                    view = view[os.write(stdin, view[:65536]):]
                    if not view:
                        view, sent = None, sent + 1
                except BlockingIOError:
                    pass
                except BrokenPipeError:
                    failed_at = now
            if message and failed_at is None:
                failed_at = now
            if frames - self.done <= QUIET and not closed:
                moved = now
            if failed_at is not None:
                # gst-launch prints its reason, then exits by itself.
                if closed is False:
                    view = None
                    encoder.stdin.close()
                    closed = True
                if now - failed_at > .5:
                    break
            elif now - moved > STALL:
                message = message or '编码器没有响应'.encode()
                break
        else:
            try:
                code = encoder.wait(timeout=1)
            except subprocess.TimeoutExpired:
                code = None
            if stderr in reading:
                message += encoder.stderr.read() or b''
            rest = units.rest()
            if (code == 0 and not message and failed_at is None and self.ending
                    and rest and self.done + 1 == sent == self.frames):
                self._store(rest)
                self._reap(encoder)
                return True
            message = message or ('编码器提前退出 (%s)' % code).encode()
        self._reap(encoder)
        self._recover(min(sent + 1, self.frames), message.decode(errors='replace') or '编码器中断输入')
        return False

    def _reap(self, encoder):
        if encoder.poll() is None:
            encoder.kill()
        encoder.wait(timeout=1)
        for stream in (encoder.stdin, encoder.stdout, encoder.stderr):
            stream.close()

    def _recover(self, end, reason):
        """Decide what the next encoder gets. Pictures done..end were in the failed one."""
        reason = ' '.join(reason.split())[-480:]
        print('%s hevc encoder failed at picture %d (%d in flight): %s' %
              (self.name, self.done + 1, end - self.done, reason), flush=True)
        if len(self.restarts) >= MAX_RESTARTS:
            raise HardwareVideoError(f'{self.name} 硬编管线反复异常 {reason}')
        self.restarts.append(self.done)
        if self.done >= self.suspect_end:
            # The first failure here. Most pass with a fresh encoder.
            self.suspect_end, self.fruitless = end, 0
            return
        # The same pictures failed twice: find out which one the hardware refuses.
        good = [self.stopping or _sound(self.pending[i]) for i in range(end - self.done)]
        self.suspect_end = max(self.suspect_end, end)
        if all(good):
            self.fruitless += 1
            if self.fruitless >= 2:
                raise HardwareVideoError(f'{self.name} 硬编管线反复异常 {reason}')
            return
        for i, sound in enumerate(good):
            if not sound:
                self._replace(self.done + i, self.pending[i-1] if i else self.last if self.last is not None
                              else self.pending[good.index(True)] if any(good) else None, reason)
        self.suspect_end = self.done               # with the damage gone, start counting again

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
        with self.lock:
            self.stopping = True                   # no new encoder from here on
            children = [p for p in (self.encoder, self.mux) if p is not None]
        # Try every cleanup even when a child pipe broke. Cleanup errors belong
        # to the video, not to the disk holding the episode. Runs bottom up.
        with _video_io(self.name), ExitStack() as cleanup:
            for descriptor in (self.fd, *self.wake):
                if descriptor is not None:
                    cleanup.callback(os.close, descriptor)
            self.fd, self.wake = None, ()
            for child in children:
                cleanup.callback(child.wait, timeout=.3)
                for stream in (child.stdin, child.stdout, child.stderr):
                    if stream is not None:
                        cleanup.callback(stream.close)
            if self.thread is not None:
                # It notices the killed children, or the flag within .25 s.
                cleanup.callback(self.thread.join, 1)
            for child in children:
                if child.poll() is None:
                    cleanup.callback(child.kill)


class HardwareHEVC:
    def __init__(self, cfg):
        if not hardware_enabled(cfg):
            raise HardwareVideoError('当前采集模式不支持硬编')
        self.lanes = {cam['name']: _Lane(cam['name'], jpeg_check.sound) for cam in cfg['cameras']}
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

    def repairs(self):
        return {name: dict(restarts=list(lane.restarts), replaced=list(lane.replaced))
                for name, lane in self.lanes.items() if lane.restarts or lane.replaced}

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
                lane.end()
        formats = {}
        for name, lane in self.lanes.items():
            try:
                lane.join(_remaining(mux_deadline))
                lane.mux.wait(timeout=_remaining(mux_deadline))
                lane.check()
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
