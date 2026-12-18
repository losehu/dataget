#!/usr/bin/env python3
"""Offline, two-sided WiFi control timing report. No keys or robot access needed."""
import argparse
from bisect import bisect_left
from collections import Counter, defaultdict, deque
from datetime import datetime
import errno
import json
from pathlib import Path
import sys

MS = 1_000_000
REJECT = {-1: '验签或解码失败', -2: '重复或乱序', -3: '会话不匹配', -4: '主动拒绝', -5: '路由不符'}


def ms(ns):
    return round(ns / MS, 3) if ns is not None else None


def summary(values):
    a = sorted(values)
    if not a:
        return dict(count=0, max_ms=None, p99_ms=None, over_60ms=0, over_120ms=0)
    return dict(count=len(a), max_ms=ms(a[-1]), p99_ms=ms(a[(len(a)*99-1)//100]),
                over_60ms=sum(v > 60*MS for v in a), over_120ms=sum(v > 120*MS for v in a))


def index_rows(rows):
    """Assign epochs before grouping by session, since n includes both directions."""
    sessions = defaultdict(list)
    holes = steps = skipped = 0
    previous = offset = first = step_wall = None
    for r in rows:
        n = r['n']
        if first is None:
            first = n
        if previous is not None and n != previous + 1:
            holes += 1
        previous = n
        # SO_TIMESTAMPNS and time_ns use realtime. Don't attribute discontinuities
        # in realtime - monotonic to transport or scheduler delays.
        current = r['wall_ns'] - r['mono_ns']
        jump = offset is not None and abs(offset-current) > 2*MS
        offset = current
        if jump:
            steps += 1
            step_wall = r['wall_ns']
        if not r['session']:
            skipped += 1
            continue
        r['_epoch'] = holes
        r['_step'] = steps
        # Several old packets may drain after one clock change.
        r['_jump'] = jump or (step_wall is not None and r['kernel_ns'] < step_wall)
        sessions[r['session']].append(r)
    return sessions, dict(first_n=first, last_n=previous, wrapped=bool(first and first > 1),
                          discontinuities=holes, clock_discontinuities=steps, unpaired_rows=skipped)


def kernel_time(r):
    if r['_jump'] or not 0 < r['kernel_ns'] <= r['wall_ns']:
        return None
    return r['kernel_ns']


def kernel_delta(a, b):
    if a['_step'] != b['_step'] or a['_epoch'] != b['_epoch']:
        return None
    ka, kb = kernel_time(a), kernel_time(b)
    return kb-ka if ka and kb and kb >= ka else None


def max_burst(rx, sent):
    """Find adjacent, matched packets whose arrival span is much shorter than TX."""
    window = deque()
    best = None
    biggest = 0
    for row in rx:
        tx = sent.get(row['seq'])
        if not tx or not kernel_time(row):
            window.clear()
            continue
        if window:
            prev, prev_tx = window[-1]
            if (kernel_delta(prev, row) is None or prev_tx['_epoch'] != tx['_epoch']
                    or prev['seq'] >= row['seq'] or prev_tx['mono_ns'] > tx['mono_ns']):
                window.clear()
        while window and row['kernel_ns']-window[0][0]['kernel_ns'] > 4*MS:
            window.popleft()
        window.append((row, tx))
        start, start_tx = window[0]
        span = tx['mono_ns'] - start_tx['mono_ns']
        if len(window) >= 3 and span > biggest:
            biggest = span
            best = dict(count=len(window), first_seq=start['seq'], last_seq=row['seq'],
                        tx_span_ms=ms(span), kernel_span_ms=ms(row['kernel_ns']-start['kernel_ns']))
    return best


def direction_report(source, destination):
    tx = [r for r in source if r['direction'] == 'tx']
    rx = [r for r in destination if r['direction'] == 'rx']
    successful = [r for r in tx if r['result'] == 0]
    sent = {r['seq']: r for r in successful}
    failures = Counter(errno.errorcode.get(r['result'], str(r['result'])) for r in tx if r['result'] > 0)
    rejects = Counter(REJECT.get(r['result'], str(r['result'])) for r in rx if r['result'] < 0)
    # Only authenticated, attributable packets can establish overlap. Count a
    # late or rejected packet as received even if it couldn't refresh a lease.
    received = {}
    reordered = duplicate = 0
    high = -1
    for r in rx:
        if r['result'] in (-1, -3, -5):
            continue
        seq = r['seq']
        if seq in received:
            duplicate += 1
        elif seq < high:
            reordered += 1
        high = max(high, seq)
        received.setdefault(seq, r)
    common = sorted(sent.keys() & received.keys())
    unobserved = sorted(sent.keys() - received.keys())
    missing = unknown = edges = 0
    if common:
        # An interior missing row is ambiguous if either trace has a hole
        # between its bounding records. Never label an unmatched tail as loss.
        for left, right in zip(common, common[1:]):
            if right == left + 1:
                continue
            incomplete = (sent[left]['_epoch'] != sent[right]['_epoch']
                          or received[left]['_epoch'] != received[right]['_epoch'])
            count = bisect_left(unobserved, right) - bisect_left(unobserved, left)
            if incomplete:
                unknown += count
            else:
                missing += count
        edges = len(unobserved) - missing - unknown
    else:
        unknown = len(unobserved)

    kernel_gaps, app_gaps, wait, valid_gaps, failed_gaps = [], [], [], [], []
    previous = valid = None
    prev_counter = None
    socket_drops = None
    for row in rx:
        drop = row['drops']
        if drop >= 0:
            if prev_counter is not None and drop >= prev_counter:
                socket_drops = (socket_drops or 0) + drop-prev_counter
            prev_counter = drop
        if kernel_time(row):
            wait.append(row['wall_ns']-row['kernel_ns'])
        if previous and previous['_epoch'] == row['_epoch']:
            gap = kernel_delta(previous, row)
            if gap is not None:
                kernel_gaps.append(gap)
            app_gaps.append(row['mono_ns'] - previous['mono_ns'])
        previous = row
        if row['result']:
            continue
        if valid and valid['_epoch'] == row['_epoch']:
            elapsed = row['mono_ns']-valid['mono_ns']
            valid_gaps.append(elapsed)
            if elapsed > 60*MS:
                a, b = sent.get(valid['seq']), sent.get(row['seq'])
                tx_span = b['mono_ns'] - a['mono_ns'] if a and b and a['_epoch'] == b['_epoch'] else None
                failed_gaps.append(dict(first_seq=valid['seq'], last_seq=row['seq'],
                                        app_gap_ms=ms(elapsed), kernel_span_ms=ms(kernel_delta(valid, row)),
                                        tx_span_ms=ms(tx_span)))
        valid = row

    tx_gaps = [b['mono_ns']-a['mono_ns'] for a, b in zip(successful, successful[1:])
               if a['_epoch'] == b['_epoch']]
    acks = [r['size'] for r in successful if r['kind'] == 'ACK']
    queues = [r['outq_bytes'] for r in tx if r.get('outq_bytes', -1) >= 0]
    return dict(sent=len(sent), sent_bytes=sum(r['size'] for r in successful),
                max_send_queue_bytes=max(queues, default=None),
                ack_packets=len(acks), mean_ack_bytes=round(sum(acks)/len(acks), 1) if acks else None,
                send_errors=dict(failures), received=len(rx), rejected=dict(rejects),
                matched=len(common), duplicate=duplicate, reordered=reordered,
                accepted_out_of_order=sum(r['result'] == 1 for r in rx),
                missing_in_overlap=missing, edge_tx=edges, unknown_tx=unknown,
                unpaired_rx=len(received)-len(common), socket_drops_delta=socket_drops,
                tx_gap=summary(tx_gaps), kernel_gap=summary(kernel_gaps),
                app_gap=summary(app_gaps), accepted_gap=summary(valid_gaps),
                kernel_to_app=summary(wait), missing_kernel_samples=len(rx)-len(wait),
                worst_burst=max_burst(list(received.values()), sent),
                longest_accepted_gaps=sorted(failed_gaps, key=lambda r: -r['app_gap_ms'])[:8])


def events(rows):
    previous = {}
    output = []
    pending = []
    for r in rows:
        if r['direction'] == 'event':
            item = dict(kind=r['kind'], result=r['result'], wall_ns=r['wall_ns'], n=r['n'])
            for k in ('rx', 'valid_rx', 'tx'):
                p = previous.get(k)
                if p and p['_epoch'] == r['_epoch']:
                    item[k + '_age_ms'] = ms(r['mono_ns']-p['mono_ns'])
                    item[k + '_seq'] = p['seq']
            output.append(item)
            pending.append((r, item))
        else:
            previous[r['direction']] = r
            if r['direction'] == 'rx' and r['result'] == 0:
                # A packet already in this endpoint's kernel at the time of
                # the event can reveal a delayed reader, even from one trace.
                for e, item in pending:
                    if (e['_epoch'] == r['_epoch'] and e['_step'] == r['_step']
                            and kernel_time(r) and r['kernel_ns'] < e['wall_ns']):
                        item['queued_seq'] = r['seq']
                        item['queued_before_event_ms'] = ms(e['wall_ns']-r['kernel_ns'])
                pending.clear()
                previous['valid_rx'] = r
    return output


def analyse(host_rows, cat_rows):
    host, ha = index_rows(host_rows)
    cat, ca = index_rows(cat_rows)
    results = []
    for sid in dict.fromkeys([*host, *cat]):
        a, b = host[sid], cat[sid]
        results.append(dict(session=f'{sid:016x}', host_to_cat=direction_report(a, b),
                            cat_to_host=direction_report(b, a),
                            host_events=events(a), cat_events=events(b)))
    return dict(host=ha, cat=ca, sessions=results)


def render(report):
    def text(v):
        return '无数据' if v is None else str(v)

    lines = ['PiPER 控制报文双端诊断（间隔单位 ms）']
    for key, name in [('host', '主机'), ('cat', '板端')]:
        info = report[key]
        lines.append(f"{name}日志 {info['first_n']}–{info['last_n']}，"
                     f"起点{'已滚动' if info['wrapped'] else '未滚动'}，中断 {info['discontinuities']} 次，"
                     f"时钟跳变 {info['clock_discontinuities']} 次，未配对记录 {info['unpaired_rows']} 条")
    if not report['sessions']:
        lines.append('没有已配对的控制会话。')
    for session in report['sessions']:
        lines.append('\n会话 ' + session['session'])
        for key, name in [('host_to_cat', '主机 → 板端'), ('cat_to_host', '板端 → 主机')]:
            d = session[key]
            lines.append(f"  {name}  发送 {d['sent']}，收到 {d['received']}，配对 {d['matched']}。")
            if d.get('accepted_out_of_order'):
                lines.append(f"    已按原时间和序号处理 {d['accepted_out_of_order']} 个乱序包，不计为新的链路心跳。")
            if d['ack_packets']:
                lines.append(f"    确认包 {d['ack_packets']} 个，平均 UDP 载荷 {d['mean_ack_bytes']} 字节。")
            if not d['matched']:
                lines.append('    双端序号无重叠，无法判定传输丢失。')
            lines.append(f"    窗内发出未见 {d['missing_in_overlap']}，首尾未配对 {d['edge_tx']}，"
                         f"覆盖不明 {d['unknown_tx']}，乱序 {d['reordered']}，重复 {d['duplicate']}，"
                         f"收端队列丢弃增量 {text(d['socket_drops_delta'])}。")
            lines.append(f"    发送端 UDP 套接字待释放内存峰值 {text(d['max_send_queue_bytes'])} 字节。")
            if d['send_errors'] or d['rejected']:
                lines.append(f"    本地发送错误 {d['send_errors']}，收端拒绝 {d['rejected']}。")
            lines.append('    最大间隔 ' + '，'.join(label + ' ' + text(d[k]['max_ms']) for label, k in
                         [('发送', 'tx_gap'), ('内核收到', 'kernel_gap'), ('程序收到', 'app_gap'),
                          ('通过收包检查', 'accepted_gap')]) + '。')
            lines.append(f"    内核收到至程序处理最大 {text(d['kernel_to_app']['max_ms'])}，"
                         f"缺少可靠内核时刻 {d['missing_kernel_samples']} 条，"
                         f"通过收包检查的报文间隔超 120 ms 共 {d['accepted_gap']['over_120ms']} 次。")
            burst = d['worst_burst']
            if burst and burst['tx_span_ms'] > 4:
                lines.append(f"    集中到达最明显的一组共 {burst['count']} 包，发送跨度 "
                             f"{burst['tx_span_ms']}，到达跨度 {burst['kernel_span_ms']}。")
            for g in d['longest_accepted_gaps'][:3]:
                lines.append(f"    序号 {g['first_seq']} → {g['last_seq']}，程序有效间隔 "
                             f"{g['app_gap_ms']}，两端点包内核跨度 {text(g['kernel_span_ms'])}，"
                             f"发送跨度 {text(g['tx_span_ms'])}。")
        for side, label in [('host_events', '主机'), ('cat_events', '板端')]:
            for e in session[side][-6:]:
                stamp = datetime.fromtimestamp(e['wall_ns']/1e9).astimezone().isoformat(timespec='milliseconds')
                lines.append(f"  {label} {stamp} {e['kind']}（{e['result']}），距上次有效接收 "
                             f"{text(e.get('valid_rx_age_ms'))}，距上次发送 {text(e.get('tx_age_ms'))}。")
                if 'queued_seq' in e:
                    lines.append(f"    下一有效包 {e['queued_seq']} 在事件前 {e['queued_before_event_ms']} ms "
                                 "已到本机内核，事件后记入接收日志。")
    lines += ['', '收包检查涵盖验签与链路序号，后续时效检查、续租及执行结果仍以控制日志为准。',
              '内核至程序等待包含排队、线程调度和解码。只有同一端的间隔可直接相减。',
              '窗口内未见可能来自传输路径、主机队列或日志缺口，不能据此认定空口丢包。']
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description='按会话和控制报文序号对比主机、板端的日志副本')
    parser.add_argument('--host', type=Path, required=True)
    parser.add_argument('--cat', type=Path, required=True)
    parser.add_argument('--json', action='store_true', help='输出完整 JSON')
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'arm/piper_teleop_cat_door'))
    from wifi_trace import read_trace
    try:
        report = analyse(read_trace(args.host), read_trace(args.cat))
    except (OSError, ValueError, IndexError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report))


if __name__ == '__main__':
    main()
