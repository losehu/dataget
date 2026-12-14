"""Offline checks for the WiFi recording changes (no CAN, no cameras, no motion).

Run from ~/piper_teleop_cat_door with the app's venv:
    /home/<user>/piper_teleop_cat/.venv-py310/bin/python test_recorder_offline.py

Covers:
  * transport_profiles 的新开关（有线必须保持老值）
  * 图像-样本间隔的判定矩阵：WiFi 下 60/200 ms 照常写并标记，400 ms 中止；有线 60 ms 仍中止
  * 质检报告里「样本偏旧」是 warning 还是 issue
  * 录制质量问题不再调 request_stop（remote_recorder 的致命/质量分流）
"""
import json
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time

import numpy as np

sys.path.insert(0, '.')
import transport_profiles as TP
import recorder as R

ok = lambda name: print('PASS', name)

# ---------------------------------------------------------------- 1. profiles
wired, wifi = TP.timing('ethernet'), TP.timing('wifi')
assert wired['control_sample_hard_age'] == 0.0, wired['control_sample_hard_age']
assert wired['record_channel_priority'] is False
assert wifi['control_sample_hard_age'] == .3, wifi['control_sample_hard_age']
# 2026-12-11 关掉了：标 DSCP EF 会让样本流和跟随指令抢同一个 WMM 语音队列，
# 录制一开就把跟随指令挤晚（ack_timeout 78/155/235 ms）。要再打开，先换 AF41 并实测。
assert wifi['record_channel_priority'] is False
# 硬上限 = 50 ms 图像-样本要求 + miss_budget，别让两者各改各的。
assert abs(wifi['control_sample_hard_age'] - (R.CONTROL_SAMPLE_MAX_AGE + wifi['miss_budget'])) < 1e-9
# USB RNDIS 也是有线，不该被 WiFi 的放宽带上。
assert TP.timing('usb_rndis')['control_sample_hard_age'] == 0.0
assert TP.timing('usb_rndis')['record_channel_priority'] is False
ok('transport_profiles: 有线/USB 保持老行为；EF 优先级开关处于关闭态')

# ------------------------------------------------- 2. 图像-控制样本间隔判定矩阵
assert issubclass(R.QualityAbort, RuntimeError)  # 老的 except RuntimeError 仍然兜得住

hard = wifi['control_sample_hard_age']
assert R.classify_control_sample_age(.040, hard) == 'ok'
assert R.classify_control_sample_age(.050, hard) == 'ok'        # 边界：等于 50 ms 不算超
assert R.classify_control_sample_age(.060, hard) == 'stale'     # 照常写 + 标记
assert R.classify_control_sample_age(.200, hard) == 'stale'     # 照常写 + 标记
assert R.classify_control_sample_age(.300, hard) == 'stale'     # 边界：等于硬上限仍然写
try:
    R.classify_control_sample_age(.400, hard)
    raise AssertionError('400 ms 应当中止')
except R.QualityAbort as error:
    # 样本通道卡住 != 跟随链路死了。判成致命会 request_stop 停跟随，
    # 2026-12-11 实测就是这么把「录制一开始就停跟随」制造出来的。
    assert '样本通道中断' in str(error), error
ok('WiFi: 60/200 ms 照常写并标记，400 ms 作废这条但不停机械臂')

for age in (.060, .200, .400):
    try:
        R.classify_control_sample_age(age, 0.0)
        raise AssertionError('有线下 %.0f ms 应当中止' % (age * 1000))
    except R.QualityAbort as error:
        assert str(error) == '图像与控制样本间隔超过 50 ms', error
assert R.classify_control_sample_age(.040, 0.0) == 'ok'
ok('有线: 60 ms 仍然中止，报错文字不变；但归为质量问题，不停机械臂')

# -------------------------------------------------------- 3. 质检报告的阈值
try:
    import h5py
except ImportError:                                            # pragma: no cover
    import native_hdf5 as h5py


def quality_for(ages_s):
    cfg = {'fps': 30, 'control_hz': 120, 'connection_profile': 'wifi',
           'cameras': [{'name': 'cam1', 'serial': 'TEST'}]}
    with tempfile.TemporaryDirectory() as folder:
        path = str(Path(folder) / 'episode.hdf5')
        n = len(ages_s)
        with h5py.File(path, 'w') as f:
            f.attrs['control_sample_age_limit_s'] = R.CONTROL_SAMPLE_MAX_AGE
            f.create_dataset('action', data=np.zeros((n, 7), dtype='float32'))
            f.create_dataset('observations/qpos', data=np.zeros((n, 7), dtype='float32'))
            f.create_dataset('timing/control_sample_age', data=np.asarray(ages_s, dtype='float64'))
        return R.inspect_quality(path, cfg)


