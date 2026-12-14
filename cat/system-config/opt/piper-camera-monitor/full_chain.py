"""Keep camera diagnostics running locally and align incident evidence to Cat monotonic time."""
from collections import Counter, deque
import gzip
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

from monitor import (camera_ports, usb_hubs, CAT_DATA, LOG_ROOT, TRIGGER, Sources, compact,
                     net_counters, preview_tcp, publish, stamp)

TRACE = Path('/sys/kernel/tracing/instances')
HERE = Path(__file__).resolve().parent
OUT = LOG_ROOT / 'full-chain'
BOOT = Path('/proc/sys/kernel/random/boot_id')
VIDEO_CGROUP = Path('/sys/fs/cgroup/system.slice/piper-cat-video.service/cgroup.procs')
EVENT = re.compile(r'-(\d+)\s+\[\d+\]\s+\S+\s+(\d+\.\d+):\s+(\w+):\s+(.*)')
ENTER = re.compile(r'^(?:NR )?(\d+) \(([^,)]*)')
EXIT = re.compile(r'^(?:NR )?(\d+) = (-?\d+)')
TRACE_WINDOW = re.compile(r'\s(\d+\.\d+):\s+irq_handler_')
ADDRESS = re.compile(r'\b(?:[0-9a-f]{16}|0x[0-9a-f]{12,})\b', re.I)
IO_SYSCALLS = {64:'write', 66:'writev', 68:'pwrite64', 70:'pwritev', 82:'fsync', 83:'fdatasync'}
IRQ_LIMIT = 96000
LAYERS = {
    'usb_uvc_v4l2': ('monitor.py', 'cat', '--log-dir', str(LOG_ROOT/'uvc-history')),
    'usb_controller': ('controller.py',),
    'uvc_worker': ('uvc_worker.py',),
    'jpeg_pipe': ('pipeline.py',),
}
HEALTH = {'usb_uvc_v4l2':'uvc-history', 'usb_controller':'usb-controller',
          'uvc_worker':'uvc-worker', 'jpeg_pipe':'pipeline'}
STOP = False


def stop(*unused):
    global STOP
    STOP = True


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def read_json(path):
    try:
        return json.loads(read(path) or 'null')
    except ValueError:
        return None


def write_json(path, row):
    publish(path, (compact(row) + '\n').encode())


def retain(pattern, cap, age):
    rows = []
    for path in OUT.glob(pattern):
        try:
            st = path.stat()
            rows.append((st.st_mtime, st.st_size, path))
        except FileNotFoundError:
            continue
    used = sum(row[1] for row in rows)
    cutoff = time.time() - age
    for modified, size, path in sorted(rows):
        if modified < cutoff or used > cap:
            path.unlink(missing_ok=True)
            used -= size


def irq_numbers():
    result = {}
    for line in (read('/proc/interrupts') or '').splitlines():
        num, _, details = line.partition(':')
        if num.strip().isdigit() and re.search(r'\b(xhci-hcd|dwc3|dwc2)\b', details):
            fields = details.split()
            result[int(num)] = {'name':fields[-1],
                                'counts':[int(x) for x in fields if x.isdecimal()][:os.cpu_count()]}
    return result


def set_event(root, name, condition=None):
    event = root/'events'/name
    if not (event/'enable').exists():
        return False
    if condition is not None:
        (event/'filter').write_text(condition)
    (event/'enable').write_text('1')
    return True


def instance(tag, buffer_kb):
    root = TRACE/f'piper-chain-{tag}-{os.getpid()}'
    root.mkdir()
    try:
        (root/'tracing_on').write_text('0')
        (root/'trace_clock').write_text('mono')
        (root/'buffer_size_kb').write_text(str(buffer_kb))
    except BaseException:
        root.rmdir()
        raise
    return root


def recording_fds():
    found = {}
    bases = ('', 'systemd', 'unified')
    relative = VIDEO_CGROUP.relative_to('/sys/fs/cgroup')
    procs = next((p for base in bases if (p := read(Path('/sys/fs/cgroup')/base/relative))), '')
    prefix = str(CAT_DATA.resolve()) + '/'
    for pid in procs.split():
        root = Path('/proc')/pid
        try:
            files = {}
            for fd in (root/'fd').iterdir():
                try:
                    path = os.readlink(fd)
                    if path.startswith(prefix) and path.endswith('.partial.hdf5'):
                        files[int(fd.name)] = path.removeprefix(prefix)
                except (OSError, ValueError):
                    continue
            if files:
                for task in (root/'task').iterdir():
                    found[int(task.name)] = files
        except OSError:
            continue
    return found


