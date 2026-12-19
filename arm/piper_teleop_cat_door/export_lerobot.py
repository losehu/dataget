#!/usr/bin/env python3
"""Export complete MJPEG, H.264 or H.265 episodes to LeRobot v2.1.

Fixed-grid H.265 MP4s are copied unchanged. Irregular capture times use VFR. JPEG and legacy H.264
inputs are encoded as H.265 CRF 21 for export only. Source files are read-only.
The output path must not exist. Diagnostic/aborted files are excluded by default.
"""
from fractions import Fraction
import argparse
import json
import os
import tempfile
from pathlib import Path

import av
import h5py
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from camera_roles import camera_manifest, write_export_camera_manifest, validate_recorded_camera_manifest
from episode_video import retime_hevc, copy_mp4, decode_mp4, embedded_mp4, frame_count, iter_rgb
from action_alignment import alignment_limits, inspect_actions
from storage import MOUNT, require_nvidia_path, require_storage


def stats(a):
    a = np.asarray(a, dtype=np.float64)
    return {**{k: np.atleast_1d(getattr(a, k)(axis=0)).tolist() for k in ('min', 'max', 'mean', 'std')},
            'count': [len(a)]}


def capture_grid(f, camera, count):
    key = 'timing/' + camera + '/capture_monotonic'
    if key not in f:
        key = 'timing/anchor_monotonic'
    stamps = np.asarray(f[key][:], dtype=np.float64)
    if stamps.shape != (count,) or not np.all(np.isfinite(stamps)):
        raise ValueError('Invalid capture timestamps')
    times = stamps - stamps[0]
    if np.any(np.diff(np.rint(times * 1e6)) <= 0):
        raise ValueError('Capture timestamps must increase')
    return times


def _encode_hevc(ds, path, fps, width, height, timestamps=None):
    with av.open(str(path), 'w') as container:
        stream = container.add_stream('libx265', rate=fps)
        stream.width, stream.height, stream.pix_fmt = width, height, 'yuv420p'
        stream.options = {'crf': '21', 'preset': 'fast', 'g': '15',
                          'x265-params': 'pools=none:frame-threads=3:log-level=error:open-gop=0'}
        stream.codec_context.codec_tag = 'hvc1'
        stream.thread_count = 3
        if timestamps is not None:
            stream.time_base = stream.codec_context.time_base = Fraction(1, 1000000)
        for i, rgb in enumerate(iter_rgb(ds.file, ds.name.rsplit('/', 1)[-1])):
            frame = av.VideoFrame.from_ndarray(rgb, format='rgb24')
            if timestamps is None:
                frame.pts = i
            else:
                frame.time_base = stream.codec_context.time_base
                frame.pts = round(timestamps[i] * 1e6)
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)


