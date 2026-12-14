"""真实录制自测：真链路、真 LubanCat、真相机、真 HDF5 写盘，只有控制样本是合成的。

不碰 CAN、不发 CMD、不动手臂——只走「录制」这条路，用来在改完之后自己验证到底能不能录，
而不是让操作员去按回车试。

前提：采集程序必须关着（本脚本自己抢 .app.lock，抢不到就拒绝运行）。

用法（主机，~/piper_teleop_cat_door）：
    /home/Ghn11/piper_teleop_cat/.venv-py310/bin/python test_record_live.py [秒数]
"""
import collections
import fcntl
import json
from pathlib import Path
import sys
import threading
import time

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from wired_common import ROOT as SHARED_ROOT
from wired_client import get_link
from wired_cameras import Cameras
import remote_recorder as RR

ROOT = Path(__file__).resolve().parent
ARGS = sys.argv[1:]
RPC_MODE = 'rpc' in ARGS            # t_send 用真实链路往返确认时刻取，和 RemoteBus 一模一样
# lag=0.35 把 t_send 往后推 0.35 s，模拟「跟随指令的确认被拖慢」。Cat 侧 sample_before
# 按 t_send <= 图像时间 筛样本、却按 t 算年龄，所以确认一慢，年龄就凭空变大。
LAG = next((float(a[4:]) for a in ARGS if a.startswith('lag=')), 0.0)
# stale=0.6 让 START 带过去的历史整体旧 0.6 s，复现真机现象：映射 120 条 + 传 114 KB +
# Cat 解析 + 建 HDF5 这条流水线跑完后，第一帧图像配到的只能是快照里最后那条。
STALE = next((float(a[6:]) for a in ARGS if a.startswith('stale=')), 0.0)
# nolive=0.5 让活样本推迟 0.5 s 才开始送。真机上 RemoteEpisode.run 要先把 120 条真实样本
# 映射完、再 sendall 114 KB 的 START，之后才轮到第一批 SAMPLES；而 Cat 收到 START 就立刻
# 开始配帧。这段空窗正是故障发生的地方，不模拟出来就复现不了。
NOLIVE = next((float(a[7:]) for a in ARGS if a.startswith('nolive=')), 0.0)
SECONDS = float(next((a for a in ARGS if a != 'rpc' and not a.startswith('lag=')
                      and not a.startswith('stale=') and not a.startswith('nolive=')), 10.0))
EPISODE_ID = 999001          # 远离真实 episode 编号，跑完就删


def cleanup_episode_files(cfg):
    """删掉本次自测写出的 HDF5。

    2026-12-11：这个函数原本不存在，注释却写着「跑完就删」。结果 1.74 GB 的
    episode_999001.pending.hdf5 留在了 raw/ 里，下一次 Library 启动对账时把它当成
    一条「采集到一半、目录里却没登记」的真 episode 收编成了 1573 号。
    自测产生的东西，必须由自测自己收干净。
    """
    import glob
    import os
    removed = 0
    root = cfg.get('data_root') or ''
    for folder in ('raw', 'discarded'):
        for path in glob.glob(os.path.join(root, folder, 'episode_%06d.*' % EPISODE_ID)):
            try:
                os.remove(path)
                removed += 1
            except OSError as error:
                print('清理失败（请手工删除）：%s %s' % (path, error))
    print('已清理 %d 个自测文件 episode_%06d.*' % (removed, EPISODE_ID))


