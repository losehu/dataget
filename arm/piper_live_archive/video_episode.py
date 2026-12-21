"""Transcode one reviewed PiPER episode to a private, self-contained HDF5.

The caller verifies the source digest, owns staging/cleanup and publishes only
after convert() returns. This module never renames or removes any files.
"""
import errno
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

import av
import h5py
import numpy as np


H264_FORMAT = 'piper_h264_mp4_v1'
FORMAT = 'piper_hevc_mp4_v1'
IMAGES = '/observations/images'
BLOCK = 1 << 20
VIDEO = dict(video_codec='hevc', video_container='mp4', video_crf=21, video_gop=15,
             video_preset='fast', video_pix_fmt='yuv420p')


def _check(ok, reason):
    if not ok:
        raise ValueError(reason)


class TemporaryEncoderError(RuntimeError):
    """The encoder could not get resources. No candidate has been published."""


def _layout(src, source_sha, allow_h264):
    attrs = src.attrs
    _check(re.fullmatch('[0-9a-f]{64}', source_sha), 'invalid source SHA-256')
    previous = attrs.get('archive_format')
    if previous == H264_FORMAT and allow_h264 is True:
        _check(re.fullmatch('[0-9a-f]{64}', attrs.get('archive_source_sha256', ''))
               and 'JPEG' in attrs.get('archive_original_image_encoding', '').upper()
               and 'archive_previous_format' not in attrs, 'invalid H.264 source provenance')
    else:
        _check(previous is None and 'JPEG' in attrs['image_encoding'].upper(),
               'expected original JPEG episode or explicitly authorized H.264 migration')
    review = attrs.get('review_status')
    # Backspace finalizes a real, reviewed episode with complete=False.
    # Preserve that flag and exclude all actual recording failures.
    discarded = (review == 'discarded' and attrs.get('operator_discarded')
                 and attrs.get('quality_checked'))
    _check(review in ('accepted', 'discarded', 'retained_issues')
           and (attrs.get('complete') or discarded) and not attrs.get('diagnostic')
           and not attrs.get('error') and not attrs.get('quality_only_abort')
           and not json.loads(attrs.get('quality_json', '{}')).get('fatal_error'),
           'unreviewed, diagnostic or interrupted episode')
    return _dimensions(src, previous)


def _dimensions(src, previous):
    attrs = src.attrs
    cfg = json.loads(attrs['config_json'])
    w, h, fps = int(cfg['width']), int(cfg['height']), int(attrs['fps'])
    n = len(src['action'])
    _check(n > 0 and w > 0 and h > 0 and not (w % 2 or h % 2)
           and fps > 0 and fps == attrs['fps'] == cfg.get('fps', fps), 'invalid video dimensions or fps')
    cams = [c['name'] for c in cfg['cameras']]
    images = src[IMAGES]
    _check(cams and len(set(cams)) == len(cams) and set(images) == set(cams), 'camera set mismatch')
    for name in cams:
        ds = images[name]
        if previous == H264_FORMAT:
            legacy = dict(VIDEO, video_codec='h264', video_crf=18, video_frames=n)
            _check(all(ds.attrs.get(k) == v for k, v in legacy.items()),
                   'H.264 metadata mismatch: ' + name)
        else:
            _check(ds.shape == (n,) and h5py.check_dtype(vlen=ds.dtype) == np.dtype('uint8'),
                   'image/action mismatch: ' + name)
        for k, value in [('capture_width', w), ('capture_height', h), ('capture_fps', fps)]:
            _check(ds.attrs.get(k, value) == value, 'inconsistent ' + k + ': ' + name)
    for name in ['timestamp', 'observations/qpos', 'base/command', 'leader/qpos', 'timing/anchor_monotonic'] + [
            'timing/' + cam + '/capture_monotonic' for cam in cams]:
        if name in src:
            _check(len(src[name]) == n, 'unaligned ' + name)
    return cams, n, w, h, fps


