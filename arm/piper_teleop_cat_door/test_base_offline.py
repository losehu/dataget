#!/usr/bin/env python3
"""底盘手柄指令采集的离线检查：不连机器人、不连工控机、不发任何运动指令。

ARM：  cd ~/piper_teleop_cat_door && /home/arm/piper_teleop_cat/.venv-py310/bin/python test_base_offline.py
Cat：  cd ~/piper_wired_node && python3 test_base_offline.py --only recorder
       （Cat 上没有 base_feed.py，--only recorder 只测写盘与质检这一半）

做的事：
  1. base_feed.py --selftest：seqlock、时钟映射、坏数据过滤
  2. 起一个**模拟工控机**的子进程，按 50 Hz 喂 CSV（时钟故意和本机差 12345 秒），
     让真的 base_feed.py 读它，再按 120 Hz 用真的 Reader 取样 —— 全链路，无网络
  3. 把这些样本喂给真的写盘代码（append_base_command / Episode.drain_raw / FrameBatch.flush），
     写出真的 HDF5，读回来核对数值、行数、时间戳、属性
  4. 链路中断 → NaN；质检报出缺失/超龄；没开启底盘时文件结构和原来一字不差
"""
import argparse
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import time

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

FAILED = []
SOURCE_SKEW = 12345.0          # 模拟工控机单调时钟和 ARM 的差值
HZ = 50.0


def check(name, condition, detail=''):
    print(('PASS ' if condition else 'FAIL ') + name + (('  ' + detail) if detail and not condition else ''))
    if not condition:
        FAILED.append(name)
    return bool(condition)


FAKE_IPC = '''
import math, sys, time
hz, skew = %f, %f
start = time.monotonic()
log = open(sys.argv[1], 'w')
n = 0
while True:
    now = time.monotonic()
    target = start + n / hz
    if now < target:
        time.sleep(target - now)
    t = time.monotonic() + skew
    phase = n / hz
    x = round(0.80 * math.sin(2 * math.pi * 0.5 * phase), 4)
    y = round(0.30 * math.sin(2 * math.pi * 0.25 * phase), 4)
    yaw = round(-0.60 * math.cos(2 * math.pi * 0.5 * phase), 4)
    line = '%%.6f,%%s,%%s,%%s' %% (t, x, y, yaw)
    sys.stdout.write(line + chr(10))
    sys.stdout.flush()
    log.write(line + chr(10))
    log.flush()
    n += 1
''' % (HZ, SOURCE_SKEW)