clean = quality_for([.004] * 100)
assert clean['control_sample_stale_frames'] == 0, clean
assert 'control_sample_stale_ratio' not in clean
assert not [t for t in clean['issues'] + clean['warnings'] if '偏旧' in t], clean
assert clean['control_sample_age_ms']['max'] == 4.0, clean['control_sample_age_ms']

few = quality_for([.004] * 99 + [.060])                        # 1% 超标
assert few['control_sample_stale_frames'] == 1, few
assert abs(few['control_sample_stale_ratio'] - .01) < 1e-9
assert [t for t in few['warnings'] if '偏旧' in t], few['warnings']
assert not [t for t in few['issues'] if '偏旧' in t], few['issues']

many = quality_for([.004] * 95 + [.060] * 5)                   # 5% 超标 > 2%
assert many['control_sample_stale_frames'] == 5, many
assert [t for t in many['issues'] if '偏旧' in t], many['issues']
assert not [t for t in many['warnings'] if '偏旧' in t], many['warnings']
assert '最大 60.0 ms' in [t for t in many['issues'] if '偏旧' in t][0]
ok('质检报告: 超标 >0 记 warning，占比 >2% 升级为 issue，带帧数/占比/最大间隔')

# 有线那条路不写这个数据集，报告里也就没有这几项（老文件照样能读）。
legacy = quality_for([])
assert 'control_sample_stale_frames' not in legacy or legacy['control_sample_stale_frames'] == 0
ok('没有 control_sample_age 的老文件不受影响')

# ------------------------------------------ 4. 质量问题不停机械臂（remote_recorder）
import remote_recorder as RR


class FakeClock:
    offset = 0.0
    uncertainty = 0.0
    def local(self, stamp):
        return stamp


class FakeLink:
    def __init__(self):
        self.clock = FakeClock()
        self.last_status = {}
        self.cfg = {'connection_profile': 'wifi'}
        self.alive = True
    def healthy(self):
        return self.alive


class FakeCameras:
    def __init__(self):
        self.errors = {}
        self.sent = []
    def capture_snapshot(self):
        return {}
    def send_record(self, message):
        self.sent.append(message)


class FakeController:
    def __init__(self):
        self.lock = threading.Lock()
        self.history = []
        self.stops = []
    def request_stop(self, reason):
        self.stops.append(reason)


def run_episode(report=None, break_link=False, record_channel_error=False, timeout=4.0):
    """跑一遍 RemoteEpisode 的状态线程，返回 (controller, episode)。"""
    link, cameras, controller = FakeLink(), FakeCameras(), FakeController()
    RR.require_storage = lambda cfg: None
    RR.require_usb3 = lambda *args: None
    RR.get_link = lambda: link
    with tempfile.TemporaryDirectory() as folder:
        data, mount = Path(folder) / 'data', Path(folder) / 'mount'
        (data / 'raw').mkdir(parents=True)
        (mount / 'raw').mkdir(parents=True)
        RR.DATA, RR.MOUNT = data, mount
        episode = RR.RemoteEpisode({'data_root': str(mount)}, 'task', cameras,
                                   controller=controller, episode_id=1)
        if break_link:
            link.alive = False
        elif record_channel_error:
            cameras.errors['recording_connection'] = '记录控制连接断开'
        else:
            name = 'episode_000001'
            (mount / 'raw' / (name + '.status.json')).write_text(
                json.dumps(dict(report, path=str(data / 'raw' / (name + '.pending.hdf5'))),
                           ensure_ascii=False))
            link.last_status = {'acquisition': {'record': {
                'request': episode.request, 'started': 1.0, 'frames': report['frames'],
                'path': str(data / 'raw' / (name + '.pending.hdf5')), 'done': True,
                'report': str(data / 'raw' / (name + '.status.json'))}}}
        assert episode.done.wait(timeout), '状态线程没有在 %.1f s 内结束' % timeout
        return controller, episode


base_report = {'frames': 120, 'quality': {'issues': ['图像配到的控制样本偏旧 7 帧']},
               'started': 1.0, 'recording_host': 'cat'}

controller, episode = run_episode(dict(base_report, error='图像与控制样本间隔超过 50 ms',
                                       quality_only=True))
assert controller.stops == [], controller.stops
assert episode.quality_only is True
assert episode.error == '图像与控制样本间隔超过 50 ms'
ok('LubanCat 报质量问题: 作废这条 episode，不调 request_stop')