def unchecked_discard(src):
    """Recognize only the old Backspace format, without making it encodable."""
    a = src.attrs
    if (a.get('review_status') != 'discarded' or 'quality_checked' in a
            or not isinstance(a.get('complete'), (bool, np.bool_)) or a['complete']
            or not isinstance(a.get('operator_discarded'), (bool, np.bool_)) or not a['operator_discarded']
            or any(k in a for k in ('archive_format', 'archive_encoder', 'video_finalized'))
            or 'JPEG' not in a.get('image_encoding', '').upper()
            or any(a.get(k) for k in ('diagnostic', 'error', 'quality_only_abort',
                                      'recording_aborted', 'retained_with_issues'))):
        return False
    quality = json.loads(a.get('quality_json', '{}'))
    if (quality.get('operator_discarded') is not True or 'quality_checked' in quality
            or quality.get('fatal_error') or quality.get('recording_aborted')):
        return False
    # A valid file digest alone cannot rule out a broken camera frame.
    for obj in _members(src):
        if not isinstance(obj, h5py.Group):
            _check_dataset(obj)
    cameras, _, w, h, _ = _dimensions(src, None)
    for name in cameras:
        for _ in _jpeg_frames(src[IMAGES][name], w, h):
            pass
    return True


def _header(src, source_sha):
    old = src.attrs
    attrs = dict(archive_format=FORMAT, archive_source_sha256=source_sha,
                 archive_original_sha256=source_sha,
                 archive_original_image_encoding=old['image_encoding'],
                 image_encoding='H.265 HEVC CRF 21, MP4 per camera; frame i matches action[i]')
    if old.get('archive_format') == H264_FORMAT:
        attrs.update(archive_previous_format=H264_FORMAT,
                     archive_original_sha256=old['archive_source_sha256'],
                     archive_original_image_encoding=old['archive_original_image_encoding'])
    return attrs


def _copy_attrs(src, dst):
    for key, value in src.attrs.items():
        dst.attrs.create(key, value, dtype=src.attrs.get_id(key).dtype)


def _check_dataset(obj):
    _check(isinstance(obj, h5py.Dataset) and not obj.is_virtual and not obj.external
           and not h5py.check_dtype(ref=obj.dtype), 'unsupported data: ' + obj.name)


def _members(group):
    # These are self-contained files. Do not silently drop aliases or copy
    # links/references that would break after replacement of the source.
    for name in group:
        _check(isinstance(group.get(name, getlink=True), h5py.HardLink), 'unexpected link: ' + name)
        obj = group[name]
        _check(h5py.h5o.get_info(obj.id).rc == 1, 'unexpected alias: ' + name)
        yield obj
        if isinstance(obj, h5py.Group):
            yield from _members(obj)


def _jpeg_frames(src, w, h):
    decoder = av.CodecContext.create('mjpeg', 'r')
    decoder.thread_count = 1
    decoder.options = {'err_detect': 'explode'}
    for i in range(len(src)):
        jpeg = src[i].tobytes()
        _check(jpeg.startswith(b'\xff\xd8') and jpeg.endswith(b'\xff\xd9'),
               f'incomplete JPEG: {src.name}[{i}]')
        frame, = decoder.decode(av.Packet(jpeg))
        _check(not frame.is_corrupt and (frame.width, frame.height) == (w, h),
               f'invalid JPEG: {src.name}[{i}]')
        yield frame


def _encode(frames, video, w, h, fps):
    period = Fraction(1, fps)
    with av.open(video, mode='w', format='mp4') as mux:
        stream = mux.add_stream('libx265', rate=fps)
        stream.width, stream.height, stream.pix_fmt = w, h, VIDEO['video_pix_fmt']
        stream.options = {'preset': VIDEO['video_preset'], 'crf': str(VIDEO['video_crf']),
                          'g': str(VIDEO['video_gop']),
                          # Avoid x265's per-NUMA-node worker pools and open GOPs.
                          'x265-params': 'pools=none:frame-threads=3:log-level=error:open-gop=0'}
        stream.codec_context.codec_tag = 'hvc1'
        stream.thread_count = 3
        # MJPEG uses full-range JPEG YCbCr. swscale converts yuvj* to
        # limited-range yuv420p. Tag the corresponding 601 matrix explicitly.
        stream.codec_context.color_range = 1
        stream.codec_context.colorspace = 5
        for i, frame in enumerate(frames):
            frame = frame.reformat(format='yuv420p')
            frame.pts, frame.time_base = i, period
            frame.color_range, frame.colorspace = 1, 5
            # Independent JPEG inputs are all I frames. Let x265 choose GOPs.
            frame.pict_type = av.video.frame.PictureType.NONE
            for packet in stream.encode(frame):
                mux.mux(packet)
        for packet in stream.encode():
            mux.mux(packet)


