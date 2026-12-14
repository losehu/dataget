"""Summarise successful commands and their preceding feedback, or read legacy NPZ logs.

Usage: python analyze_mit_telemetry.py [file.npz]
"""
import sys
from pathlib import Path

import numpy as np


def speed_rad_s(q, t):
    """q is already in radians. Do not infer velocities from duplicate time bins."""
    if len(t) < 3 or np.any(np.diff(t) <= 0):
        return None
    return np.gradient(q, t, axis=0)


def magnitude(a):
    finite = np.abs(a[np.isfinite(a)])
    return finite.max() if finite.size else float('nan')


def summarize(path):
    with np.load(path, allow_pickle=False) as z:
        d = z['data'].astype(float)
        stop = str(z['stop_reason'])
    if d.ndim != 2 or d.shape[1] < 26:
        raise ValueError('遥测列数不正确')
    d = d[np.isfinite(d[:, 0])]
    if not len(d):
        raise ValueError('没有有效遥测时间戳')
    t = d[:, 0] - d[0, 0]
    target, q = d[:, 1:7], d[:, 7:13]
    eff, tau, mit = d[:, 13:19], d[:, 19:25], d[:, 25] > .5
    print(path.name, '| rows %d | %.3f s | MIT rows %d | stop: %s' %
          (len(d), t[-1], mit.sum(), stop))
    missing = int(np.sum(~np.isfinite(eff).all(axis=1)))
    if missing:
        print('力矩反馈无效 %d / %d 行' % (missing, len(t)))
    if d.shape[1] >= 27:
        delta = (d[:, 26] - d[:, 0]) * 1000
        valid = np.isfinite(delta)
        if np.any(valid):
            print('控制周期开始至指令发送 p50 %.3f ms，p95 %.3f ms' %
                  tuple(np.percentile(delta[valid], [50, 95])))
        # v2 rows include this cycle's command, issued *after* measuring q.
        # Tracking error can only be compared to an earlier command.
        target = np.vstack((np.full((1, 6), np.nan), target[:-1]))
    else:
        print('旧版遥测缺少发送时刻，不能据此确认指令与反馈的相位。')
    err = np.degrees(target - q)
    vel = speed_rad_s(q, t)
    if vel is None:
        print('时间戳重复或倒退 %d 次，有效行 %d。跳过依赖速度的刚度估算。' %
              (int((np.diff(t) <= 0).sum()), len(t)))
    tail = t > t[-1] - .5
    print('joint | max|err|° | max|τ| Nm | τ@stop Nm | err@stop ° | k_fw Nm/rad (pos mode) | max|t_ref| Nm')
    for j in range(6):
        e, f = err[:, j], eff[:, j]
        sel = np.isfinite(f) & np.isfinite(e) & ~mit & (np.abs(e) > 1)
        sel &= (np.abs(vel[:, j]) < .3) if vel is not None else False
        k = float('nan')
        if sel.sum() > 30:
            design = np.c_[np.radians(e[sel]), np.ones(sel.sum())]
            k = np.linalg.lstsq(design, f[sel], rcond=None)[0][0]
        tail_f, tail_e = f[tail & np.isfinite(f)], e[tail & np.isfinite(e)]
        print('J%d    | %8.1f | %8.2f | %9.2f | %9.1f | %10.1f (%d pts)        | %6.2f' % (
            j+1, magnitude(e), magnitude(f), tail_f.mean() if tail_f.size else float('nan'),
            tail_e.mean() if tail_e.size else float('nan'), k, sel.sum(), magnitude(tau[:, j])))


if __name__ == '__main__':
    default_dir = Path(__file__).resolve().parent / 'logs'
    path = (Path(sys.argv[1]) if len(sys.argv) > 1
            else max(default_dir.glob('mit_telemetry_*.npz'), key=lambda p: p.stat().st_mtime, default=None))
    if path is None:
        raise SystemExit('尚无 MIT 遥测文件')
    summarize(path)