controller, episode = run_episode(dict(base_report, error='LubanCat 磁盘剩余不足 128 MiB',
                                       quality_only=False))
assert controller.stops == ['LubanCat 保存失败：LubanCat 磁盘剩余不足 128 MiB'], controller.stops
ok('LubanCat 报致命故障（存储）: 照旧 request_stop')

controller, episode = run_episode(dict(base_report, error=None, quality_only=False))
assert controller.stops == [], controller.stops
ok('正常结束: 不停')

controller, episode = run_episode(record_channel_error=True)
assert controller.stops == [], controller.stops
assert episode.quality_only is True and '记录控制连接异常' in episode.error
ok('录制通道坏了: 只停录制，跟随链路的健康另判')

controller, episode = run_episode(break_link=True)
assert controller.stops and '控制连接中断' in controller.stops[0], controller.stops
assert episode.quality_only is False
ok('控制链路真断了: 照旧 request_stop')

# ------------------------- 5. 样本队列满了绝不能把异常抛进控制循环
# append_raw 是在控制循环里调用的。原来它裸用 put_nowait，队列一满就抛 queue.Full，
# 掀掉 Controller.run 的 except Exception，finally 里 request_stop() 直接停跟随；
# 而 str(queue.Full()) 是空字符串，于是日志里连停的原因都没有。
episode = object.__new__(RR.RemoteEpisode)
episode.stop = threading.Event()
episode.raw = queue.Queue(maxsize=2)
episode.dropped_samples = 0
episode.link = FakeLink()
for _ in range(5):
    episode.append_raw({'t': 1.0})                 # 塞爆它，一次都不许抛
assert episode.raw.qsize() == 2, episode.raw.qsize()
assert episode.dropped_samples == 3, episode.dropped_samples
episode.stop.set()
episode.append_raw({'t': 2.0})                     # 已停止：静默丢弃，也不抛
assert episode.dropped_samples == 3
ok('样本队列满: 丢样本并计数，绝不抛异常（抛出去就是无声停跟随）')

# ------------------- 6. 停跟随必须留下原因（2026-12-11 的「无声停跟随」）
# 链路后台线程原来直接置 Controller.stop、不写 error：循环「正常退出」，界面显示
# 「已停止：操作员停止」（假话），operations.jsonl 不记 follow_stopped，ui.log 空白。
# 手臂停了却查不出是谁停的，排查卡了一整天，根因全程藏在下游症状后面。
import wired_client as WC

link = object.__new__(WC.Link)
stop, seen = threading.Event(), []
link.actor = (None, None, None, stop, seen.append)
link.stop_actor('测试原因')
assert seen == ['测试原因'], seen

stop_old = threading.Event()                     # 没挂回调：必须退回老行为照停
link.actor = (None, None, None, stop_old)
link.stop_actor('旧式 actor')
assert stop_old.is_set(), '没有回调时漏停 = 机械臂该停没停，这是安全问题'

link.actor = None                                # 还没开始跟随：不许抛
link.stop_actor('无 actor')
ok('停跟随一定带原因；没挂回调时退回老行为照停；actor 为空不抛异常')

# 同一个原因不许刷屏：Cat 一 latched，每条 STATUS 都会走到 stop_actor，
# 2026-12-11 实测一次刷了 1972 行，真正有用的那两行被埋了。
# 去重的只是日志；回调每次都照调（stop_async 幂等），漏调才是真危险。
import contextlib
import io

link.actor = (None, None, None, threading.Event(), seen.append)
link._last_stop_reason = None
seen.clear()
captured = io.StringIO()
with contextlib.redirect_stdout(captured):
    for _ in range(50):
        link.stop_actor('同一个原因')
    link.stop_actor('换了个原因')
printed = [l for l in captured.getvalue().splitlines() if l.strip()]
assert len(printed) == 2, '刷屏了 %d 行：%s' % (len(printed), printed[:3])
assert '同一个原因' in printed[0] and '换了个原因' in printed[1], printed
assert len(seen) == 51, '回调被去重了，停机动作可能漏掉：%d 次' % len(seen)
ok('停跟随原因去重：日志同一条只打一次，换了原因照打；停机回调一次不少')

import control as C
controller = object.__new__(C.Controller)
controller.error, controller.stop = None, threading.Event()
controller.stop_async('校时误差超限')
assert controller.error == '校时误差超限' and controller.stop.is_set()
controller.stop_async('后面又来一个原因')
assert controller.error == '校时误差超限', '第一个原因才是真因，不能被后来的覆盖'
ok('Controller.stop_async: 先写 error 再置 stop，只认第一个原因')

print('ALL RECORDER OFFLINE CHECKS PASSED')
