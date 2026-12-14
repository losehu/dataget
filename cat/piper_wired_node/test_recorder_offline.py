"""Offline checks for the LubanCat recording changes (no CAN, no cameras, no disk writes).

Run on the LubanCat, from /home/cat/piper_wired_node:
    /usr/bin/python3 test_recorder_offline.py

Covers:
  * Samples.add 对重复样本幂等，真正的乱序仍然报错
  * 图像-样本间隔判定矩阵（Cat 自己这份 recorder.py）
  * 质检报告里「样本偏旧」是 warning 还是 issue
  * 录制质量问题不再触发 RECORDER_STOP（那会让 wired_node 锁停从臂）
"""
from pathlib import Path
import sys
import tempfile
import threading

import numpy as np

sys.path.insert(0, '.')
import transport_profiles as TP
import recorder as R
import local_recorder as LR

ok = lambda name: print('PASS', name)
sample = lambda t: dict(t=t, t_send=t, state=np.zeros(7), action=np.zeros(7),
                        leader=np.zeros(7), state_times=np.full(4, t), leader_times=np.full(4, t))

# ---------------------------------------------------------------- 1. profiles
assert TP.timing('ethernet')['control_sample_hard_age'] == 0.0
assert TP.timing('wifi')['control_sample_hard_age'] == .3
ok('transport_profiles: 放宽只对 wifi 生效')

# ------------------------------------------------- 2. 图像-控制样本间隔判定矩阵
assert issubclass(R.QualityAbort, RuntimeError)
hard = TP.timing('wifi')['control_sample_hard_age']
assert R.classify_control_sample_age(.040, hard) == 'ok'
assert R.classify_control_sample_age(.060, hard) == 'stale'
assert R.classify_control_sample_age(.200, hard) == 'stale'
try:
    R.classify_control_sample_age(.400, hard)
    raise AssertionError('400 ms 应当中止')
except R.QualityAbort as error:
    assert '样本通道中断' in str(error), error
for age in (.060, .200, .400):
    try:
        R.classify_control_sample_age(age, 0.0)
        raise AssertionError('有线下 %.0f ms 应当中止' % (age * 1000))
    except R.QualityAbort:
        pass
ok('WiFi 60/200 ms 写并标记、400 ms 作废但不停臂；有线 60 ms 仍中止')

# -------------------------------------------------- 3. 重复样本幂等（4.3 Cat 侧）
class FakeEpisode:
    started = 0.0
    def __init__(self):
        self.rows = []
    def append_raw(self, row):
        self.rows.append(row['t'])


samples = LR.Samples()
episode = FakeEpisode()
samples.episode = episode
for t in (1.000, 1.008, 1.016):
    samples.add(sample(t))
assert episode.rows == [1.000, 1.008, 1.016], episode.rows

samples.add(sample(1.016))                       # 重复最后一条
samples.add(sample(1.000))                       # 重复更早的一条
assert len(samples.history) == 3, len(samples.history)
assert episode.rows == [1.000, 1.008, 1.016], '重复样本不能二次写进数据集：%s' % episode.rows

samples.add(sample(1.024))                       # 新的一条照常收
assert episode.rows[-1] == 1.024

try:
    samples.add(sample(1.012))                   # 真正的乱序：比最后一条早、又不在历史里
    raise AssertionError('乱序样本必须报错')
except ValueError as error:
    assert 'ordered' in str(error), error
assert episode.rows[-1] == 1.024, '报错的样本不能已经写进数据集'
ok('Samples.add: 时间戳完全相同静默跳过（去重在 append_raw 之前），真乱序仍然报错')