def _embed(src, dst, folder, n, w, h, fps):
    # Only one camera at a time. Migration decodes the verified H.264 MP4
    # directly in display order without intermediate JPEG or RGB conversion.
    if src.file.attrs.get('archive_format') == H264_FORMAT:
        frames = _video_frames(src, folder, n, w, h, fps, 'h264')
    else:
        frames = _jpeg_frames(src, w, h)
    with tempfile.TemporaryFile(dir=folder) as video:
        try:
            _encode(frames, video, w, h, fps)
        except (av.error.ExternalError, av.error.MemoryError) as exc:
            raise TemporaryEncoderError(str(exc)) from exc
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EBUSY, errno.EINTR, errno.ETIMEDOUT, errno.ENOMEM):
                raise
            raise TemporaryEncoderError(str(exc)) from exc
        size = video.seek(0, os.SEEK_END)
        ds = dst.create_dataset(src.name, (size,), dtype='u1')
        digest = hashlib.sha256()
        video.seek(0)
        for pos in range(0, size, BLOCK):
            block = video.read(BLOCK)
            digest.update(block)
            ds[pos:pos + len(block)] = np.frombuffer(block, dtype='u1')
        _copy_attrs(src, ds)
        ds.attrs.update(**VIDEO, video_frames=n, video_sha256=digest.hexdigest())


def _equal(a, b):
    a, b = np.asarray(a), np.asarray(b)
    if a.shape != b.shape or a.dtype != b.dtype:
        return False
    # Compare numeric payloads bit for bit, including NaNs and signed zeros.
    return np.array_equal(a, b) if a.dtype.hasobject else a.tobytes() == b.tobytes()


def _verify_attrs(src, dst, extra=None):
    expected = dict(src.attrs)
    expected.update(extra or {})
    _check(set(expected) == set(dst.attrs), 'attribute set mismatch: ' + src.name)
    for key, value in expected.items():
        _check(_equal(value, dst.attrs[key]), f'attribute mismatch: {src.name}/{key}')


