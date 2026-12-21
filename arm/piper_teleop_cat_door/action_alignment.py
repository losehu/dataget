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
    feedback = f.attrs.get('action_source') == FEEDBACK_LABEL
    if feedback:
        try:
            inspect_feedback(f, cfg, report, n, limit)
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            issues.append('从臂反馈轨迹校验失败，禁止训练导出：' + str(exc))
            return
    elif 'original_command' in f or 'timing/action_feedback_monotonic' in f:
        issues.append('缺少有效的实测动作版本')
        return
    views = report['view_command_skew_ms' if feedback else 'view_action_skew_ms'] = {}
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
        if len(bad) and (not feedback or np.any(delta < 0)):
            issues.append('%s 有 %d 帧与动作相差超出 0–%g ms，首个异常在下标 %d（%.3f ms），禁止训练导出'
                          % (name, len(bad), limit, bad[0], delta[bad[0]]))
    if not views:
        issues.append('无可核验的相机拍摄时间')
    if f.attrs.get('recording_mode') == 'cat_independent_v1':
        try:
            if not feedback:
                raise ValueError('缺失实测标签')
            inspect_local_commands(f, cfg, n, sent)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            issues.append('板端原始 CAN 指令校验失败：' + str(exc))
        return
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
    if feedback:
        if ('original_command' not in f or 'control/action' not in f
                or f['original_command'].shape != (n,7) or f['control/action'].shape != (len(keys),7)
                or not np.allclose(f['original_command'][:],f['control/action'][:][which],atol=1e-6,rtol=0)):
            issues.append('原始指令与控制记录不符')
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

FEEDBACK_LABEL = 'follower_next_qpos_v1'


def finalize_feedback(f, append):
    """Run once after late feedback alignment and exact command metadata joins."""
    if not f.attrs.get('local_can_version') or 'original_command' in f:
        raise ValueError('需要未转换的板端 CAN 记录')
    state = f['observations/qpos'][:]
    times = f['timing/state_source_monotonic'][:]
    n = len(state)
    if n < 2 or state.shape != (n, 7) or times.shape != (n, 4):
        raise ValueError('实测轨迹不完整')
    nxt = np.minimum(np.arange(n)+1, n-1)
    append(f, 'original_command', f['action'][:], 'float32')
    append(f, 'timing/action_feedback_monotonic', times[nxt], 'float64')
    f['action'][:] = state[nxt]
    f.attrs.update(action_source=FEEDBACK_LABEL,
                   action_semantics='Measured follower qpos at next frame, terminal hold',
                   action_alignment='One shared next-state target per camera group. Sync checked against current measured state.',
                   command_semantics='original_command and timing/action_sent_monotonic refer to the last CAN target before the earliest view. Full stream in local_can/commands.',
                   control_semantics=('Local CAN only. No host sample stream.' if f.attrs.get('recording_mode') == 'cat_independent_v1'
                                      else 'Host intent and diagnostics only. Backfilled rows are not CAN submissions.'))