def encode(ds, path, fps, width, height, timestamps=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if timestamps is not None and np.allclose(
            timestamps, np.arange(len(timestamps))/fps, atol=5e-7, rtol=0):
        timestamps = None
    if embedded_mp4(ds) and ds.attrs['video_codec'] == 'hevc':
        if timestamps is None:
            copy_mp4(ds, path)
        else:
            retime_hevc(ds, path, fps, timestamps)
    else:
        _encode_hevc(ds, path, fps, width, height, timestamps)
    count = frame_count(ds)
    rgb_sum = np.zeros(3)
    rgb_sum2 = np.zeros(3)
    rgb_min, rgb_max = np.ones(3), np.zeros(3)
    pixels = 0
    # Verify the exact training video and compute statistics from its decoded pixels.
    for rgb in decode_mp4(str(path), count, fps, width, height, codec='hevc', timestamps=timestamps):
        sampled = rgb[::8, ::8].reshape(-1, 3).astype(np.float64) / 255
        rgb_sum += sampled.sum(0)
        rgb_sum2 += (sampled ** 2).sum(0)
        rgb_min = np.minimum(rgb_min, sampled.min(0))
        rgb_max = np.maximum(rgb_max, sampled.max(0))
        pixels += len(sampled)
    mean = rgb_sum / pixels
    st = {'min': rgb_min, 'max': rgb_max, 'mean': mean,
          'std': np.sqrt(np.maximum(rgb_sum2 / pixels - mean ** 2, 0))}
    for k in ('min', 'max', 'mean', 'std'):
        st[k] = np.array(st[k]).reshape(3, 1, 1).tolist()
    st['count'] = [count]
    return st


def export(raw, output, include_diagnostics=False):
    raw, output = Path(raw), Path(output)
    if os.path.lexists(output):
        raise FileExistsError('Refusing to overwrite: ' + str(output))
    require_nvidia_path(raw.resolve())
    require_nvidia_path(output.resolve())
    files = []
    for p in sorted(raw.glob('episode_*.hdf5')):
        if any(marker in p.name for marker in ('.partial.', '.aborted.', '.pending.')):
            continue
        source = p.resolve()
        require_nvidia_path(source)
        with h5py.File(p) as f:
            if not f.attrs.get('complete', False) or not f.attrs.get('quality_checked', True):
                continue
            if 'quality_checked' in f.attrs and 'quality_json' not in f.attrs:
                print('skip missing quality report:', p.name)
                continue
            if 'quality_json' in f.attrs and not f.attrs.get('diagnostic', False):
                try:
                    q = json.loads(f.attrs['quality_json'])
                except (TypeError, ValueError):
                    q = None
                if (not isinstance(q, dict) or q.get('issues') != [] or q.get('fatal_error')
                        or q.get('quality_checked', True) is not True or q.get('quality_only')
                        or q.get('dropped_control_samples') or q.get('arm_dropped_control_samples')):
                    print('skip failed quality report:', p.name)
                    continue
            if f.attrs.get('diagnostic', False) and not include_diagnostics:
                continue
            if not f.attrs.get('diagnostic', False):
                if f.attrs.get('review_status') != 'accepted' or f.attrs.get('retained_with_issues', False):
                    print('skip unreviewed or quality-flagged episode:', p.name)
                    continue
            recorded_cfg=json.loads(f.attrs['config_json'])
            if not f.attrs.get('diagnostic', False):
                audit = {'issues': []}
                if 'action' not in f or not len(f['action']):
                    print('skip missing actions:', p.name)
                    continue
                inspect_actions(f, recorded_cfg, audit, len(f['action']))
                if audit['issues']:
                    print('skip invalid per-view/action timing:', p.name, audit['issues'])
                    continue
            if not f.attrs.get('diagnostic', False) and 'timing/control_sample_age' in f:
                ages = np.asarray(f['timing/control_sample_age'][:], dtype=float) * 1000
                try:
                    limit = alignment_limits(recorded_cfg)[1]
                except ValueError:
                    limit = float('nan')
                if (not np.isfinite(limit) or limit <= 0 or not np.isfinite(ages).all()
                        or np.any((ages < 0) | (ages > limit)) or len(ages) != len(f['action'])):
                    print('skip invalid image/action timing:', p.name)
                    continue
            # A local archive still records its original SSHFS capture host.
            # Preserve the original storage rule when reading live recordings.
            if (source.is_relative_to(MOUNT) or output.resolve().is_relative_to(MOUNT)
                    or recorded_cfg.get('storage_host') != 'nvidia'):
                require_storage(dict(recorded_cfg, data_root=str(output.resolve())))
        files.append(p)
    if not files:
        raise ValueError('No complete training episodes. Diagnostic/aborted files are excluded.')
    output.parent.mkdir(parents=True, exist_ok=True)
    # Each attempt owns just its own staging path. An interrupted older export
    # is left intact and can never be mistaken for the new output.
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=output.name + '.', suffix='.partial') as tmp:
        partial = Path(tmp)
        _write_dataset(files, partial)
        if os.path.lexists(output):
            raise FileExistsError('Refusing to overwrite: ' + str(output))
        partial.rename(output)
    return output


