#!/usr/bin/env python3
"""control_timing 的 CPU 亲和选核逻辑，离线自检（不需要真实硬件）。

    python3 test_rt_cpus_offline.py

验证的是「控制线程该待在哪些核上」这个决定本身：大小核怎么分、
哪些核被设备中断占着、拿不到信息时是否安全退回「不动亲和」。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import control_timing as ct


FAILURES = []


def check(name, condition, detail=''):
    print(('PASS ' if condition else 'FAIL ') + name + (('  ' + str(detail)) if not condition else ''))
    if not condition:
        FAILURES.append(name)


# 现场这台 ARM：Intel Core Ultra 7 265K，8 个 P 核 + 12 个 E 核，无超线程。
ARROW_LAKE = {c: 6900000 if c in (1, 4) else 6800000 if c < 8 else 6500000 for c in range(20)}

# 现场 /proc/interrupts 的样子（20 列，计数和落点取自实际读数）。
def _irq_line(number, counts, tail):
    row = [0] * 20
    for cpu, value in counts.items():
        row[cpu] = value
    return '%4d: %s  %s' % (number, ' '.join('%10d' % v for v in row), tail)


REAL_INTERRUPTS = '\n'.join([
    '           ' + ' '.join('%10s' % ('CPU%d' % c) for c in range(20)),
    _irq_line(126, {1: 15214442}, 'IR-PCI-MSIX-0000:00:14.0  0-edge  xhci_hcd'),
    _irq_line(134, {2: 400, 11: 841477}, 'IR-PCI-MSIX-0000:00:1f.6  0-edge  enp128s31f6'),
    _irq_line(139, {5: 101521}, 'IR-PCI-MSIX-0000:02:00.0  3-edge  nvme0q3'),
    _irq_line(140, {0: 12, 7: 3}, 'IR-PCI-MSIX-0000:02:00.0  4-edge  nvme0q4'),
    ' LOC: ' + ' '.join('%10d' % 9097406 for _ in range(20)) + '  Local timer interrupts',
    ' CAL: ' + ' '.join('%10d' % 1933078 for _ in range(20)) + '  Function call interrupts',
]) + '\n'


def performance_core_checks():
    print('\n-- 大小核怎么分 --')
    fast = ct._performance_cpus(ARROW_LAKE)
    check('P 核全中、E 核全不中', fast == set(range(8)), sorted(fast))
    check('6.9 GHz 和 6.8 GHz 都算 P 核（不按"距最高频 5%"切）',
          {1, 4} <= fast and {0, 2, 3, 5, 6, 7} <= fast)
    check('频率完全一致（非混合架构）就是全部核',
          ct._performance_cpus({c: 3600000 for c in range(8)}) == set(range(8)))
    check('两档频率时取断层之上那一档',
          ct._performance_cpus({0: 1000, 1: 1000, 2: 4000, 3: 4000}) == {2, 3})
    three = ct._performance_cpus({0: 1000, 1: 2000, 2: 2100, 3: 2200})
    check('三档时按最大断层切，不是只取最高那一档', three == {1, 2, 3}, sorted(three))
    check('空输入不炸', ct._performance_cpus({}) == set())


def interrupt_checks():
    print('\n-- 哪些核被设备中断占着 --')
    hot = ct._interrupt_cpus(REAL_INTERRUPTS)
    check('xhci（到 LubanCat 的 USB 链路）那个核被认出来', 1 in hot, sorted(hot))
    check('网卡那个核也被认出来', 11 in hot, sorted(hot))
    check('计数很小的中断不算（nvme0q4 只有 15 次）', 0 not in hot and 7 not in hot, sorted(hot))
    check('占比不到 1% 的中断不算（nvme0q3 是 xhci 的 0.67%）', 5 not in hot, sorted(hot))
    check('LOC/CAL 这类每核计数器被跳过（否则每个核都成了"中断核"）',
          hot == {1, 11}, sorted(hot))
    check('空文件返回空集，不是报错', ct._interrupt_cpus('') == set())
    check('只有表头也返回空集', ct._interrupt_cpus('           CPU0       CPU1\n') == set())
    quiet = ct._interrupt_cpus(
        '     CPU0   CPU1\n 1:    30     12  IR-IO-APIC   1-edge   i8042\n')
    check('全机器都没有忙中断时不排除任何核', quiet == set(), sorted(quiet))


def selection_checks():
    print('\n-- 最终选出来的核 --')
    chosen = ct._performance_cpus(ARROW_LAKE) - ct._interrupt_cpus(REAL_INTERRUPTS)
    check('选中的全是 P 核', chosen <= set(range(8)), sorted(chosen))
    check('cpu1 被排除（xhci 中断就在它上面）', 1 not in chosen, sorted(chosen))
    check('E 核一个都不选（实测不设亲和时控制线程多半在 cpu19）',
          not (chosen & set(range(8, 20))), sorted(chosen))
    check('剩下的核够用，不会把自己逼到单核', len(chosen) >= 4, sorted(chosen))
    check('这台机器上就是 {0,2,3,4,5,6,7}', chosen == {0, 2, 3, 4, 5, 6, 7}, sorted(chosen))


def fallback_checks():
    print('\n-- 拿不到信息时必须安全退回 --')
    saved = ct._cpu_max_freqs
    try:
        ct._cpu_max_freqs = lambda: {}
        os.environ.pop('PIPER_RT_CPUS', None)
        check('读不到 CPU 频率就返回 None（= 不动亲和，维持改动前的行为）',
              ct.realtime_cpus() is None)
    finally:
        ct._cpu_max_freqs = saved

    os.environ['PIPER_RT_CPUS'] = '2,3,4'
    check('环境变量能覆盖', ct.realtime_cpus() == {2, 3, 4}, ct.realtime_cpus())
    os.environ['PIPER_RT_CPUS'] = '  5   6 '
    check('空格分隔也认', ct.realtime_cpus() == {5, 6}, ct.realtime_cpus())
    os.environ['PIPER_RT_CPUS'] = ''
    check('设成空字符串 = 明确要求不动亲和', ct.realtime_cpus() is None)
    os.environ['PIPER_RT_CPUS'] = 'abc'
    check('写错了也只是不动亲和，不抛异常', ct.realtime_cpus() is None)
    os.environ.pop('PIPER_RT_CPUS', None)


def live_check():
    print('\n-- 这台机器实际会选出什么（仅供参考，不计入成败）--')
    freqs = ct._cpu_max_freqs()
    if not freqs:
        print('     读不到 /sys 的 CPU 频率（多半不是 Linux），跳过')
        return
    fast = ct._performance_cpus(freqs)
    hot = ct._interrupt_cpus(ct._read_interrupts())
    print('     性能核: %s' % sorted(fast))
    print('     中断核: %s' % sorted(hot))
    print('     控制线程将被限制到: %s' % sorted(ct.realtime_cpus() or []))


def main():
    performance_core_checks()
    interrupt_checks()
    selection_checks()
    fallback_checks()
    live_check()
    total = 26
    print('\n%d 项检查，失败 %d 项' % (total, len(FAILURES)))
    for name in FAILURES:
        print('  FAILED: ' + name)
    return 1 if FAILURES else 0


if __name__ == '__main__':
    sys.exit(main())
