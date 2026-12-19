#!/usr/bin/env python3
"""Read PiPER JPEG, H.264 or H.265 in sensor order, or unpack embedded MP4s.

    python episode_video.py episode_001649.hdf5 --output videos_001649

    with h5py.File(path) as recording:
        for index, rgb in enumerate(iter_rgb(recording, 'cam0')):
            action = recording['action'][index]

Use the original HDF5 timing datasets for sensor and command timestamps.
"""
from fractions import Fraction
import argparse
import hashlib
import io
import json
import os
import re
import tempfile
from pathlib import Path

import av
import cv2
import h5py
import numpy as np

from camera_roles import validate_recorded_camera_manifest
from storage import require_nvidia_path


ARCHIVE_CODECS = {'piper_h264_mp4_v1': 'h264', 'piper_hevc_mp4_v1': 'hevc'}


def archive_codec(recording):
    fmt = recording.attrs.get('archive_format')
    if fmt is None:
        return None
    if fmt not in ARCHIVE_CODECS:
        raise ValueError('Unsupported video archive format: ' + str(fmt))
    return ARCHIVE_CODECS[fmt]


def embedded_mp4(ds):
    codec = archive_codec(ds.file)
    if codec is None and 'video_codec' not in ds.attrs:
        return False
    if (not codec or ds.ndim != 1 or ds.dtype != np.uint8 or not len(ds)
            or ds.attrs.get('video_codec') != codec or ds.attrs.get('video_container') != 'mp4'
            or ds.attrs.get('video_frames', 0) <= 0):
        raise ValueError('Invalid archived video metadata: ' + ds.name)
    return True


def frame_count(ds):
    return int(ds.attrs['video_frames']) if embedded_mp4(ds) else len(ds)


def _verify_bytes(ds, output=None):
    digest = hashlib.sha256()
    block = 1 << 20
    for start in range(0, len(ds), block):
        chunk = ds[start:start + block]
        digest.update(chunk)
        if output is not None:
            output.write(chunk)
    if digest.hexdigest() != ds.attrs.get('video_sha256'):
        raise ValueError('Embedded MP4 SHA-256 mismatch: ' + ds.name)


def copy_mp4(ds, path):
    """Copy to a fresh file in the caller's staging directory."""
    if not embedded_mp4(ds):
        raise ValueError('This recording has no embedded MP4: ' + ds.name)
    with Path(path).open('xb') as output:
        _verify_bytes(ds, output)


class _VideoReader(io.RawIOBase):
    """Provide PyAV with seekable access to a single HDF5 byte dataset."""
    def __init__(self, ds):
        self.ds, self.pos = ds, 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, offset, whence=os.SEEK_SET):
        pos = {os.SEEK_SET: 0, os.SEEK_CUR: self.pos, os.SEEK_END: len(self.ds)}[whence] + offset
        if pos < 0:
            raise ValueError('Negative video offset')
        self.pos = pos
        return pos

    def readinto(self, buf):
        n = min(len(buf), len(self.ds) - self.pos)
        if n <= 0:
            return 0
        self.ds.read_direct(np.frombuffer(buf, dtype=np.uint8, count=n), np.s_[self.pos:self.pos+n])
        self.pos += n
        return n


def retime_hevc(ds, path, fps, timestamps):
    """Remux a fixed-grid archive without a second lossy encode, including B frames."""
    _verify_bytes(ds)
    ticks = np.rint(timestamps * 1000000).astype(np.int64)
    scale = Fraction(1, 1000000)

    def at(index):
        if index < 0:
            return round(index * 1000000 / fps)
        if index >= len(ticks):
            return int(ticks[-1]) + round((index + 1 - len(ticks)) * 1000000 / fps)
        return int(ticks[index])

    with _VideoReader(ds) as source, av.open(source, format='mp4') as video:
        if len(video.streams) != 1 or video.streams[0].codec_context.name != 'hevc':
            raise ValueError('Invalid archive codec')
        stream = video.streams[0]
        if stream.average_rate != fps:
            raise ValueError('Video frame rate mismatch')
        with av.open(str(path), 'w', options={'video_track_timescale': '1000000'}) as mux:
            out = mux.add_stream_from_template(stream, opaque=True)
            for packet in video.demux(stream):
                if not packet.size:
                    continue
                if packet.pts is None or packet.dts is None:
                    raise ValueError('Missing packet timestamp')
                display = packet.pts * packet.time_base * fps
                decode = packet.dts * packet.time_base * fps
                if (display.denominator != 1 or decode.denominator != 1
                        or not 0 <= display < len(ticks) or decode > display):
                    raise ValueError('Invalid archive time grid')
                index = int(decode)
                packet.stream = out
                packet.time_base = scale
                packet.pts = at(int(display))
                packet.dts = at(index)
                packet.duration = at(index+1) - at(index)
                mux.mux(packet)