def _write_dataset(files, partial):
    meta = partial / 'meta'
    meta.mkdir()
    tasks, episodes, episode_stats, provenance = [], [], [], []
    features, fps, cameras, config0 = None, None, None, None
    camera_roles = None
    total = 0
    for index, source in enumerate(files):
        with h5py.File(source) as f:
            cfg = json.loads(f.attrs['config_json'])
            validate_recorded_camera_manifest(f,cfg)
            names = [c['name'] for c in cfg['cameras']]
            this_fps = int(f.attrs['fps'])
            n = len(f['action'])
            if n < 2 or this_fps <= 0:
                raise ValueError('Invalid frame count or fps: ' + str(source))
            if config0 is None:
                config0, fps, cameras = cfg, this_fps, names
                camera_roles = camera_manifest(cfg)
                features = {key: {'dtype': 'float32', 'shape': [7],
                                  'names': ['j1', 'j2', 'j3', 'j4', 'j5', 'j6', 'gripper_width']}
                            for key in ('observation.state', 'action')}
                for name in cameras:
                    features['observation.images.' + name] = {
                        'dtype': 'video', 'shape': [cfg['height'], cfg['width'], 3],
                        'names': ['height', 'width', 'channel'],
                        'info': {'video.height': cfg['height'], 'video.width': cfg['width'],
                                 'video.codec': 'hevc', 'video.pix_fmt': 'yuv420p',
                                 'video.is_depth_map': False, 'video.fps': fps, 'video.channels': 3,
                                 'has_audio': False}}
                for key in ('timestamp', 'frame_index', 'episode_index', 'index', 'task_index'):
                    features[key] = {'dtype': 'float32' if key == 'timestamp' else 'int64', 'shape': [1], 'names': None}
            if this_fps != fps or any(cfg[k] != config0[k] for k in ('cameras', 'width', 'height', 'leader', 'follower', 'adapter_serials')):
                raise ValueError('Do not combine episodes with different camera/robot configurations')
            state = np.asarray(f['observations/qpos'], np.float32)
            action = np.asarray(f['action'], np.float32)
            if state.shape != (n, 7) or action.shape != (n, 7) or not np.isfinite(state).all() or not np.isfinite(action).all():
                raise ValueError('Invalid state/action shape or numbers')
            if any(frame_count(f['observations/images/' + name]) != n for name in cameras):
                raise ValueError('Unequal image/action lengths')
            measured = float(f.attrs.get('measured_fps', fps))
            if not np.isfinite(measured) or measured <= 0 or abs(measured - fps) > .5:
                raise ValueError('Recording rate deviates from configured fps: ' + str(source))
            task = str(f.attrs['task'])
            if task not in tasks:
                tasks.append(task)
            # One action per row. Give all views the same playback clock so a
            # lookup at the Parquet timestamp always selects that row.
            times = capture_grid(f, cameras[0], n)
            if np.any(np.diff(times.astype(np.float32)) <= 0):
                raise ValueError('Capture times collapse in LeRobot float32 timestamps')
            columns = {'observation.state': state, 'action': action,
                       'timestamp': times.astype(np.float32),
                       'frame_index': np.arange(n, dtype=np.int64),
                       'episode_index': np.full(n, index, np.int64),
                       'index': np.arange(total, total+n, dtype=np.int64),
                       'task_index': np.full(n, tasks.index(task), np.int64)}
            arrays = {k: (pa.FixedSizeListArray.from_arrays(pa.array(v.ravel()), 7)
                           if v.ndim == 2 else pa.array(v)) for k, v in columns.items()}
            path = partial / ('data/chunk-%03d/episode_%06d.parquet' % (index // 1000, index))
            path.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(pa.table(arrays), path)
            st = {k: stats(v) for k, v in columns.items()}
            for name in cameras:
                key = 'observation.images.' + name
                path = partial / ('videos/chunk-%03d/%s/episode_%06d.mp4' % (index // 1000, key, index))
                st[key] = encode(f['observations/images/' + name], path, fps, cfg['width'], cfg['height'], times)
            episodes.append({'episode_index': index, 'tasks': [task], 'length': n})
            episode_stats.append({'episode_index': index, 'stats': st})
            provenance.append({'episode_index': index, 'source': str(source.resolve()),
                               'diagnostic': bool(f.attrs.get('diagnostic', False)),
                               'measured_fps': measured, 'units': str(f.attrs['units']),
                               'camera_roles': camera_manifest(cfg)})
            total += n
            print('exported', index, n, source.name, flush=True)
    info = {'codebase_version': 'v2.1', 'robot_type': 'piper_single_follower',
            'total_episodes': len(files), 'total_frames': total, 'total_tasks': len(tasks),
            'total_videos': len(files) * len(cameras), 'total_chunks': (len(files)+999)//1000,
            'chunks_size': 1000, 'fps': fps, 'splits': {'train': '0:%d' % len(files)},
            'data_path': 'data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet',
            'video_path': 'videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4',
            'features': features, 'camera_roles': camera_roles}
    (meta / 'info.json').write_text(json.dumps(info, indent=2))
    write_export_camera_manifest(meta,config0)
    for name, rows in [('episodes.jsonl', episodes), ('episodes_stats.jsonl', episode_stats),
                       ('tasks.jsonl', [{'task_index': i, 'task': t} for i, t in enumerate(tasks)])]:
        (meta / name).write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows))
    (partial / 'provenance.json').write_text(json.dumps(provenance, ensure_ascii=False, indent=2))
    # Aggregate stats also support consumers expecting the older stats.json file.
    aggregate = {}
    for key in features:
        ss = [ep['stats'][key] for ep in episode_stats]
        weights = np.array([s['count'][0] for s in ss])
        mean = sum(np.asarray(s['mean']) * w for s, w in zip(ss, weights)) / weights.sum()
        variance = sum((np.asarray(s['std'])**2 + (np.asarray(s['mean']) - mean)**2) * w
                       for s, w in zip(ss, weights)) / weights.sum()
        aggregate[key] = {'min': np.min([s['min'] for s in ss], axis=0).tolist(),
                          'max': np.max([s['max'] for s in ss], axis=0).tolist(),
                          'mean': mean.tolist(), 'std': np.sqrt(variance).tolist(), 'count': [int(weights.sum())]}
    (meta / 'stats.json').write_text(json.dumps(aggregate))


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, default=Path(__file__).resolve().with_name('config.json'))
    p.add_argument('--raw', type=Path, help='defaults to the configured data_root/raw')
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--include-diagnostics', action='store_true', help='TEST ONLY: allow explicitly marked zero-label camera tests')
    a = p.parse_args()
    raw = a.raw if a.raw is not None else Path(json.loads(a.config.read_text())['data_root']) / 'raw'
    print(export(raw, a.output, a.include_diagnostics))
