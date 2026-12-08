"""Summarise logs/mit_telemetry_*.npz (latest by default).

  python analyze_mit_telemetry.py [file.npz]

Per joint: max tracking error, max |torque| measured (0x251-0x256), torque in the last 0.5 s
before the stop, and in position-mode rows the firmware's effective stiffness
k = d(torque)/d(error) (least squares with offset, |error| > 1 deg, slow motion only).
k (Nm/rad) is the starting point for mit_assist.kp: same stiffness as today, the pull-back
t_ref then adds on top.
"""
import sys
from pathlib import Path

import numpy as np

path = Path(sys.argv[1]) if len(sys.argv) > 1 else max(
    (Path(__file__).resolve().parent / 'logs').glob('mit_telemetry_*.npz'), key=lambda p: p.stat().st_mtime)
z = np.load(path, allow_pickle=False)
d = z['data'].astype(float)
d = d[np.isfinite(d[:, 0])]
t = d[:, 0] - d[0, 0]
target, q, eff, tau, mit = d[:, 1:7], d[:, 7:13], d[:, 13:19], d[:, 19:25], d[:, 25] > .5
err = np.degrees(target - q)
print(path.name, '| rows %d | %.1f s | MIT rows %d | stop: %s' % (len(d), t[-1], mit.sum(), z['stop_reason']))
if not np.isfinite(eff).any():
    print('没有力矩反馈（LubanCat 未转发 0x251-0x256）。')
vel = np.gradient(np.radians(q), t, axis=0) if len(t) > 2 else np.zeros_like(q)
tail = t > t[-1] - .5
print('joint | max|err|° | max|τ| Nm | τ@stop Nm | err@stop ° | k_fw Nm/rad (pos mode) | max|t_ref| Nm')
for j in range(6):
    e, f = err[:, j], eff[:, j]
    ok = np.isfinite(f)
    sel = ok & ~mit & (np.abs(e) > 1) & (np.abs(vel[:, j]) < .3)
    k = float('nan')
    if sel.sum() > 30:
        A = np.c_[np.radians(e[sel]), np.ones(sel.sum())]
        k = np.linalg.lstsq(A, f[sel], rcond=None)[0][0]
    print('J%d    | %8.1f | %8.2f | %9.2f | %9.1f | %10.1f (%d pts)        | %6.2f' % (
        j+1, np.nanmax(np.abs(e)), np.nanmax(np.abs(f)) if ok.any() else np.nan,
        np.nanmean(f[tail]) if ok[tail].any() else np.nan, np.mean(e[tail]), k, sel.sum(),
        np.nanmax(np.abs(tau[:, j]))))
