"""Audit shared training actions against every exposure and real CAN submissions."""
import numpy as np


def inspect_actions(f, cfg, report, n):
    if not n or f.attrs.get('diagnostic', False):
        return
    issues = report['issues']
    def column(key, size):
        if key not in f or f[key].shape != (size,):
            return None
        values = f[key][:]
        return values if values.dtype.kind in 'biuf' and np.isfinite(values).all() else None

    def stream(key):
        if key not in f or len(f[key].shape) != 1:
            return None
        return column(key, f[key].shape[0])

    sent = column('timing/action_sent_monotonic', n)
    if sent is None:
        issues.append('缺少完整的动作下发时间，禁止训练导出')
        return
    limit = float(cfg.get('max_image_action_skew_ms', 20))
    if not np.isfinite(limit) or limit <= 0:
        issues.append('图像动作时间阈值无效')
        return
    limit = min(20., limit)
    views = report['view_action_skew_ms'] = {}
    for cam in cfg['cameras']:
        name = cam['name']
        capture = column('timing/' + name + '/capture_monotonic', n)
        if capture is None:
            issues.append(name + ' 缺少完整的拍摄时间，禁止训练导出')
            continue
        delta = (capture - sent) * 1000
        bad = np.flatnonzero((delta < 0) | (delta > limit))
        views[name] = dict(min=float(delta.min()), max=float(delta.max()),
                           p95=float(np.percentile(delta, 95)),
                           future_action=int((delta < 0).sum()), stale_action=int((delta > limit).sum()),
                           first_invalid=int(bad[0]) if len(bad) else None)
        if len(bad):
            issues.append('%s 有 %d 帧与动作相差超出 0–%g ms，首个异常在下标 %d（%.3f ms），禁止训练导出'
                          % (name, len(bad), limit, bad[0], delta[bad[0]]))
    if not views:
        issues.append('无可核验的相机拍摄时间')
    flags = 'control/target_backfilled'
    local = f.attrs.get('local_can_version')
    if flags not in f and not local and 'control/cat_sent' not in f and cfg.get('connection_profile') != 'wifi':
        return
    keys = stream('control/cat_sent')
    if keys is None or not len(keys) or np.any(np.diff(keys) <= 0):
        issues.append('缺失或无效的板端动作标识，禁止训练导出')
        return
    which = np.searchsorted(keys, sent)
    if np.any(which >= len(keys)) or not np.array_equal(keys[which], sent):
        issues.append('动作时间与控制流不匹配，禁止训练导出')
        return
    if flags in f:
        marked = column(flags, len(keys))
        if marked is None or not np.isin(marked, (0, 1)).all():
            issues.append('控制回填标记不完整，禁止训练导出')
            return
        used = int(marked[which].sum())
        report['target_backfilled_frames'] = used
        if used:
            issues.append('有 %d 帧选中了未实际下发的历史目标，禁止训练导出' % used)
    elif cfg.get('connection_profile') == 'wifi':
        issues.append('旧版 WiFi 录像缺少回填标记，无法确认真实下发，禁止训练导出')
    if local:
        cmds = stream('local_can/commands/monotonic')
        if cmds is None or np.any(np.diff(cmds) <= 0) or not np.isin(sent, cmds).all():
            issues.append('动作不在板端 CAN 下发记录内，禁止训练导出')