def decode_mp4(source, count, fps, width, height, codec=None, timestamps=None):
    """Decode in display order. Check the supplied capture times or the fixed-rate archive grid."""
    with av.open(source, mode='r', format='mp4') as video:
        if len(video.streams) != 1 or len(video.streams.video) != 1:
            raise ValueError('Expected a single MP4 video stream')
        stream = video.streams.video[0]
        if (stream.codec_context.name not in ARCHIVE_CODECS.values()
                or (codec is not None and stream.codec_context.name != codec)
                or (stream.width, stream.height) != (width, height)
                or fps <= 0 or (timestamps is None and stream.average_rate != fps)):
            raise ValueError('Video codec, dimensions or frame rate mismatch')
        seen = 0
        for frame in video.decode(video=0):
            if frame.is_corrupt or (frame.width, frame.height) != (width, height):
                raise ValueError('Invalid video frame at index %d' % seen)
            if seen >= count:
                raise ValueError('Extra video frame')
            if frame.pts is None or frame.time_base is None:
                raise ValueError('Missing video timestamp')
            actual = frame.pts * frame.time_base
            if (actual * fps != seen if timestamps is None else
                    abs(float(actual) - timestamps[seen]) > 1e-6):
                raise ValueError('Video timestamp mismatch at index %d' % seen)
            seen += 1
            yield frame.to_ndarray(format='rgb24')
        if seen != count:
            raise ValueError('Video frame count mismatch')


def iter_rgb(recording, camera):
    """Yield one uint8 RGB frame per action from an open HDF5 episode."""
    cfg = json.loads(recording.attrs['config_json'])
    ds = recording['observations/images/' + camera]
    count = len(recording['action'])
    if frame_count(ds) != count:
        raise ValueError('Unequal image/action lengths')
    width, height = cfg['width'], cfg['height']
    if embedded_mp4(ds):
        _verify_bytes(ds)
        with _VideoReader(ds) as video:
            yield from decode_mp4(video, count, int(recording.attrs['fps']), width, height,
                                  codec=archive_codec(recording))
    else:
        for i in range(count):
            bgr = cv2.imdecode(ds[i], cv2.IMREAD_COLOR)
            if bgr is None or bgr.shape != (height, width, 3):
                raise ValueError('Invalid JPEG frame at index %d' % i)
            yield cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)


def extract(source, output):
    """Unpack all cameras as byte-identical MP4 files after full validation."""
    source, output = Path(source).resolve(), Path(output).absolute()
    require_nvidia_path(source)
    require_nvidia_path(output.resolve())
    if os.path.lexists(output):
        raise FileExistsError(output)
    with h5py.File(source, 'r') as f:
        codec = archive_codec(f)
        if codec is None:
            raise ValueError('Only H.264 and H.265 archives contain MP4 streams')
        cfg = json.loads(f.attrs['config_json'])
        validate_recorded_camera_manifest(f, cfg)
        cameras = [cam['name'] for cam in cfg['cameras']]
        if not cameras or set(cameras) != set(f['observations/images']):
            raise ValueError('Unexpected camera list')
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output.parent, suffix='.partial') as tmp:
            for name in cameras:
                if not re.fullmatch(r'[a-zA-Z0-9_-]+', name):
                    raise ValueError('Invalid camera name')
                ds = f['observations/images/' + name]
                path = Path(tmp) / (name + '.mp4')
                if frame_count(ds) != len(f['action']):
                    raise ValueError('Unequal image/action lengths')
                copy_mp4(ds, path)
                for _ in decode_mp4(str(path), len(f['action']), int(f.attrs['fps']),
                                    cfg['width'], cfg['height'], codec=codec):
                    pass
            if os.path.lexists(output):
                raise FileExistsError(output)
            Path(tmp).rename(output)
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('episode', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    print(extract(args.episode, args.output))
