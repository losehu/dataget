"""Record slow ARM control cycles without performing file I/O on the control thread."""
from collections import deque
from hashlib import blake2s
import json
import os
from pathlib import Path
import resource
import threading
import time


_active = threading.local()
RT_REGISTRY = '/dev/shm/piper-rt-threads'


def request_realtime(role):
    """Ask piper-arm-rt (root, systemd) to make the calling thread SCHED_FIFO.

    role 'control' -> priority 20, 'ack' -> 19, both with reset-on-fork so threads they
    start stay SCHED_OTHER.  Linux wakes RT waiters first when the GIL is released;
    without it, at recording start the UI thread, the preview receiver and these two
    shared the GIL in 0.1 ms turns and one 2 ms control step took 9 ms (16 ms cycle).
    The thread is registered by its native id: thread names are inherited by children.
    """
    try:
        os.makedirs(RT_REGISTRY, exist_ok=True)
        path = os.path.join(RT_REGISTRY, str(threading.get_native_id()))
        with open(path, 'w') as f:
            f.write('%d %s\n' % (os.getpid(), role))
    except OSError:
        pass


def current_cycle():
    return getattr(_active, 'cycle', None)


class Cycle:
    def __init__(self, started, episode):
        self.started = started
        self.episode = episode
        self.points = []
        self.requests = []
        self.next_deadline = None
        self.mark('cycle_start')

    def mark(self, stage):
        usage = resource.getrusage(resource.RUSAGE_THREAD)
        self.points.append((stage, time.monotonic_ns(), time.thread_time_ns(),
                            usage.ru_nvcsw, usage.ru_nivcsw))

    def request(self, identifier):
        exchange = {'request': identifier}
        self.requests.append(exchange)
        return exchange

    def report(self):
        phases = []
        for before, after in zip(self.points, self.points[1:]):
            stage, wall, cpu, voluntary, involuntary = after
            phases.append(dict(stage=stage, end_mono_ns=wall, wall_ms=(wall-before[1])/1e6,
                               thread_cpu_ms=(cpu-before[2])/1e6,
                               voluntary_switches=voluntary-before[3],
                               involuntary_switches=involuntary-before[4]))
        exchanges = [dict(x, request=blake2s(bytes.fromhex(x['request']), digest_size=8).hexdigest())
                     for x in self.requests]
        return dict(start_mono=self.started, episode=self.episode, next_deadline=self.next_deadline,
                    phases=phases, exchanges=exchanges)


class ControlTiming:
    def __init__(self, frequency, path=None):
        self.limit = 1.8 / frequency
        self.path = Path(path) if path is not None else Path(__file__).parent/'logs/control-timing.jsonl'
        self.tid = threading.get_native_id()
        self.pending = deque(maxlen=128)
        self.cycle = None
        self.stopped = threading.Event()
        self.writer = threading.Thread(target=self.write, name='PiPER-control-timing-log', daemon=True)
        self.writer.start()

    def begin(self, now, episode):
        previous = self.cycle
        if previous is not None and now-previous.started > self.limit:
            previous.mark('wait_for_next_tick')
            self.pending.append(('control_timing_delay', previous, now, None))
        self.cycle = Cycle(now, episode)
        _active.cycle = self.cycle
        return self.cycle

    def close(self, reason=None):
        if self.cycle is not None and reason:
            self.pending.append(('control_timing_end', self.cycle, time.monotonic(), str(reason)))
        _active.cycle = None
        self.stopped.set()
        self.writer.join(.3)

    def write(self):
        try:
            worker = self.path.with_suffix('.worker.json')
            temporary = worker.with_suffix(f'.{self.tid}.tmp')
            temporary.write_text(json.dumps(dict(pid=os.getpid(),tid=self.tid)),encoding='utf-8')
            temporary.replace(worker)
            while not self.stopped.is_set() or self.pending:
                if not self.pending:
                    self.stopped.wait(.2)
                    continue
                if self.path.exists() and self.path.stat().st_size >= 8 << 20:
                    self.path.replace(self.path.with_suffix('.jsonl.1'))
                with self.path.open('a', encoding='utf-8') as stream:
                    while self.pending:
                        try:
                            event, cycle, next_start, reason = self.pending.popleft()
                        except IndexError:
                            break
                        report = cycle.report()
                        report.update(event=event, tid=self.tid, next_start_mono=next_start,
                                      interval_ms=(next_start-cycle.started)*1000,
                                      limit_ms=self.limit*1000, reason=reason)
                        stream.write(json.dumps(report, ensure_ascii=False)+'\n')
        except (OSError, ValueError) as error:
            print('ARM control timing log: '+str(error), flush=True)
