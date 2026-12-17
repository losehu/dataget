"""Joystick timestamps for the original host stream and Cat-local recordings."""
import math

import numpy as np


CAT_REFERENCE = 'timing/action_sent_monotonic'
HOST_REFERENCE = 'timing/control_monotonic'
COMMAND_TIME = 'timing/base_command_monotonic'


def reference_for(f, cfg):
    local = (f.attrs.get('base_command_source') == 'cat_local' or
             cfg.get('base_command_source') == 'cat_local')
    return CAT_REFERENCE if local else HOST_REFERENCE


def inspect_base(f, cfg, report, n):
    """Use Cat's actual CAN submission time only for the Cat-local feed.

    Legacy host samples were read just after the cycle timestamp, so they can
    have a small negative age. Do not retroactively change that pairing.
    """
    issues = report['issues']
    reference = reference_for(f, cfg)
    local = reference == CAT_REFERENCE
    if 'base/command' not in f:
        if local or cfg.get('base_command_required'):
            report.update(base_command_frames=0, base_command_frames_missing=int(n))
            issues.append('缺少底盘手柄指令列，禁止训练导出')
        return
    if local:
        report.update(base_command_source='cat_local', base_command_reference=reference)
        if (f.attrs.get('base_command_source') != 'cat_local' or
                f.attrs.get('base_command_reference') != reference):
            issues.append('底盘手柄指令来源或时间基准异常，禁止训练导出')

    if f['base/command'].shape != (n, 3):
        issues.append('底盘手柄指令维度或帧数与动作不一致，禁止训练导出')
        return
    command = np.asarray(f['base/command'][:], dtype=float)
    present = np.isfinite(command).all(axis=1)
    report['base_command_frames'] = int(n)
    stale = 0
    if not all(key in f and f[key].shape == (n,) for key in (COMMAND_TIME, reference)):
        issues.append('底盘手柄时间戳或基准时刻缺失、长度异常，禁止训练导出')
    else:
        stamps = np.asarray(f[COMMAND_TIME][:], dtype=float)
        control = np.asarray(f[reference][:], dtype=float)
        ages = (control - stamps) * 1000
        present &= np.isfinite(ages)
        if present.any():
            values = ages[present]
            report['base_command_age_ms'] = dict(
                p50=float(np.percentile(values, 50)), p95=float(np.percentile(values, 95)),
                max=float(np.max(values)))
        limit = cfg.get('base_command_max_age_s', .3)
        if type(limit) not in (int, float) or not math.isfinite(limit) or limit <= 0:
            issues.append('底盘手柄指令年龄阈值异常，禁止训练导出')
            limit = .3
        if local:
            limit = min(.3, limit)
            future = int((present & (stamps > control)).sum())
            report['base_command_frames_future'] = future
            if future:
                issues.append('底盘手柄指令晚于从臂动作 %d 帧，禁止训练导出' % future)
        # Compare timestamps directly to keep the exact 300 ms boundary valid.
        stale = int((present & (stamps < control - limit)).sum())
        report['base_command_frames_stale'] = stale
    report['base_command_frames_missing'] = int((~present).sum())
    if report['base_command_frames_missing']:
        issues.append('底盘手柄指令缺失 %d 帧（共 %d 帧）' %
                      (report['base_command_frames_missing'], n))
    if stale:
        issues.append('底盘手柄指令超龄 %d 帧（阈值 %.0f ms）' % (stale, limit * 1000))
