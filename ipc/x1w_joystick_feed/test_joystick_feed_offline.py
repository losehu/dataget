#!/usr/bin/env python3
"""工控机输出 ↔ ARM 读取器的格式契约（离线样本，不需要 ROS，也不需要链路）。

    python3 test_joystick_feed_offline.py [--base-feed <ARM 的 base_feed.py 路径>]

把工控机侧真正用来生成每一行的函数（format_line / Grid），和 ARM 侧真正用来解析
每一行的函数（base_feed.Feed.accept），接在一起跑一遍合成的手柄样本：
  * 工控机发出的每一行都必须被 ARM 接受，数值一位不差（float32 量化之内）；
  * 时间戳必须被映射回 ARM 时钟后仍然保持 50 Hz 的间隔；
  * 静默、NaN、坏行必须被双方一致地丢掉，绝不能变成"零指令"。

不覆盖的部分（没有 ROS、没有物理链路，只能在工控机上验）：rclpy 订阅本身、
Twist 消息的字段读取、QoS、private 模式下只读 SDK 的拉起与退出。
"""
import argparse
import importlib.util
import math
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve().parent
DEFAULT_BASE_FEED = HERE.parent.parent / 'arm' / 'piper_teleop_cat_door' / 'base_feed.py'
MIN_DELAY = .004                                   # 合成数据里的最小传输延迟（固定偏置，滤不掉）
FAILED = []


def check(name, condition, detail=''):
    print(('PASS ' if condition else 'FAIL ') + name + (('  ' + detail) if detail and not condition else ''))
    if not condition:
        FAILED.append(name)


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-feed', default=str(DEFAULT_BASE_FEED))
    args = parser.parse_args()
    if not Path(args.base_feed).exists():
        print('找不到 ARM 的 base_feed.py：' + args.base_feed, file=sys.stderr)
        return 2
    ipc = load(HERE / 'x1w_joystick_feed.py', 'x1w_joystick_feed')
    arm = load(args.base_feed, 'base_feed')

    folder = Path(tempfile.mkdtemp(prefix='joystick-contract-'))
    feed = arm.Feed({'shm_path': str(folder / 'shm'), 'status_path': str(folder / 'status.json'),
                     'source_command': ['true']})
    reader = arm.Reader({'shm_path': str(folder / 'shm'), 'stale_nan_s': 1e9})

    # 合成一段手柄输入：100 Hz 源（SDK 的发布率），工控机抽到 50 Hz。
    ipc_clock, arm_clock, skew = 90000., 500., 89500.          # 两台机器的单调时钟差
    grid = ipc.Grid(50)
    sent, accepted, mismatch = [], 0, []
    for n in range(400):
        ipc_now = ipc_clock + n * .01
        u = (round(.8 * math.sin(n / 25), 6), round(-.3 * math.cos(n / 40), 6),
             round(.25 * math.sin(n / 11), 6))
        if not grid.due(ipc_now):
            continue
        line = ipc.format_line(ipc_now, *u)
        sent.append((ipc_now, u))
        arrival = ipc_now - skew + MIN_DELAY + .0005 * (n % 3)   # ARM 时钟 + SSH 抖动
        if feed.accept(line, arrival) is None:
            mismatch.append(line)
            continue
        accepted += 1
        back = reader.shm.read()
        if back is None or any(abs(a - b) > 2e-7 for a, b in zip(back['u'], u)):
            mismatch.append((line, back and back['u']))

    check('工控机发出的每一行都被 ARM 接受', not mismatch and accepted == len(sent),
          '发出 %d，接受 %d，不一致 %s' % (len(sent), accepted, mismatch[:2]))
    check('100 Hz 源在工控机侧被抽成 50 Hz', len(sent) == 200, str(len(sent)))
    check('ARM 读到的数值与工控机发出的完全一致（没有缩放、没有死区、没有符号翻转）',
          not mismatch)

    last = reader.shm.read()
    # 滑动最小值只能滤掉抖动，滤不掉固定的最小传输延迟：映射后的时刻 = 源时刻 + 最小延迟。
    expected_arm_time = sent[-1][0] - skew + MIN_DELAY
    check('时间戳被映射回 ARM 时钟（= 源时刻 + 4 ms 最小传输延迟）',
          abs(last['local_t'] - expected_arm_time) < 1e-6,
          '%.6f vs %.6f' % (last['local_t'], expected_arm_time))
    check('映射后的间隔仍是 20 ms',
          abs(feed.hz() - 50) < .5, '%.2f Hz' % feed.hz())
    check('ARM 侧保留了工控机的原始时间戳', abs(last['source_t'] - sent[-1][0]) < 1e-6)

    rejected_before = feed.rejected
    # 小回退要相对**最后一条已接收**的时间戳，否则就是"源端重启"那条路径了
    backwards = sent[-1][0] - .5
    for line in ('', 'ipc_receive_mono_s,rc_linear_x,rc_linear_y,rc_angular_z',
                 '%.6f,nan,0,0' % (sent[-1][0] + 9.), '%.6f,0,0' % (sent[-1][0] + 9.),
                 '%.6f,0,0,0' % backwards):
        check('ARM 丢弃坏行：' + (line[:40] or '<空行>'),
              feed.accept(line, arm_clock + 9.) is None)
    check('坏行只是被丢弃，不会变成零指令（计数增加，数值不变）',
          feed.rejected > rejected_before and reader.shm.read()['counter'] == last['counter'])

    # 工控机重启后单调时钟从头开始：这不是坏数据，要重新估时钟偏移并继续
    restarted = feed.accept('120.000000,0.100000,0.200000,0.300000', arm_clock + 20.)
    check('工控机重启（时间戳大幅回退）后重新对时并继续输出',
          restarted is not None and abs(restarted - (arm_clock + 20.)) < 1e-6,
          str(restarted))

    # 工控机那边的静默：Grid 不会补点，base_feed 也收不到行 → ARM 侧只会变旧，不会归零
    silent = ipc.Grid(50)
    check('源端静默时工控机一行都不发（静默 ≠ 零）',
          [t for t in (ipc_clock + 50, ipc_clock + 50.004) if silent.due(t)] == [ipc_clock + 50])
    stale_reader = arm.Reader({'shm_path': str(folder / 'shm'), 'stale_nan_s': 1.})
    u, stamp = stale_reader.sample(last['local_t'] + 5)
    check('ARM 侧超龄即 NaN，不会保留旧指令', all(math.isnan(v) for v in u) and math.isnan(stamp))

    feed.close()
    reader.close()
    stale_reader.close()
    print('\n%d failed' % len(FAILED))
    for name in FAILED:
        print('  FAILED:', name)
    return 1 if FAILED else 0


if __name__ == '__main__':
    sys.exit(main())