# --------------------------- 3b. live_from：第一条「录制开始后」的样本的 t_send
# recorder 用它跳过「拍摄时刻早于第一条活样本」的头几帧。那几帧按定义配不到活样本：
# START 快照是 ARM 在 __init__ 时拍的，等它跨过链路进到 Cat，第一帧图像早就被配过了，
# 只能配回快照里最后一条 -> 「间隔几百毫秒」-> 整条 episode 当场作废（frames=0）。
# 2026-12-11 线上三条 episode（缓冲恰好 120 条 = 只有快照）就是这么废的。
fresh = LR.Samples()
assert fresh.live_from is None
fresh.add(sample(2.000))                         # START 快照：episode 还没挂上
assert fresh.live_from is None, '录制开始前的历史不算活样本'
fresh.episode = FakeEpisode()
fresh.add(sample(2.008))
assert fresh.live_from == 2.008, fresh.live_from
fresh.add(sample(2.016))
assert fresh.live_from == 2.008, '只记第一条，之后不许再动'
ok('Samples.live_from: 只认录制开始后的第一条样本，快照不算')

# ------------------------------------------------------- 4. 质检报告的阈值
try:
    import h5py
except ImportError:
    import native_hdf5 as h5py


def quality_for(ages_s):
    cfg = {'fps': 30, 'control_hz': 120, 'connection_profile': 'wifi',
           'cameras': [{'name': 'cam1', 'serial': 'TEST'}]}
    with tempfile.TemporaryDirectory() as folder:
        path = str(Path(folder) / 'episode.hdf5')
        n = len(ages_s)
        with h5py.File(path, 'x') as f:
            f.attrs['control_sample_age_limit_s'] = R.CONTROL_SAMPLE_MAX_AGE
            R.Episode.append_batch(f, 'action', np.zeros((max(n, 1), 7)), 'float32')
            R.Episode.append_batch(f, 'observations/qpos', np.zeros((max(n, 1), 7)), 'float32')
            if n:
                R.Episode.append_batch(f, 'timing/control_sample_age', np.asarray(ages_s), 'float64')
        return R.inspect_quality(path, cfg)


few = quality_for([.004] * 99 + [.060])
assert few['control_sample_stale_frames'] == 1, few
assert [t for t in few['warnings'] if '偏旧' in t], few['warnings']
assert not [t for t in few['issues'] if '偏旧' in t], few['issues']

many = quality_for([.004] * 95 + [.060] * 5)
assert many['control_sample_stale_frames'] == 5, many
assert [t for t in many['issues'] if '偏旧' in t], many['issues']
ok('质检报告: 超标 >0 记 warning，占比 >2% 升级为 issue')

# --------------------------------- 5. 质量问题不得触发 RECORDER_STOP（4.5）
stops = []
LR.Samples.request_stop = lambda self, reason: stops.append(reason)


class StubEpisode:
    def __init__(self):
        self.done = threading.Event()
        self.finished = []
    def finish(self, reason=None, quality_only=False):
        self.finished.append((reason, quality_only))


class StubCameras:
    cfg = {'cameras': [], 'width': 1280, 'height': 720, 'fps': 30}


local = LR.LocalRecorder(StubCameras(), 'wifi')
local.episode, local.samples = StubEpisode(), LR.Samples()
local.fail('记录控制连接断开，已停止本地录制')
assert local.episode.finished == [('记录控制连接断开，已停止本地录制', True)], local.episode.finished
assert stops == [], '录制控制连接断开不该锁停从臂，链路真断了有 peer_lease 看门狗兜底：%s' % stops
ok('LocalRecorder.fail: 作废这条 episode，不发 RECORDER_STOP')

# finish() 要把「这是质量问题」带到 _record 的中止点上
episode = object.__new__(R.Episode)
episode.stop = threading.Event()
episode.finish('样本偏旧', quality_only=True)
assert episode.abort_reason == '样本偏旧' and episode.abort_quality_only is True
episode = object.__new__(R.Episode)
episode.stop = threading.Event()
episode.finish('磁盘满了')
assert episode.abort_quality_only is False, '默认仍然算致命'
ok('Episode.finish: quality_only 跟着中止原因一起传下去，默认致命')

print('ALL LUBANCAT RECORDER OFFLINE CHECKS PASSED')
