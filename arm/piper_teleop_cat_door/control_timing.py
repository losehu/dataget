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
CPU_ROOT = Path('/sys/devices/system/cpu')
BUSY_IRQ_SHARE = .01            # 占最忙设备中断 1% 以上就算"中断核"
BUSY_IRQ_FLOOR = 10000


def _cpu_max_freqs():
    freqs = {}
    try:
        paths = list(CPU_ROOT.glob('cpu[0-9]*/cpufreq/cpuinfo_max_freq'))
    except OSError:
        return freqs
    for path in paths:
        try:
            freqs[int(path.parts[-3][3:])] = int(path.read_text())
        except (OSError, ValueError, IndexError):
            pass
    return freqs


def _performance_cpus(freqs):
    """大小核按最大频率断层切分；频率一致（非混合架构）就是全部。

    固定比例阈值在这里不管用：Arrow Lake 的 P 核是 6.8–6.9 GHz、E 核 6.5 GHz，
    只差 6%，按"距最高频 5%"会把 P 核自己切掉一半。断层最大处才是真正的分界。
    """
    distinct = sorted(set(freqs.values()))
    if len(distinct) < 2:
        return set(freqs)
    cut = max((high - low, high) for low, high in zip(distinct, distinct[1:]))[1]
    return {cpu for cpu, freq in freqs.items() if freq >= cut}


def _interrupt_cpus(text):
    """每个设备中断实际落在哪个 CPU 上（只算占比大的那些）。

    只看编号中断：LOC/CAL/TLB 这些是每核都有的内核计数器，不是设备中断。
    """
    hot = []
    for line in text.splitlines()[1:]:
        label, _, rest = line.partition(':')
        if not label.strip().isdigit():
            continue
        counts = []
        for field in rest.split():
            if not field.isdigit():
                break               # 计数之后是芯片名/设备名，到此为止
            counts.append(int(field))
        if counts:
            hot.append((sum(counts), counts.index(max(counts))))
    if not hot:
        return set()
    limit = max(max(total for total, _ in hot) * BUSY_IRQ_SHARE, BUSY_IRQ_FLOOR)
    return {cpu for total, cpu in hot if total >= limit}


def _read_interrupts():
    try:
        return Path('/proc/interrupts').read_text()
    except OSError:
        return ''


def realtime_cpus():
    """控制线程该待的核：性能核里没被设备中断占住的那些。None = 不动亲和。

    两个原因，缺一不可：
      * 内核是 PREEMPT_DYNAMIC 不是 PREEMPT_RT，**软中断能压住 SCHED_FIFO**。
        ARM 上 xhci（到 LubanCat 的 USB 链路）的中断全钉在一个核上，归档全速搬运时
        那个核的 softirq 很重，控制线程漂上去就会被压住几十毫秒。
      * 不设亲和时控制线程多数时间落在 E 核上（实测 20 次采样 14 次在 cpu19）。
    环境变量 PIPER_RT_CPUS（如 "2,3,4"）可覆盖，留空字符串则完全不设亲和。
    """
    override = os.environ.get('PIPER_RT_CPUS')
    if override is not None:
        try:
            chosen = {int(x) for x in override.replace(',', ' ').split()}
        except ValueError:
            return None
        return chosen or None
    freqs = _cpu_max_freqs()
    if not freqs:
        return None
    return _performance_cpus(freqs) - _interrupt_cpus(_read_interrupts()) or None


def request_realtime(role):
    """Ask piper-arm-rt (root, systemd) to make the calling thread SCHED_FIFO.

    role 'control' -> priority 20, 'ack' -> 19, both with reset-on-fork so threads they
    start stay SCHED_OTHER.  Linux wakes RT waiters first when the GIL is released;
    without it, at recording start the UI thread, the preview receiver and these two
    shared the GIL in 0.1 ms turns and one 2 ms control step took 9 ms (16 ms cycle).
    The thread is registered by its native id: thread names are inherited by children.

    Also keeps this thread off the interrupt core and off the E-cores (see realtime_cpus).
    Shrinking your own affinity needs no privilege, so it does not depend on piper-arm-rt.
    """
    try:
        os.makedirs(RT_REGISTRY, exist_ok=True)
        path = os.path.join(RT_REGISTRY, str(threading.get_native_id()))
        with open(path, 'w') as f:
            f.write('%d %s\n' % (os.getpid(), role))   # 格式是 piper-arm-rt 约定的，别改
    except OSError:
        pass
    try:
        cpus = realtime_cpus()
        if cpus:
            os.sched_setaffinity(0, cpus)              # 0 = 调用线程
    except (OSError, ValueError, AttributeError):
        pass                                           # 设不上就维持原样，绝不因此停机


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
        registered = False
        retry = .2
        while not self.stopped.is_set() or self.pending:
            event_data = None
            try:
                if not registered:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    worker = self.path.with_suffix('.worker.json')
                    temporary = worker.with_suffix(f'.{self.tid}.tmp')
                    temporary.write_text(json.dumps(dict(pid=os.getpid(), tid=self.tid)), encoding='utf-8')
                    temporary.replace(worker)
                    registered = True
                if not self.pending:
                    self.stopped.wait(.2)
                    continue
                if self.path.exists() and self.path.stat().st_size >= 8 << 20:
                    self.path.replace(self.path.with_suffix('.jsonl.1'))
                # Keep the event queued until close succeeds. The producer may
                # evict it if the bounded buffer fills during a disk outage.
                event_data = self.pending[0]
                event, cycle, next_start, reason = event_data
                report = cycle.report()
                report.update(event=event, tid=self.tid, next_start_mono=next_start,
                              interval_ms=(next_start-cycle.started)*1000,
                              limit_ms=self.limit*1000, reason=reason)
                with self.path.open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(report, ensure_ascii=False)+'\n')
                if self.pending and self.pending[0] is event_data:
                    self.pending.popleft()
                retry = .2
            except ValueError as error:
                # A malformed diagnostic event must not block later entries.
                if self.pending and self.pending[0] is event_data:
                    self.pending.popleft()
                print('ARM invalid timing event: '+str(error), flush=True)
            except OSError as error:
                if self.stopped.is_set():
                    return
                registered = False
                print('ARM control timing log: '+str(error), flush=True)
                self.stopped.wait(retry)
                retry = min(5., retry * 2)