def feed_checks():
    import base_feed

    rc = subprocess.call([sys.executable, str(Path(__file__).resolve().parent / 'base_feed.py'), '--selftest'])
    check('base_feed.py --selftest 全部通过', rc == 0)

    folder = Path(tempfile.mkdtemp(prefix='base-feed-test-'))
    emitted, generator = folder / 'emitted.csv', folder / 'fake_ipc.py'
    generator.write_text(FAKE_IPC)
    settings = {'enabled': True, 'require_for_record': True, 'max_age_s': .3, 'stale_nan_s': 1.,
                'expected_hz': HZ, 'shm_path': str(folder / 'shm'),
                'status_path': str(folder / 'status.json'),
                'source_command': [sys.executable, '-u', str(generator), str(emitted)]}
    (folder / 'base_velocity.json').write_text(json.dumps(settings))

    feed = subprocess.Popen([sys.executable, str(Path(__file__).resolve().parent / 'base_feed.py'),
                             '--settings', str(folder / 'base_velocity.json'), '--duration', '8'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            universal_newlines=True)
    reader = base_feed.Reader(settings)
    # Match Controller.run's deadline pacing. A relative sleep per iteration
    # accumulates scheduler delay and can simulate only ~85 Hz on macOS.
    tick = time.monotonic()
    samples, deadline = [], tick + 4
    while time.monotonic() < deadline:            # 120 Hz 控制循环那一侧
        now = time.monotonic()
        u, stamp = reader.sample(now)
        samples.append((now, u, stamp))
        tick = max(tick + 1 / 120, time.monotonic())
        time.sleep(max(0., tick - time.monotonic()))
    fresh = [(now, u, stamp) for now, u, stamp in samples if not math.isnan(stamp)]
    check('120 Hz 取样期间拿到底盘指令', len(fresh) > 300, '%d/%d' % (len(fresh), len(samples)))
    # 起步的 1 秒是 SSH/子进程启动，本来就没有数据；之后不允许有空洞
    settled = [s for s in samples if s[0] > samples[0][0] + 1.5]
    settled_fresh = [s for s in settled if not math.isnan(s[2])]
    check('启动之后不再有空洞（≥99% 的控制周期都有底盘指令）',
          len(settled) > 100 and len(settled_fresh) >= .99 * len(settled),
          '%d/%d' % (len(settled_fresh), len(settled)))

    status = json.loads((folder / 'status.json').read_text())
    check('状态文件频率 ≈ 50 Hz', abs(status.get('hz', 0) - HZ) < 2, str(status.get('hz')))
    check('状态文件标出"是手柄指令、不是 m/s"', 'not m/s' in status.get('semantics', ''))
    check('状态为 live、无错误', status.get('state') == 'live' and not status.get('error'), str(status))
    check('时钟偏移 ≈ -12345 s（工控机时钟被映射回 ARM）',
          status.get('clock_offset_s') is not None and abs(status['clock_offset_s'] + SOURCE_SKEW) < .05,
          str(status.get('clock_offset_s')))

    rows = [line.split(',') for line in emitted.read_text().splitlines() if line.strip()]
    source = {round(float(r[0]) - SOURCE_SKEW, 6): (float(r[1]), float(r[2]), float(r[3])) for r in rows}
    matched = mismatched = 0
    for now, u, stamp in fresh:
        near = min(source, key=lambda k: abs(k - stamp))
        if abs(near - stamp) < .003:              # 映射后与源时刻一致（SSH 抖动已滤掉）
            want = source[near]
            if all(abs(a - b) < 2e-4 for a, b in zip(u, want)):
                matched += 1
                continue
        mismatched += 1
    check('每个取到的值都能对上模拟工控机发出的那一条（值与时刻）',
          mismatched == 0 and matched == len(fresh), '匹配 %d，不匹配 %d' % (matched, mismatched))
    ages = [now - stamp for now, u, stamp in fresh]
    check('样本年龄 < 100 ms', max(ages) < .1, '%.1f ms' % (1000 * max(ages)))
    check('u 始终在 [-1, 1] 内且确实在变化（不是常数）',
          max(abs(v) for _, u, _ in fresh for v in u) <= 1.0
          and len({round(u[0], 3) for _, u, _ in fresh}) > 20)

    feed.wait(timeout=15)
    reader.close()
    dead = base_feed.Reader(settings)
    u, stamp = dead.sample()
    check('feed 退出后（链路中断）退化成 NaN，不保留旧值',
          all(math.isnan(v) for v in u) and math.isnan(stamp))
    dead.close()
    return fresh


def recorder_checks(fresh):
    """用真的写盘代码写一个真的 HDF5，再读回来核对。"""
    import recorder as R

    def control_sample(index, stamp_now, u, stamp, with_base=True):
        sample = {'t': stamp_now, 't_send': stamp_now, 'state': np.full(7, .1 * index % 1),
                  'action': np.full(7, .2), 'leader': np.full(7, .3),
                  'state_times': np.full(4, stamp_now), 'leader_times': np.full(4, stamp_now),
                  'leader_hold': False, 'leader_link_response': stamp_now,
                  'leader_raw': np.full(7, .4), 'gripper_saturated': False}
        if with_base:
            sample['base_cmd'] = np.asarray(u, dtype=np.float32)
            sample['base_cmd_t'] = float(stamp)
        return sample

    if not fresh:                                  # --only recorder：没有 feed 时用合成值
        base = time.monotonic()
        fresh = [(base + n / 120, (math.sin(n / 30), math.cos(n / 40), .5), base + n / 120 - .01)
                 for n in range(360)]
    control = [control_sample(n, now, u, stamp) for n, (now, u, stamp) in enumerate(fresh)]
    # 模拟链路中途断 10 个样本：控制循环写 NaN，照样每条都带这两个键
    for sample in control[100:110]:
        sample['base_cmd'] = np.full(3, np.nan, dtype=np.float32)
        sample['base_cmd_t'] = float('nan')

    folder = Path(tempfile.mkdtemp(prefix='base-recorder-test-'))
    path = folder / 'episode_test.hdf5'
    episode = R.Episode.__new__(R.Episode)
    episode.raw = queue.Queue(maxsize=100000)
    episode.cfg = {'base_command_control_stream': True}   # 这一段专门验证 120 Hz 流本身
    frames = control[::4]                          # 30 Hz 配对帧，120 Hz 控制流
    with R.h5py.File(path, 'x') as f:
        batch = R.FrameBatch()
        for index, sample in enumerate(frames):
            batch.append('timestamp', index / 30, 'float64')
            batch.append('timing/anchor_monotonic', sample['t'] + .002, 'float64')
            batch.append('timing/control_monotonic', sample['t'], 'float64')
            batch.append('observations/qpos', sample['state'], 'float32')
            batch.append('action', sample['action'], 'float32')
            R.append_base_command(batch, sample, f, index == 0)
        batch.flush(f)
        for sample in control:
            episode.raw.put_nowait(sample)
        while R.Episode.drain_raw(episode, f):
            pass

    with R.h5py.File(path) as f:
        command = f['base/command'][:]
        stamps = f['timing/base_command_monotonic'][:]
        check('每帧都有 base/command，行数与 action 一致',
              len(command) == len(f['action']) == len(frames), '%d vs %d' % (len(command), len(frames)))
        check('base/command 是 float32[3]', command.shape == (len(frames), 3) and command.dtype == np.float32,
              str(command.shape) + ' ' + str(command.dtype))
        want = np.asarray([s['base_cmd'] for s in frames], dtype=np.float32)
        check('写进文件的数值和控制样本逐帧一致（没有做任何缩放）',
              np.array_equal(np.nan_to_num(command, nan=-9), np.nan_to_num(want, nan=-9)))
        check('时间戳列写的是指令时间，不是帧时间',
              np.allclose(stamps[np.isfinite(stamps)],
                          [s['base_cmd_t'] for s in frames if math.isfinite(s['base_cmd_t'])]))
        ages = f['timing/control_monotonic'][:] - stamps
        finite = np.isfinite(ages)
        check('年龄 = control_monotonic - base_command_monotonic 可算且为正',
              finite.any() and (ages[finite] >= 0).all() and ages[finite].max() < .2,
              '%.1f ms' % (1000 * ages[finite].max()) if finite.any() else 'none')
        check('断链的帧写成 NaN（不是旧值）', (~finite).sum() > 0 and
              np.isnan(command[~finite]).all())
        check('120 Hz 控制流也有 control/base_cmd 和 control/base_cmd_t',
              len(f['control/base_cmd']) == len(control) and len(f['control/base_cmd_t']) == len(control))
        check('控制流数值与样本一致',
              np.array_equal(np.nan_to_num(f['control/base_cmd'][:], nan=-9),
                             np.nan_to_num(np.asarray([s['base_cmd'] for s in control], dtype=np.float32), nan=-9)))
        semantics = f.attrs.get('base_command_semantics', '')
        check('文件属性写明是手柄指令 u∈[-1,1]、不是实测 m/s',
              'joystick command' in semantics and 'not m/s' in semantics and 'NOT a measured' in semantics)
        check('文件属性写明没有记录实测底盘速度',
              'not recorded' in f.attrs.get('base_measured_velocity', ''))
        check('文件属性写明三个轴的含义', 'x forward' in f.attrs.get('base_command_axes', ''))

    cfg = {'fps': 30, 'control_hz': 120, 'cameras': [{'name': 'cam1'}], 'base_command_max_age_s': .3}
    report = R.inspect_quality(str(path), cfg)
    check('质检报出底盘指令缺失帧数', report.get('base_command_frames_missing', 0) ==
          int(sum(1 for s in frames if not math.isfinite(s['base_cmd_t']))),
          str(report.get('base_command_frames_missing')))
    check('质检给出年龄统计且不含 NaN',
          all(math.isfinite(v) for v in (report.get('base_command_age_ms') or {'x': 1}).values()))
    check('缺失会进 issues（录完会弹复核对话框）',
          any('底盘手柄指令缺失' in issue for issue in report['issues']), str(report['issues']))
    json.dumps(report, allow_nan=False)            # local_recorder 写状态报告就是这么写的
    check('质检报告能按 allow_nan=False 写盘', True)

    # 老行为：没开启底盘时，文件里不该出现任何底盘列
    plain = folder / 'episode_plain.hdf5'
    episode2 = R.Episode.__new__(R.Episode)
    episode2.raw = queue.Queue(maxsize=100000)
    episode2.cfg = {}
    with R.h5py.File(plain, 'x') as f:
        batch = R.FrameBatch()
        for index, sample in enumerate(frames):
            bare = {k: v for k, v in sample.items() if not k.startswith('base_cmd')}
            batch.append('timestamp', index / 30, 'float64')
            batch.append('timing/anchor_monotonic', bare['t'] + .002, 'float64')
            batch.append('timing/control_monotonic', bare['t'], 'float64')
            batch.append('observations/qpos', bare['state'], 'float32')
            batch.append('action', bare['action'], 'float32')
            R.append_base_command(batch, bare, f, index == 0)
            episode2.raw.put_nowait(bare)
        batch.flush(f)
        while R.Episode.drain_raw(episode2, f):
            pass
    with R.h5py.File(plain) as f:
        # LubanCat 用 native_hdf5（没有 h5py），这里只能用两边都有的 in / attrs
        present = [key for key in ('base/command', 'timing/base_command_monotonic',
                                   'control/base_cmd', 'control/base_cmd_t') if key in f]
        present += [key for key in R.BASE_COMMAND_ATTRS if f.attrs.get(key) is not None]
        check('未开启底盘采集时，HDF5 结构与原来一致（无 base 列、无 base 属性）',
              not present, str(present))

    # 默认（control_stream=false）：保留每帧那列，不写 120 Hz 全速流。
    # 全速流会把 LubanCat 的 RPC 应答尾部推到 ~25 ms，顶过控制指令的 25 ms 时效门限。
    lean = folder / 'episode_lean.hdf5'
    episode3 = R.Episode.__new__(R.Episode)
    episode3.raw = queue.Queue(maxsize=100000)
    episode3.cfg = {}                              # 没有 base_command_control_stream = 默认关
    with R.h5py.File(lean, 'x') as f:
        batch = R.FrameBatch()
        for index, sample in enumerate(frames):
            batch.append('timestamp', index / 30, 'float64')
            batch.append('timing/anchor_monotonic', sample['t'] + .002, 'float64')
            batch.append('timing/control_monotonic', sample['t'], 'float64')
            batch.append('observations/qpos', sample['state'], 'float32')
            batch.append('action', sample['action'], 'float32')
            R.append_base_command(batch, sample, f, index == 0)
        batch.flush(f)
        for sample in control:
            episode3.raw.put_nowait(sample)
        while R.Episode.drain_raw(episode3, f):
            pass
    with R.h5py.File(lean) as f:
        check('默认不写 120 Hz 的 control/base_cmd',
              'control/base_cmd' not in f and 'control/base_cmd_t' not in f)
        check('但每帧那列照常写（训练用的就是它）',
              'base/command' in f and 'timing/base_command_monotonic' in f
              and len(f['base/command']) == len(f['action']) == len(frames))
        check('语义属性照常写，说明记的是手柄指令不是实测速度',
              f.attrs.get('base_measured_velocity') is not None
              and f.attrs.get('base_command_semantics') is not None)
        check('其它 120 Hz 控制列不受影响',
              'control/t' in f and 'control/action' in f and len(f['control/t']) == len(control))
    return path


def mapping_checks():
    """远端录制：base_cmd_t 必须和其它时间戳一起换到 LubanCat 时钟，否则一个文件两种时钟。"""
    try:
        import remote_recorder as RR
    except ImportError:
        return                                     # Cat 上没有这个模块（它只在 ARM 侧）

    episode = RR.RemoteEpisode.__new__(RR.RemoteEpisode)
    offset = 7.25
    sample = {'t': 100., 't_send': 100.001, 'state': np.zeros(7), 'action': np.zeros(7),
              'leader': np.zeros(7), 'state_times': np.full(4, 99.9), 'leader_times': np.full(4, 99.9),
              'leader_link_response': 99.8, 'base_cmd': np.asarray([.1, -.2, .3], dtype=np.float32),
              'base_cmd_t': 99.95}
    out = RR.RemoteEpisode.mapped(episode, sample, offset)
    check('base_cmd_t 和 t 一起加了同一个时钟偏移',
          abs(out['base_cmd_t'] - (99.95 + offset)) < 1e-9 and abs(out['t'] - 100. - offset) < 1e-9)
    check('手柄数值本身不被时钟偏移污染',
          [round(v, 6) for v in out['base_cmd']] == [round(v, 6) for v in (.1, -.2, .3)])
    nan_sample = dict(sample, base_cmd=np.full(3, np.nan, dtype=np.float32), base_cmd_t=float('nan'))
    out = RR.RemoteEpisode.mapped(episode, nan_sample, offset)
    check('缺数据时映射后仍是 NaN（能被 json allow_nan=True 送到 LubanCat）',
          math.isnan(out['base_cmd_t']) and all(math.isnan(v) for v in out['base_cmd']))
    body = json.dumps({'samples': [out]}, allow_nan=True)
    check('NaN 能原样过 JSON（wired_cameras.send_record 用的就是 allow_nan=True）',
          math.isnan(json.loads(body)['samples'][0]['base_cmd_t']))


def local_recorder_checks():
    """LubanCat 这一侧：Samples.add 必须接受带 NaN 的底盘列，并保持为浮点数组。"""
    try:
        import local_recorder as LR
    except ImportError:
        return
    samples = LR.Samples()
    base = time.monotonic()
    for n in range(5):
        samples.add({'t': base + n * .008, 't_send': base + n * .008, 'state': [0.] * 7,
                     'action': [0.] * 7, 'leader': [0.] * 7, 'state_times': [base] * 4,
                     'leader_times': [base] * 4,
                     'base_cmd': [.5, -.5, float('nan')] if n == 3 else [.5, -.5, .25],
                     'base_cmd_t': base + n * .008 - .01})
    last = samples.history[-1]
    check('Samples.add 接受底盘列并转成浮点数组',
          isinstance(last['base_cmd'], np.ndarray) and last['base_cmd'].shape == (3,))
    check('底盘列里的 NaN 不会让控制样本被拒', math.isnan(samples.history[3]['base_cmd'][2]))


def ui_checks():
    """状态条与"回车开始录制"的门槛：不开 Tk 窗口、不起 feed 进程、不碰机械臂。"""
    import types
    import base_feed

    class Bar:
        def __init__(self):
            self.text = self.fg = None

        def pack(self, **kw):
            pass

        def configure(self, text=None, fg=None):
            self.text, self.fg = text, fg

    sys.modules.setdefault('tkinter', types.SimpleNamespace(Label=lambda *a, **k: Bar()))
    import base_feed_ui as ui
    ui._spawn = lambda app: None                   # 测试里绝不真的起 feed 进程

    folder = Path(tempfile.mkdtemp(prefix='base-ui-test-'))
    shm_path = folder / 'shm'

    def app_with(**extra):
        app = types.SimpleNamespace(window=object(), config_path=folder / 'config.json')
        app.config_path.write_text('{}')
        (folder / 'base_velocity.json').write_text(json.dumps(dict(
            {'enabled': True, 'require_for_record': True, 'max_age_s': .3, 'stale_nan_s': 1.,
             'expected_hz': HZ, 'shm_path': str(shm_path), 'status_path': str(folder / 'status.json')},
            **extra)))
        ui.start(app)
        if shm_path.exists():
            end = time.monotonic() + 1
            while not ui.status(app) and time.monotonic() < end:
                time.sleep(.002)
        return app

    off = types.SimpleNamespace(window=object(), config_path=folder / 'config.json')
    (folder / 'base_velocity.json').write_text(json.dumps({'enabled': False}))
    ui.start(off)
    ui.tick(off)
    check('未开启时：没有状态条、不拦录制',
          off.base_feed is None and ui.record_block_reason(off) is None)

    if shm_path.exists():
        shm_path.unlink()
    app = app_with()
    reason = ui.record_block_reason(app)
    check('链路没数据时拒绝开始录制', bool(reason) and '未开始录制' in reason, str(reason))
    ui.tick(app)
    check('状态条提示等待/中断', bool(app.base_feed['bar'].text), str(app.base_feed['bar'].text))

    writer = base_feed.Shm(str(shm_path), write=True)
    writer.publish(1000., time.monotonic(), .25, -.1, .75)
    (folder / 'status.json').write_text(json.dumps(
        {'updated': time.time(), 'state': 'live', 'hz': 50.0, 'expected_hz': 50,
         'latency_ms': 8.0, 'error': None}))
    fresh = app_with()
    check('有新鲜数据时不拦录制', ui.record_block_reason(fresh) is None)
    ui.tick(fresh)
    text = fresh.base_feed['bar'].text
    check('状态条显示频率、延迟和当前 u', '50.0 Hz' in text and '8 ms' in text and '+0.25' in text, str(text))
    check('质检阈值随 cfg 带给 recorder',
          ui.quality_settings(fresh) == {'base_command_max_age_s': .3,
                                         'base_command_control_stream': False})

    writer.publish(1000., time.monotonic() - .9, .25, -.1, .75)     # 0.9 s 前的指令
    stale = app_with()
    reason = ui.record_block_reason(stale)
    check('数据超龄时拒绝开始录制，并且提示里有"超时"（状态行会变红）',
          bool(reason) and '超时' in reason, str(reason))
    ui.tick(stale)
    check('状态条变红并说明链路中断', stale.base_feed['bar'].fg == '#ff7777', str(stale.base_feed['bar'].text))

    # 负年龄：时间戳来自未来。只判 age > max_age 会放过它，而控制循环那边照样写 NaN，
    # 结果就是"门槛放行、整条 episode 底盘全是 NaN"。必须拦。
    writer.publish(1000., time.monotonic() + 30., .25, -.1, .75)
    future = app_with()
    reason = ui.record_block_reason(future)
    check('时间戳在未来（负年龄）时拒绝开始录制，提示里有"异常"',
          bool(reason) and '异常' in reason, str(reason))
    check('负年龄时控制循环写的是 NaN（和门槛判断一致）',
          all(math.isnan(v) for v in future.base_feed['reader'].sample()[0]))
    ui.tick(future)
    check('负年龄时状态条也变红', future.base_feed['bar'].fg == '#ff7777', str(future.base_feed['bar'].text))

    # 非有限值：feed 断链时写的哨兵记录（时间戳 NaN）
    writer.publish(float('nan'), float('nan'), float('nan'), float('nan'), float('nan'), 0)
    broken = app_with()
    reason = ui.record_block_reason(broken)
    check('断链哨兵（NaN 时间戳）拒绝开始录制，不会被当成年龄 0',
          bool(reason) and ('异常' in reason or '超时' in reason), str(reason))
    check('断链哨兵时 fresh() 返回 (False, None)',
          broken.base_feed['reader'].fresh(max_age=.3) == (False, None))

    relaxed = app_with(require_for_record=False)
    check('require_for_record=false 时不拦录制（数据仍然照录）',
          ui.record_block_reason(relaxed) is None)
    for closing in (off, app, fresh, stale, future, broken, relaxed):
        ui.close(closing)
    writer.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--only', choices=['feed', 'recorder', 'all'], default='all')
    args = parser.parse_args()
    fresh = []
    if args.only in ('feed', 'all'):
        fresh = feed_checks()
        ui_checks()
    if args.only in ('recorder', 'all'):
        path = recorder_checks(fresh)
        print('wrote', path)
        mapping_checks()
        local_recorder_checks()
    print('\n%d failed' % len(FAILED))
    for name in FAILED:
        print('  FAILED:', name)
    return 1 if FAILED else 0


if __name__ == '__main__':
    sys.exit(main())