def inspect_feedback(f, cfg, report, n, limit):
    """Check every view against all four local feedback groups, independently of command latency."""
    def read(key, shape):
        data = f[key][:]
        if data.shape != shape or not np.isfinite(data).all():
            raise ValueError(key)
        return data

    if not f.attrs.get('local_can_version') or n < 2 or len(cfg['cameras']) != 3:
        raise ValueError('需要三路图像及完整本地 CAN 轨迹')
    anchor = read('timing/anchor_monotonic', (n,))
    source = read('timing/state_source_monotonic', (n,4))
    state = read('observations/qpos', (n,7))
    nxt = np.minimum(np.arange(n)+1, n-1)
    if (np.any(np.diff(anchor) <= 0) or np.any(source > anchor[:,None])
            or not np.array_equal(read('action',(n,7)), state[nxt])
            or not np.array_equal(read('timing/action_feedback_monotonic',(n,4)), source[nxt])):
        raise ValueError('反馈时间或下一帧动作与实测轨迹不一致')
    # Verify provenance against the saved CAN packets, including gripper travel mode.
    prefix = 'local_can/feedback/'
    m = len(f[prefix+'monotonic'])
    stamps = read(prefix+'monotonic',(m,))
    ids = read(prefix+'first_id',(m,))
    raw = read(prefix+'payload',(m,8))
    for i in range(4):
        rows = np.flatnonzero(ids == 0x2A5+i)
        ts = stamps[rows]
        index = np.searchsorted(ts,anchor,side='right')-1
        if np.any(np.diff(ts)<0) or np.any(index<0) or not np.array_equal(ts[index],source[:,i]):
            raise ValueError('实测时间与 CAN 反馈不匹配')
        packet = raw[rows[index]]
        values = packet.view('>i4').astype(float)
        if i == 3:
            if np.any(packet[:,7]):
                raise ValueError('夹爪非行程模式')
            values = values[:,:1]/1e6
        else:
            values *= np.pi/180000
        if not np.allclose(values,state[:,2*i:2*i+2],atol=1e-6,rtol=0):
            raise ValueError('实测位置与 CAN 反馈不匹配')
    report['action_source'] = FEEDBACK_LABEL
    views = report['view_feedback_skew_ms'] = {}
    worst = np.zeros(n)
    for cam in cfg['cameras']:
        name = cam['name']
        capture = read('timing/'+name+'/capture_monotonic',(n,))
        if name in views or np.any(np.diff(capture)<=0):
            raise ValueError('相机重复或时间倒退')
        delta = np.abs(capture[:,None]-source).max(axis=1)*1000
        worst = np.maximum(worst,delta)
        bad = np.flatnonzero(delta>limit)
        views[name] = dict(max=float(delta.max()),p95=float(np.percentile(delta,95)),invalid=int(len(bad)))
        if len(bad):
            report['issues'].append('%s 图像与从臂反馈偏差超过 %g ms，共 %d 帧，首个下标 %d' %
                                    (name,limit,len(bad),bad[0]))
    report['image_feedback_skew_ms'] = dict(max=float(worst.max()),p95=float(np.percentile(worst,95)),
                                            p50=float(np.median(worst)),invalid=int((worst>limit).sum()))


def inspect_local_commands(f, cfg, n, sent):
    """Prove frame commands directly from the raw SocketCAN submission log."""
    prefix = 'local_can/commands/'
    stamps = f[prefix+'monotonic'][:]
    ids = f[prefix+'first_id'][:]
    data = f[prefix+'payload'][:]
    cutoff = f['timing/action_cutoff_monotonic'][:]
    earliest = np.min([f['timing/'+cam['name']+'/capture_monotonic'][:] for cam in cfg['cameras']],axis=0)
    if (not len(stamps) or stamps.ndim!=1 or not np.isfinite(stamps).all() or np.any(np.diff(stamps)<=0)
            or ids.shape!=stamps.shape or not np.isin(ids,[0x155,0x15a]).all()
            or data.shape!=(len(stamps),56) or data.dtype!=np.uint8
            or not np.array_equal(earliest,cutoff)):
        raise ValueError('原始时间线或指令格式异常')
    which = np.searchsorted(stamps,cutoff,side='right')-1
    if np.any(which<0) or not np.array_equal(stamps[which],sent):
        raise ValueError('未选择最早拍摄前最近一次真实下发')
    decoded = np.empty((n,7))
    for kind,width in [(0x155,32),(0x15a,56)]:
        mask = ids[which]==kind
        raw = data[which[mask]]
        if not len(raw):
            continue
        if kind==0x155:
            decoded[mask,:6] = np.ascontiguousarray(raw[:,:24]).view('>i4')*(np.pi/180000)
        else:
            decoded[mask,:6] = np.ascontiguousarray(raw[:,:48]).view('>u2')[:,::4]*25./65535-12.5
        decoded[mask,6] = np.ascontiguousarray(raw[:,width-8:width-4]).view('>i4')[:,0]/1e6
    commands = f['original_command'][:]
    if commands.shape!=(n,7) or not np.allclose(decoded,commands,atol=1e-6,rtol=0):
        raise ValueError('原始指令与 CAN 数据不符')