def block_filter():
    st_dev = CAT_DATA.stat().st_dev
    major, minor = os.major(st_dev), os.minor(st_dev)
    block = (Path('/sys/dev/block')/f'{major}:{minor}').resolve()
    keys = {(major << 20) | minor}
    if (block/'partition').exists():
        parent = read(block.parent/'dev')
        if parent:
            major, minor = map(int, parent.split(':'))
            keys.add((major << 20) | minor)
    return ' || '.join(f'dev == {key}' for key in sorted(keys))


def counters(path, keys):
    return {key:read(Path(path)/key) for key in keys}


def sample(now, targets):
    usb = {}
    ports = camera_ports().values()
    for name in (*usb_hubs(ports), *ports):
        path = Path('/sys/bus/usb/devices')/name
        usb[name] = counters(path, ('speed','devnum','power/runtime_status','power/usb3_hardware_lpm_u1',
                                    'power/usb3_hardware_lpm_u2'))
    stats = {}
    for driver in ('uvcvideo', 'piper_uvc'):
        for path in (Path('/sys/kernel/debug/usb') / driver).glob('*-*-4/stats'):
            stats[path.parent.name] = read(path)
    net = {dev:net_counters(dev) for dev in ('usb0','eth0','eth1')}
    preview = preview_tcp('sport')
    files = {}
    for name in {v for fd in targets.values() for v in fd.values()}:
        try:
            files[name] = (CAT_DATA/name).stat().st_size
        except OSError:
            pass
    pressure = {key:read(f'/proc/pressure/{key}') for key in ('cpu','io','memory')}
    disk = [line.split()[2:] for line in (read('/proc/diskstats') or '').splitlines()
            if len(line.split()) > 3 and re.match(r'^(mmcblk|sd[a-z]|nvme)',line.split()[2])]
    return dict(mono=now,usb=usb,uvc=stats,network=net,preview=preview,
                recording_files=files,interrupts=irq_numbers(),pressure=pressure,diskstats=disk)


