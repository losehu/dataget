#!/usr/bin/env python3
"""Repair copies of board recordings whose feedback was anchored on the first camera.

Measured states are selected again from the saved raw CAN packets at the
midpoint of each camera group. Images, commands and capture times are untouched.
Source files are only read, and an existing output is never overwritten.
"""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil

import h5py
import numpy as np

from action_alignment import FEEDBACK_LABEL, inspect_actions

FEEDBACK_IDS = (0x2A5, 0x2A6, 0x2A7, 0x2A8)
ISSUE = '图像与从臂反馈偏差超过'


def digest(path):
    value = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            value.update(block)
    return value.hexdigest()


def audit(f):
    report = {'issues': []}
    inspect_actions(f, json.loads(f.attrs['config_json']), report, len(f['action']))
    return report


def affected(path):
    """True only for a finished, kept recording that this repair can address."""
    with h5py.File(path, 'r') as f:
        if (not f.attrs.get('complete') or not f.attrs.get('local_can_version') or f.attrs.get('diagnostic')
                or f.attrs.get('action_source') != FEEDBACK_LABEL or f.attrs.get('review_status') != 'accepted'
                or 'anchor_semantics' in f.attrs):
            return False
        return any(ISSUE in issue for issue in audit(f)['issues'])


def select(f, anchors):
    ids = f['local_can/feedback/first_id'][:]
    stamps = f['local_can/feedback/monotonic'][:]
    payload = f['local_can/feedback/payload'][:]
    times = np.empty((len(anchors), 4))
    state = np.empty((len(anchors), 7))
    for i, kind in enumerate(FEEDBACK_IDS):
        rows = np.flatnonzero(ids == kind)
        index = np.searchsorted(stamps[rows], anchors, side='right') - 1
        if np.any(index < 0):
            raise ValueError('首帧之前没有完整的从臂反馈')
        times[:, i] = stamps[rows][index]
        values = np.ascontiguousarray(payload[rows[index]]).view('>i4').astype(float)
        if i == 3:
            state[:, 6] = values[:, 0] / 1e6
        else:
            state[:, 2*i:2*i+2] = values * (np.pi / 180000)
    return times, state


def summary(values):
    return dict(p50=float(np.percentile(values, 50)), p95=float(np.percentile(values, 95)),
                max=float(np.max(values)))


def realign(f, source, source_sha):
    cfg = json.loads(f.attrs['config_json'])
    capture = np.stack([f['timing/' + c['name'] + '/capture_monotonic'][:] for c in cfg['cameras']])
    # Recreate the saved rows first. A mismatch means the raw stream cannot be trusted.
    times, state = select(f, f['timing/anchor_monotonic'][:])
    if (not np.array_equal(times, f['timing/state_source_monotonic'][:])
            or not np.allclose(state, f['observations/qpos'][:], atol=1e-6, rtol=0)):
        raise ValueError('原始 CAN 反馈无法重现已保存的关节状态')
    anchors = (capture.min(axis=0) + capture.max(axis=0)) / 2
    times, state = select(f, anchors)
    following = np.minimum(np.arange(len(anchors)) + 1, len(anchors) - 1)
    sent = f['timing/action_sent_monotonic'][:]
    age = anchors - sent
    f['timing/anchor_monotonic'][:] = anchors
    f['timing/state_source_monotonic'][:] = times
    f['timing/action_feedback_monotonic'][:] = times[following]
    f['observations/qpos'][:] = state
    f['action'][:] = f['observations/qpos'][:][following]
    f['timing/control_sample_age'][:] = age
    report = audit(f)
    quality = json.loads(f.attrs['quality_json'])
    kept = [issue for issue in quality.get('issues', []) if ISSUE not in issue]
    quality.update(report, issues=list(dict.fromkeys(kept + report['issues'])))
    if 'image_command_skew_ms' in quality:
        limit = quality.get('image_action_export_limit_ms', 20) / 1000
        quality['image_command_skew_ms'] = summary(age * 1000)
        quality['command_skew_over_limit_frames'] = int(((age < 0) | (age > limit)).sum())
    if 'image_feedback_source_age_ms' in quality:
        quality['image_feedback_source_age_ms'] = summary((anchors - times.min(axis=1)) * 1000)
    if 'frame_to_write_ms' in quality and 'timing/write_monotonic' in f:
        quality['frame_to_write_ms'] = summary((f['timing/write_monotonic'][:] - anchors) * 1000)
    quality['repair'] = dict(kind='feedback_anchor_midpoint', source=str(source), source_sha256=source_sha)
    f.attrs.update(
        observation_feedback_alignment='latest_local_packet_per_group_at_or_before_anchor',
        anchor_semantics='midpoint of the earliest and latest capture in the camera group',
        feedback_reanchored_from=str(source), feedback_reanchored_source_sha256=source_sha,
        feedback_reanchored_at=datetime.datetime.now().astimezone().isoformat(),
        control_sample_max_age_s=float(age.max()),
        quality_json=json.dumps(quality, ensure_ascii=False, allow_nan=False),
        retained_with_issues=bool(quality['issues']))
    return quality


def repair(source, target):
    source, target = Path(source).resolve(), Path(target)
    if os.path.lexists(target):
        raise FileExistsError('已有修正副本，不覆盖：' + str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.stem + '.partial.hdf5')
    before = digest(source)
    with open(source, 'rb') as src, open(partial, 'xb') as dst:
        try:
            shutil.copyfileobj(src, dst, 1 << 20)
            dst.flush()
            with h5py.File(partial, 'r+') as f:
                quality = realign(f, source, before)
            os.fsync(dst.fileno())
            if digest(source) != before:
                raise ValueError('修复期间原件发生变化')
            os.link(partial, target)  # Unlike rename, never replaces a file.
        finally:
            partial.unlink()
    return dict(source=str(source), source_sha256=before, file=str(target), sha256=digest(target),
                issues=quality['issues'], feedback_skew_ms=quality['image_feedback_skew_ms']['max'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path, help='归档根目录，内含 LubanCat_live_*')
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--limit', type=int)
    args = parser.parse_args()
    archive, output = args.archive.resolve(), args.output_dir.resolve()
    if output == archive or archive in output.parents:
        raise SystemExit('输出目录不能放在归档目录内')
    log = output / 'REPAIR.jsonl'
    made = failed = 0
    for source in sorted(archive.glob('LubanCat_live_*/raw/episode_*.hdf5')):
        if source.name.count('.') != 1:
            continue
        target = output / source.relative_to(archive)
        if os.path.lexists(target):
            continue
        try:
            if not affected(source):
                continue
            row = repair(source, target)
        except (OSError, ValueError, KeyError) as error:
            failed += 1
            print('%s 未修复：%s' % (source.name, error), flush=True)
            continue
        made += 1
        with open(log, 'a', encoding='utf-8') as stream:
            stream.write(json.dumps(row, ensure_ascii=False) + '\n')
        print('%s 最大偏差 %.1f ms，剩余问题 %s' % (source.name, row['feedback_skew_ms'], row['issues']), flush=True)
        if args.limit and made >= args.limit:
            break
    print('新修正 %d 条，失败 %d 条' % (made, failed))
    return bool(failed)


if __name__ == '__main__':
    raise SystemExit(main())
