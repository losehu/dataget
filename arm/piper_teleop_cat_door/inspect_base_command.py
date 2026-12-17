#!/usr/bin/env python3
"""回读一条 episode 的底盘手柄指令列，核对数值、年龄和缺失。

    inspect_base_command.py /mnt/piper_cat/raw/episode_001418.hdf5

存的是归一化手柄量 u=(x,y,yaw)∈[-1,1]（操作员指令），不是实测速度、不是 m/s。
板端直采按 CAN 下发时刻计算指令年龄。旧版按主机控制周期时刻计算。
"""
import json
import sys

import numpy as np
from base_quality import COMMAND_TIME, inspect_base, reference_for
try:
    import h5py
except ImportError:
    import native_hdf5 as h5py


def main(path):
    with h5py.File(path) as f:
        quality = json.loads(f.attrs.get('quality_json', '{}'))
        frames = len(f['action'])
        print('文件:', path)
        print('任务:', f.attrs.get('task'))
        print('帧数: %d   质检 issues: %s' % (frames, quality.get('issues') or '无'))
        print('质检底盘统计:', {k: v for k, v in quality.items() if k.startswith('base_')} or '无')
        cfg = json.loads(f.attrs.get('config_json', '{}'))
        check = {'issues': []}
        inspect_base(f, cfg, check, frames)
        reference = reference_for(f, cfg)
        print('手柄指令年龄基准', reference)
        for error in check['issues']:
            print(error)
        if 'base/command' not in f:
            if not check['issues']:
                print('这条没有底盘列')
            return int(bool(check['issues']))
        if 'base_command_frames_stale' not in check:
            return 1
        command = np.asarray(f['base/command'][:], dtype=float)
        stamp = np.asarray(f[COMMAND_TIME][:], dtype=float)
        control = np.asarray(f[reference][:], dtype=float)
        present = np.isfinite(command).all(axis=1) & np.isfinite(stamp) & np.isfinite(control)
        missing = np.flatnonzero(~present)
        print('\n每帧列 base/command: %d 行（action %d 行），缺失 %d 行' %
              (len(command), frames, len(missing)))
        if len(missing):
            print('缺失帧索引:', missing[:20].tolist(), '...' if len(missing) > 20 else '')
            edge = [i for i in missing if i in (0, 1, len(command) - 1, len(command) - 2)]
            print('其中落在首尾两帧的:', edge or '无')
        if not present.any():
            return 1
        ages = (control - stamp)[present] * 1000
        print('年龄 ms: 中位 %.1f  p95 %.1f  最大 %.1f' %
              (np.median(ages), np.percentile(ages, 95), ages.max()))
        for i, name in enumerate(('x 前后', 'y 左右', 'yaw 转向')):
            values = command[present][:, i]
            print('%-8s 最小 %+.3f  最大 %+.3f  非零帧 %d/%d' %
                  (name, values.min(), values.max(), int((np.abs(values) > 1e-6).sum()), len(values)))
        if 'control/base_cmd' in f:
            raw = np.asarray(f['control/base_cmd'][:], dtype=float)
            raw_t = np.asarray(f['control/base_cmd_t'][:], dtype=float)
            good = np.isfinite(raw_t)
            unique = np.unique(raw_t[good])
            span = unique.max() - unique.min() if len(unique) > 1 else 0
            print('\n控制流 control/base_cmd: %d 行（缺失 %d），去重后 %d 条原始指令' %
                  (len(raw), int((~good).sum()), len(unique)))
            if span > 0:
                print('去重后的真实指令率: %.2f Hz（工控机 50 Hz 网格）' % ((len(unique) - 1) / span))
        print('\n语义:', f.attrs.get('base_command_semantics', '（无属性）')[:120], '…')
    return int(bool(check['issues']))


if __name__ == '__main__':
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else '/mnt/piper_cat/raw/episode_000001.hdf5'))