class Chain:
    def __init__(self, io, irq):
        self.io, self.irq = io, irq
        self.boot = read(BOOT)
        self.born = time.monotonic()
        self.processes = {}
        self.restarts = Counter()
        self.retry = {}
        self.targets = {}
        self.inflight = {}
        self.rows = deque(maxlen=32000)
        self.samples = deque(maxlen=40)
        self.summary = Counter()
        self.peak_us = {}
        self.loss = 0
        self.mark = 0
        self.alert = None
        self.incidents = 0
        self.io_enabled = [name for name in ('block/block_rq_issue','block/block_rq_complete','block/block_rq_error')
                           if set_event(io,name,block_filter())]
        self.interrupts = irq_numbers()
        if self.interrupts:
            rule = ' || '.join(f'irq == {i}' for i in self.interrupts)
            self.irq_enabled = [name for name in ('irq/irq_handler_entry','irq/irq_handler_exit')
                                if set_event(irq,name,rule)]
        else:
            self.irq_enabled = []
        for root in (io,irq):
            (root/'tracing_on').write_text('1')

    def supervise(self, now):
        for stage,args in LAYERS.items():
            child = self.processes.get(stage)
            if child and child.poll() is None:
                continue
            if now < self.retry.get(stage,0):
                continue
            if child:
                self.restarts[stage] += 1
                print(f'{stage} exited ({child.returncode}); starting it again',flush=True)
            self.processes[stage] = subprocess.Popen([sys.executable,'-u',str(HERE/args[0]),*args[1:]],
                                                      stdin=subprocess.DEVNULL)
            self.retry[stage] = now + 15

    def bind_disk(self):
        current = recording_fds()
        if current == self.targets:
            return
        self.targets = current
        self.inflight.clear()
        calls = ' || '.join(f'id == {i}' for i in IO_SYSCALLS)
        tids = ' || '.join(f'common_pid == {i}' for i in sorted(current)) or 'common_pid == -1'
        for name in ('sys_enter','sys_exit'):
            if set_event(self.io,'raw_syscalls/'+name,f'({calls}) && ({tids})'):
                (self.io/'events/raw_syscalls'/name/'enable').write_text('1' if current else '0')

    def consume(self, line):
        if 'EVENTS LOST' in line or 'EVENTS DROPPED' in line:
            self.loss += 1
            return
        matched = EVENT.search(line)
        if not matched:
            return
        tid, when, event, body = matched.groups()
        tid, when = int(tid), float(when)
        if event.startswith('block_rq_'):
            self.rows.append((when,event,body))
            self.summary[event] += 1
        elif event == 'sys_enter':
            parsed = ENTER.match(body)
            if parsed:
                try:
                    call,fd = int(parsed[1]),int(parsed[2],16)
                except ValueError:
                    return
                file = self.targets.get(tid,{}).get(fd)
                if file and call in IO_SYSCALLS:
                    self.inflight[tid] = (call,when,file)
        elif event == 'sys_exit':
            entered = self.inflight.pop(tid,None)
            parsed = EXIT.match(body)
            if not entered or not parsed or int(parsed[1]) != entered[0] or when < entered[1]:
                return
            call, began, file = entered
            kind, ret = IO_SYSCALLS[call],int(parsed[2])
            elapsed = round((when-began)*1e6)
            self.summary[kind] += 1
            if ret < 0:
                self.summary[kind+'_error'] += 1
            self.peak_us[kind] = max(elapsed,self.peak_us.get(kind,0))
            # Keep syncs, errors and waits; normal writes still count in summaries.
            if call in (82,83) or elapsed >= 1000 or ret < 0:
                self.rows.append((when,kind,[began,elapsed,ret,tid,file]))

    def incident(self, now):
        mark = read_json(TRIGGER)
        if mark and self.mark < mark['detected_mono'] and mark['detected_mono'] >= self.born:
            self.mark = mark['detected_mono']
            self.alert = mark
        if not self.alert or now - self.alert['detected_mono'] < 1.25:
            return
        alert,self.alert = self.alert,None
        point = alert.get('event_mono',alert['detected_mono'])
        lines = deque(maxlen=IRQ_LIMIT)
        count = 0
        (self.irq/'tracing_on').write_text('0')
        try:
            for line in (self.irq/'trace').read_text().splitlines():
                match = TRACE_WINDOW.search(line)
                if match and point-2 <= float(match[1]) <= point+1.25:
                    lines.append(ADDRESS.sub('<address>',line))
                    count += 1
        finally:
            (self.irq/'tracing_on').write_text('1')
        coverage = [float(TRACE_WINDOW.search(line)[1]) for line in (lines[0],lines[-1])] if lines else None
        output = dict(schema=2,boot_id=self.boot,trigger=alert,event_mono=point,irq=list(lines),
                      irq_seen=count,irq_truncated=count>IRQ_LIMIT,irq_coverage_mono=coverage,io_trace_loss=self.loss,
                      disk=[r for r in self.rows if point-3<=r[0]<=point+1.25],
                      system=[r for r in self.samples if point-8<=r['mono']<=point+1.25],
                      correlation_dirs=list(HEALTH.values()))
        path = OUT/f'chain-{stamp()}.json.gz'
        publish(path,gzip.compress(compact(output).encode(),compresslevel=1))
        self.incidents += 1
        retain('chain-*.json.gz',64<<20,7*86400)

    def health(self, now):
        layers = {}
        for stage,child in self.processes.items():
            item = read_json(LOG_ROOT/HEALTH[stage]/'health.json') or {}
            remote_mono = item.get('cat_mono',item.get('mono',-1))
            layers[stage] = {'pid':child.pid,'running':child.poll() is None,
                'fresh':isinstance(remote_mono,(int,float)) and self.born<=remote_mono<=now+2 and now-remote_mono<20,
                'restarts':self.restarts[stage],'health_file':str(LOG_ROOT/HEALTH[stage]/'health.json')}
        details = dict(boot_id=self.boot,mono=now,utc=stamp(),layers=layers,io_events=self.io_enabled,
                       irq_events=self.irq_enabled,io_counts=dict(self.summary),slowest_us=self.peak_us,
                       io_trace_loss=self.loss,incidents=self.incidents,sample=self.samples[-1] if self.samples else {})
        write_json(OUT/'health.json',details)
        publish(OUT/f'summary-{stamp()}.json.gz',gzip.compress(compact(details).encode(),compresslevel=1))
        # A coarse rolling system history alongside the event-triggered reports.
        retain('summary-*.json.gz',16<<20,86400)

    def close(self):
        for child in self.processes.values():
            if child.poll() is None:
                child.terminate()
        for child in self.processes.values():
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def main():
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    OUT.mkdir(parents=True,exist_ok=True,mode=0o700)
    roots = []
    fd = None
    chain = None
    sources = Sources()
    try:
        roots.append(instance('disk',512))
        roots.append(instance('irq',4096))
        chain = Chain(*roots)
        fd = os.open(roots[0]/'trace_pipe',os.O_RDONLY|os.O_NONBLOCK)
        sources.add('io',fd)
        bind_at = sample_at = health_at = 0
        while not STOP:
            now = time.monotonic()
            if now >= bind_at:
                chain.supervise(now)
                chain.bind_disk()
                bind_at = now + 1
            for name,chunk in sources.chunks():
                for line in sources.lines(name,chunk):
                    chain.consume(line)
            now = time.monotonic()
            if now >= sample_at:
                chain.samples.append(sample(now,chain.targets))
                sample_at = now + 1
            chain.incident(now)
            if now >= health_at:
                chain.health(now)
                health_at = now + 10
    finally:
        if chain:
            chain.close()
        sources.close()
        if fd is not None:
            os.close(fd)
        for root in reversed(roots):
            (root/'tracing_on').write_text('0')
            root.rmdir()


if __name__ == '__main__':
    main()