def _verify_data(a, b):
    _check(a.dtype == b.dtype and a.shape == b.shape, 'dataset mismatch: ' + a.name)
    if not a.shape:
        _check(_equal(a[()], b[()]), 'value mismatch: ' + a.name)
        return
    step = max(1, BLOCK // max(1, a.dtype.itemsize * int(np.prod(a.shape[1:]))))
    for pos in range(0, len(a), step):
        _check(_equal(a[pos:pos + step], b[pos:pos + step]), 'data mismatch: ' + a.name)


def _video_frames(ds, folder, n, w, h, fps, codec, *, hardware=False):
    _check(ds.ndim == 1 and ds.dtype == np.dtype('u1') and len(ds), 'invalid MP4 array')
    digest = hashlib.sha256()
    with tempfile.TemporaryFile(dir=folder) as video:
        for pos in range(0, len(ds), BLOCK):
            block = ds[pos:pos + BLOCK].tobytes()
            digest.update(block)
            video.write(block)
        _check(digest.hexdigest() == ds.attrs['video_sha256'], 'MP4 SHA-256 mismatch: ' + ds.name)
        video.seek(0)
        with av.open(video, mode='r', format='mp4') as media:
            stream, = media.streams
            stream.thread_count = 2
            stream.codec_context.options = {'err_detect': 'explode'}
            _check(stream.type == 'video' and stream.codec_context.name == codec
                   and stream.average_rate == fps and stream.frames == n, 'MP4 header mismatch: ' + ds.name)
            formats = ('yuv420p', 'yuvj420p') if hardware else ('yuv420p',)
            count, last_key = 0, -VIDEO['video_gop']
            for frame in media.decode(video=0):
                if frame.key_frame:
                    last_key = count
                _check(count - last_key < VIDEO['video_gop'], 'excessive GOP: ' + ds.name)
                _check(not frame.is_corrupt and (frame.width, frame.height) == (w, h)
                       and frame.format.name in formats and frame.pts is not None
                       and frame.pts * frame.time_base == Fraction(count, fps),
                       f'bad video frame or timestamp: {ds.name}[{count}]')
                count += 1
                yield frame
            _check(count == n, 'decoded frame count mismatch: ' + ds.name)


class AbortedRecording(ValueError):
    """Confirmed recorder abort. Keep for diagnostics and never approve deletion."""


def _confirmed_abort(attrs, episode_id, frames, status, report):
    # Backspace also produces complete=False. A review can move an aborted
    # HDF5 into discarded/ and remove ".aborted" from the filename.
    error = attrs.get('error', '')
    marked = 'recording_aborted' in attrs or 'video_finalized' in attrs
    if marked:
        _check(all(isinstance(attrs.get(k), (bool, np.bool_))
                   for k in ('recording_aborted', 'video_finalized')), 'invalid Cat video state')
        if not attrs['recording_aborted']:
            _check(attrs['video_finalized'] and not error and report is None,
                   'inconsistent Cat video state')
            return False
    elif report is None and not error:
        return False
    _check(status in ('pending', 'discarded', 'retained_issues')
           and attrs.get('complete', True) == False
           and isinstance(error, str) and error.strip(), 'inconsistent Cat abort')
    if report is not None:
        # Read only the sidecar fetched and checksummed in the same transfer.
        # The path in the report is historical data, never a path to open.
        data = json.loads(report.read_text())
        _check(data.get('recording_host') == 'cat' and data.get('error') == error
               and data.get('frames') == frames
               and Path(data.get('path', '')).name == f'episode_{episode_id:06d}.aborted.hdf5',
               'Cat abort report does not match recording')
    else:
        _check(marked, 'missing Cat abort report')
    return True


def _unjoined_local_can(attrs, status, aborted):
    """Only an interrupted or explicitly discarded local-CAN recording may skip join_host."""
    version = attrs.get('local_can_version')
    if (attrs.get('recording_host') != 'cat' or not isinstance(version, (int, np.integer))
            or isinstance(version, bool) or version != 1 or 'host_metadata_matched_frames' in attrs
            or not isinstance(attrs.get('complete'), (bool, np.bool_)) or attrs['complete']):
        return False
    if aborted:
        # _confirmed_abort already checked the evidence. Never authorize a move.
        return True

    # A complete recording discarded *at review* still requires all host data.
    # Backspace skips the join before closing the file and records that decision.
    if (status != 'discarded' or attrs.get('diagnostic') or attrs.get('quality_only_abort')
            or attrs.get('retained_with_issues') or 'recording_aborted' not in attrs
            or not all(isinstance(attrs.get(k), (bool, np.bool_)) and attrs[k]
                       for k in ('operator_discarded', 'quality_checked'))):
        return False
    quality = json.loads(attrs.get('quality_json', '{}'))
    local = quality.get('local_can', {})
    return (quality.get('operator_discarded') is True and not quality.get('fatal_error')
            and not quality.get('recording_aborted') and local.get('version') == 1
            and local.get('host_metadata_matched_frames') == 0)


def verify_cat(path, episode_id, frames, status, *, abort_report=None):
    """Verify Cat-native MP4s before the archive may delete their only source.

    Cat capture and ARM packing use the same container format, but the hardware
    encoder does not use x265 CRF. A legacy JPEG file needs no extra decoding.
    """
    with h5py.File(path, 'r') as f:
        attrs = f.attrs
        if 'archive_format' not in attrs and 'archive_encoder' not in attrs:
            # Fail closed on a partially labelled MP4, even when the transfer
            # checksum matches. Older JPEG recordings use vlen image rows.
            for ds in f.get(IMAGES, {}).values():
                _check('video_codec' not in ds.attrs and ds.dtype != np.dtype('u1'),
                       'missing MP4 format metadata: ' + ds.name)
            return False
        _check(attrs.get('archive_format') == FORMAT and attrs.get('archive_encoder') == 'rk3588_mpp',
               'unsupported Cat archive format')
        review = attrs['review_status']
        if review == 'accepted' and attrs.get('retained_with_issues'):
            review = 'retained_issues'
        # The collector adds episode_id at review. Before review the closed
        # filename provides the id and the source cannot be deleted.
        pending = status == 'pending' and Path(path).name == f'episode_{episode_id:06d}.aborted.hdf5'
        _check(attrs.get('episode_id', episode_id if pending else None) == episode_id
               and review == status and frames >= 0 and len(f.get('action', [])) == frames,
               'Cat video does not match manifest')
        aborted = _confirmed_abort(attrs, episode_id, frames, status, abort_report)
        if aborted and not attrs.get('video_finalized', False):
            raise AbortedRecording('Cat HEVC recording interrupted before finalization')
        _check(frames > 0, 'missing Cat video frames')
        cfg = json.loads(attrs['config_json'])
        w, h, fps = int(cfg['width']), int(cfg['height']), int(attrs['fps'])
        _check(w > 0 and h > 0 and fps > 0 and fps == attrs['fps'] == cfg.get('fps', fps),
               'invalid Cat video dimensions or fps')
        cams = [c['name'] for c in cfg['cameras']]
        _check(cams and len(set(cams)) == len(cams) and set(f[IMAGES]) == set(cams),
               'Cat camera set mismatch')
        if attrs.get('recording_mode') == 'cat_independent_v1' and attrs.get('complete'):
            _check(attrs.get('recording_host')=='cat' and attrs.get('local_can_version')==1
                   and attrs.get('action_source')=='follower_next_qpos_v1'
                   and cfg.get('independent_recording') is True and len(cams)==3
                   and bool(attrs.get('quality_checked')), 'unverified independent recording')
            quality=json.loads(attrs['quality_json'])
            _check(quality.get('recording_mode')=='cat_independent_v1', 'missing independent quality report')
            for group,width in [('commands',56),('feedback',8)]:
                base='local_can/'+group+'/'
                count=len(f[base+'monotonic'])
                _check(count>0 and f[base+'payload'].shape==(count,width)
                       and f[base+'first_id'].shape==(count,), 'incomplete local CAN '+group)
            for key,width in [('original_command',7), ('observations/qpos',7), ('action',7),
                              ('timing/state_source_monotonic',4),('timing/action_feedback_monotonic',4)]:
                _check(f[key].shape==(frames,width), 'invalid independent field '+key)
            for key in ['timing/action_sent_monotonic','timing/action_cutoff_monotonic']:
                _check(f[key].shape==(frames,), 'invalid independent time '+key)
        elif 'leader/qpos' in f:
            _check(len(f['leader/qpos']) == frames, 'unaligned leader/qpos')
        else:
            _check(_unjoined_local_can(attrs, status, aborted), 'missing leader/qpos')
        for name in ['timestamp', 'observations/qpos', 'timing/anchor_monotonic'] + [
                'timing/' + cam + '/capture_monotonic' for cam in cams]:
            _check(len(f[name]) == frames, 'unaligned ' + name)
        if 'base/command' in f:
            _check(len(f['base/command']) == frames, 'unaligned base/command')
        for cam in cams:
            ds = f[IMAGES][cam]
            _check(ds.attrs.get('video_codec') == 'hevc' and ds.attrs.get('video_container') == 'mp4'
                   and ds.attrs.get('video_frames') == frames and ds.attrs.get('video_gop') == 15
                   and ds.attrs.get('video_pix_fmt') in ('yuv420p', 'yuvj420p'),
                   'Cat video metadata mismatch: ' + cam)
            for _ in _video_frames(ds, Path(path).parent, frames, w, h, fps, 'hevc', hardware=True):
                pass
        if aborted:
            raise AbortedRecording('Cat HEVC recording aborted with finalized video')
        return True


def verify(source, output, source_sha, *, allow_h264=False):
    """Reopen both files, check every preserved field and fully decode the MP4s."""
    with h5py.File(source, 'r') as src, h5py.File(output, 'r') as dst:
        cams, n, w, h, fps = _layout(src, source_sha, allow_h264)
        _verify_attrs(src, dst, _header(src, source_sha))
        _check({x.name for x in _members(src)} == {x.name for x in _members(dst)}, 'HDF5 keys changed')
        for a in _members(src):
            b = dst[a.name]
            _check(type(a) == type(b), 'HDF5 object type changed: ' + a.name)
            if a.parent.name == IMAGES:
                _verify_attrs(a, b, dict(VIDEO, video_frames=n, video_sha256=b.attrs['video_sha256']))
                for _ in _video_frames(b, Path(output).parent, n, w, h, fps, VIDEO['video_codec']):
                    pass
            else:
                _verify_attrs(a, b)
                if isinstance(a, h5py.Dataset):
                    _verify_data(a, b)
    return dict(frames=n, cameras=cams, fps=fps, width=w, height=h)


def convert(source, output, source_sha, *, allow_h264=False):
    """Encode to an exclusively created staging filename; never modify source."""
    with h5py.File(source, 'r') as src:
        _, n, w, h, fps = _layout(src, source_sha, allow_h264)
        with h5py.File(output, 'x') as dst:
            _copy_attrs(src, dst)
            dst.attrs.update(_header(src, source_sha))
            for obj in _members(src):
                if isinstance(obj, h5py.Group):
                    _copy_attrs(obj, dst.create_group(obj.name))
                elif obj.parent.name == IMAGES:
                    _embed(obj, dst, Path(output).parent, n, w, h, fps)
                else:
                    _check_dataset(obj)
                    src.copy(obj, dst, name=obj.name)
    with Path(output).open('rb') as f:
        os.fsync(f.fileno())
    return verify(source, output, source_sha, allow_h264=allow_h264)