class FakeController:
    """只提供 RemoteEpisode 需要的三样东西：lock、history、request_stop。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.history = collections.deque(maxlen=500)
        self.stops = []
        self.episode = None

    def request_stop(self, reason):
        # 真程序里这一步会停跟随、锁住从臂。本测试里只记下来——
        # 「录制出问题时它被调用了没有」正是 4.5 要盯的事。
        self.stops.append(reason)
        print('  !! request_stop(%s)' % reason, flush=True)


def make_sample(t, t_send=None):
    """和 control.py 控制循环里构造的样本同形状（state_times/leader_times 是 4 元素）。

    t_send 在真程序里是 RemoteBus.last_send_monotonic，也就是跟随指令被 LubanCat 确认的
    时刻，不是样本产生的时刻。Cat 侧按 t_send <= 图像时间 筛样本、却按 t 算年龄，所以
    链路确认一慢，年龄就凭空变大。rpc 模式就是用来复现这件事的。
    """
    zeros = np.zeros(7)
    return {'t': t, 't_send': t if t_send is None else t_send, 'state': zeros.copy(), 'action': zeros.copy(),
            'leader': zeros.copy(), 'state_times': np.full(4, t), 'leader_times': np.full(4, t),
            'leader_hold': False, 'leader_link_response': t,
            'leader_raw': zeros.copy(), 'gripper_saturated': False}


def main():
    lock_path = SHARED_ROOT / '.app.lock'
    handle = open(lock_path, 'a')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit('采集程序正在运行，拒绝测试（请先关闭）')

    cfg = json.loads((ROOT / 'config.json').read_text())
    import atexit
    atexit.register(cleanup_episode_files, cfg)   # 无论成功、失败还是异常退出，都收干净
    hz = cfg.get('control_hz', 120)
    print('profile=%s  control_hz=%s  record_on_nvidia=%s'
          % (cfg.get('connection_profile'), hz, cfg.get('record_on_nvidia')), flush=True)

    link = get_link()
    link.require_ready(timeout=15)
    print('链路就绪  clock_uncertainty=%.2f ms' % (link.clock.uncertainty * 1000), flush=True)

    cameras = Cameras(cfg)
    deadline = time.monotonic() + 20
    while True:
        try:
            cameras.capture_snapshot()
            break
        except RuntimeError as error:
            if time.monotonic() > deadline:
                cameras.close()
                sys.exit('相机未就绪: %s' % error)
            time.sleep(.2)
    print('相机就绪', flush=True)

    controller = FakeController()
    now = time.monotonic()
    for i in range(120, 0, -1):                      # 预填 1 秒历史，模拟已经在跑的控制循环
        t0 = now - STALE - i / hz
        controller.history.append(make_sample(t0, t0 + LAG))

    stop = threading.Event()

    lags = []

    def control_loop(episode):
        if NOLIVE:
            stop.wait(NOLIVE)
        step = 1 / hz
        next_t = time.monotonic()
        last_send = None
        while not stop.is_set():
            t = time.monotonic()
            t_send = None
            if RPC_MODE:
                try:
                    result = link.rpc('PING')
                except Exception:
                    result = None
                if result is not None and 'sent' in result:
                    last_send = link.clock.local(result['sent'])
                t_send = last_send
                if t_send is not None:
                    lags.append((t_send - t) * 1000)
            if LAG:
                t_send = t + LAG
            sample = make_sample(t, t_send)
            with controller.lock:
                controller.history.append(sample)
            if not episode.stop.is_set():
                episode.append_raw(sample)
            next_t += step
            time.sleep(max(0, next_t - time.monotonic()))

    episode = RR.RemoteEpisode(cfg, 'SELFTEST', cameras, controller=controller,
                               episode_id=EPISODE_ID)
    controller.episode = episode
    worker = threading.Thread(target=control_loop, args=(episode,), daemon=True)
    worker.start()
    print('录制已请求，跑 %.0f 秒…' % SECONDS, flush=True)

    end = time.monotonic() + SECONDS
    while time.monotonic() < end and not episode.done.is_set():
        time.sleep(1)
        print('  t=%4.0fs  frames=%-5d error=%s'
              % (SECONDS - (end - time.monotonic()), episode.frames, episode.error), flush=True)

    if not episode.done.is_set():
        episode.finish()
    episode.done.wait(20)
    stop.set()
    worker.join(2)
    cameras.close()

    print('\n================ 结果 ================')
    print('t_send 来源  :', '真实链路确认 (rpc)' if RPC_MODE
          else ('本地时刻 + 注入 %.0f ms 确认延迟' % (LAG * 1000) if LAG else '本地时刻 (t_send = t)'))
    if lags:
        ordered = sorted(lags)
        pick = lambda q: ordered[min(len(ordered) - 1, int(len(ordered) * q))]
        print('t_send-t (ms): p50 %.1f  p95 %.1f  max %.1f  (%d 个样本)'
              % (pick(.5), pick(.95), ordered[-1], len(ordered)))
    print('frames        :', episode.frames)
    print('error         :', episode.error)
    print('quality_only  :', episode.quality_only)
    print('request_stop  :', controller.stops or '（没调用——这是对的）')
    quality = episode.quality or {}
    for key in ('control_sample_age_ms', 'control_sample_stale_frames', 'control_sample_stale_ratio',
                'control_timing_gaps', 'measured_fps', 'image_action_skew_ms'):
        if key in quality:
            print('%-14s:' % key, quality[key])
    for key in ('issues', 'warnings'):
        for text in quality.get(key, []):
            print('%-14s: %s' % (key, text))

    good = episode.frames > 0 and not episode.error
    print('\n%s' % ('录制成功' if good else '录制失败'))
    return 0 if good else 1


if __name__ == '__main__':
    sys.exit(main())
