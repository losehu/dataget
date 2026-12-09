"""Correlate ARM control phase alerts with kernel wakes, switches and futex waits."""
import argparse
from collections import deque
import json
import os
from pathlib import Path
import pwd
import re
import signal
import time


TRACE = Path('/sys/kernel/tracing/instances')
EVENT = re.compile(r'\[(\d+)\]\s+\S+\s+(\d+\.\d+):\s+(\w+):\s+(.*)')
SWITCH = re.compile(r'prev_pid=(\d+) .*?prev_state=(\S+) ==> .*?next_pid=(\d+)')
FUTEX = re.compile(r'\[(\d+)\]\s+\S+\s+(\d+\.\d+):\s+sys_futex(?:\(uaddr:\s*([0-9a-f]+),\s*op:\s*([0-9a-f]+)|\s*->\s*(0x[0-9a-f]+))')
STOP = False


def stop(*_):
    global STOP
    STOP = True


def target(worker):
    try:
        identity = json.loads(worker.read_text())
        pid, tid = int(identity['pid']), int(identity['tid'])
        if pid < 2 or tid < 2:
            return None
        proc = Path('/proc')/str(pid)
        arguments = (proc/'cmdline').read_bytes().split(b'\0')
        if (proc.stat().st_uid != pwd.getpwnam('arm').pw_uid
                or not (proc/'task'/str(tid)).is_dir()
                or b'teleop.py' not in arguments
                or (proc/'cwd').resolve() != worker.parent.parent):
            return None
        return tid
    except (OSError, ValueError, KeyError):
        return None


def event_row(line, tid):
    futex = FUTEX.search(line)
    if futex:
        cpu, timestamp, address, operation, result = futex.groups()
        row = [float(timestamp),int(cpu)]
        if operation is not None:
            return [*row,'futex_enter',int(operation,16),hash(address) & 0xfffffff]
        value = int(result,16)
        return [*row,'futex_exit',value-(1 << 64) if value >= 1 << 63 else value]
    match = EVENT.search(line)
    if not match:
        return None
    cpu, timestamp, event, body = match.groups()
    row = [float(timestamp), int(cpu)]
    if event == 'sched_switch':
        switch = SWITCH.search(body)
        if switch:
            previous, state, after = switch.groups()
            if int(previous)==tid:
                return [*row, 'switch_out', state, int(after)]
            if int(after)==tid:
                return [*row, 'switch_in', int(previous)]
    if event == 'sched_waking':
        return [*row, 'waking', int(body.rsplit('target_cpu=',1)[-1])]
    if event == 'sys_enter_futex':
        operation = re.search(r'\bop:\s*(?:0x)?([0-9a-fA-F]+)',body)
        return [*row, 'futex_enter', operation[1] if operation else None]
    if event == 'sys_exit_futex':
        return [*row, 'futex_exit', body.rsplit('=',1)[-1].strip()]
    return None


def phase_updates(path, cursor):
    try:
        with path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            if cursor[0] != stat.st_ino or stat.st_size < cursor[1]:
                cursor[:] = [stat.st_ino, max(0,stat.st_size-(256 << 10))]
                stream.seek(cursor[1])
                if cursor[1]:
                    cursor[1] += len(stream.readline())
            stream.seek(cursor[1])
            for raw in stream:
                if not raw.endswith(b'\n'):
                    break
                cursor[1] += len(raw)
                try:
                    yield json.loads(raw)
                except ValueError:
                    continue
    except FileNotFoundError:
        return


def append(path, row):
    if path.exists() and path.stat().st_size >= 8 << 20:
        path.replace(path.with_suffix('.jsonl.1'))
    with path.open('a',encoding='utf-8') as stream:
        stream.write(json.dumps(row,ensure_ascii=False)+'\n')


def trace_thread(tid, phases, output):
    instance = TRACE/f'piper-arm-cycle-{os.getpid()}'
    instance.mkdir()
    fd = None
    try:
        (instance/'tracing_on').write_text('0')
        (instance/'trace_clock').write_text('mono')
        (instance/'buffer_size_kb').write_text('64')
        filters = {
            'sched/sched_switch': f'prev_pid == {tid} || next_pid == {tid}',
            'sched/sched_waking': f'pid == {tid}',
            'syscalls/sys_enter_futex': f'common_pid == {tid}',
            'syscalls/sys_exit_futex': f'common_pid == {tid}',
        }
        for event, rule in filters.items():
            directory=instance/'events'/event
            (directory/'filter').write_text(rule)
            (directory/'enable').write_text('1')
        recent=deque(maxlen=16000)
        cursor=[None,0]
        pending=b''
        lost=0
        born=time.monotonic()
        fd=os.open(instance/'trace_pipe',os.O_RDONLY | os.O_NONBLOCK)
        (instance/'tracing_on').write_text('1')
        print(f'ARM scheduling trace attached to TID {tid}',flush=True)
        while not STOP and Path(f'/proc/{tid}').exists():
            while True:
                try:
                    data=os.read(fd,65536)
                except BlockingIOError:
                    break
                if not data:
                    break
                lines=(pending+data).split(b'\n')
                pending=lines.pop()
                for raw in lines:
                    line=raw.decode(errors='replace')
                    if 'EVENTS LOST' in line or 'EVENTS DROPPED' in line:
                        lost+=1
                    else:
                        row=event_row(line,tid)
                        if row is not None:
                            recent.append(row)
            for phase in phase_updates(phases,cursor):
                if (phase.get('tid') != tid or phase.get('event') != 'control_timing_delay'
                        or phase['start_mono'] < born):
                    continue
                interval=[phase['start_mono']-.005,phase['next_start_mono']+.003]
                rows=sorted(row for row in recent if interval[0]<=row[0]<=interval[1])
                append(output,dict(phase=phase,kernel_events=rows,trace_lost=lost))
            time.sleep(.04)
    finally:
        (instance/'tracing_on').write_text('0')
        if fd is not None:
            os.close(fd)
        instance.rmdir()


def main():
    parser=argparse.ArgumentParser()
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--worker',type=Path)
    mode.add_argument('--tid',type=int)
    parser.add_argument('--phase-log',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    args.output.parent.mkdir(parents=True,exist_ok=True)
    if args.tid:
        trace_thread(args.tid,args.phase_log,args.output)
        return
    while not STOP:
        tid=target(args.worker)
        if tid:
            trace_thread(tid,args.phase_log,args.output)
        else:
            time.sleep(.2)


if __name__=='__main__':
    main()
