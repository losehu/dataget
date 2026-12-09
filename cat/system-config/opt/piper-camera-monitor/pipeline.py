"""Passively time the existing JPEG capture pipeline through kernel tracepoints."""
from collections import Counter
import gzip
import os
from pathlib import Path
import re
import signal
import time

from monitor import camera_minors, Sources, compact, publish, stamp


CGROUP_ROOT = Path('/sys/fs/cgroup')
CGROUP_PROCESSES = Path('system.slice/piper-cat-video.service/cgroup.procs')
HELPER = '/home/cat/piper_wired_node/v4l2_capture'
DIRECTORY = Path('/var/log/piper-camera-monitor/pipeline')
EVENT = re.compile(r'-(\d+)\s+\[\d+\]\s+\S+\s+(\d+\.\d+):\s+(\w+):\s+(.*)')
FIELD = re.compile(r'\b(minor|sequence|timestamp|bytesused) = (\d+)')
SYSCALL = re.compile(r'NR \d+ \(([^)]*)\)')
SWITCH = re.compile(r'\bprev_pid=(\d+) .*\bprev_state=(\S+) ==>.*\bnext_pid=(\d+)')
FIELDS = ['camera', 'sequence', 'capture_mono', 'dq_mono', 'qbuf_mono', 'header_write_mono',
          'payload_write_start_mono', 'payload_write_end_mono', 'jpeg_bytes', 'pre_write_off_cpu_us', 'writer_pid']
READ_FIELDS = ['time_mono', 'camera', 'returned_bytes', 'reader_tid']
OFF_CPU_FIELDS = ['start_mono', 'end_mono', 'camera', 'reader_tid', 'scheduler_state']
WINDOW = 30
KEEP = 3600
MAX_BYTES = 32 << 20
STOP = False


def stop(*unused):
    global STOP
    STOP = True


def proc_text(path, split=None):
    try:
        text = path.read_text(errors='replace')
        return text.split(split) if split else text.split()
    except OSError:
        return []


def pipe_links(pid):
    found = {}
    try:
        for p in (Path('/proc') / str(pid) / 'fd').iterdir():
            try:
                value = os.readlink(p)
            except OSError:
                continue
            if value.startswith('pipe:['):
                found[value] = int(p.name)
    except OSError:
        pass
    return found


def discover(previous):
    writers, pipes = {}, {}
    minors = camera_minors()
    candidates = (CGROUP_ROOT / layer / CGROUP_PROCESSES for layer in ('', 'systemd', 'unified'))
    processes = next((rows for path in candidates if (rows := proc_text(path))), [])
    for pid in map(int, processes):
        folder = Path('/proc') / str(pid)
        args = proc_text(folder/'cmdline', '\0')
        if len(args) < 2 or args[0] != HELPER:
            continue
        device = re.fullmatch(r'/dev/video(\d+)', args[1])
        if not device or int(device[1]) not in minors:
            continue
        camera = minors[int(device[1])]
        try:
            stat = (folder/'stat').read_text().rsplit(')', 1)[1].split()
            parent = int(stat[1])
            pipe = os.readlink(folder/'fd/1')
        except (OSError, IndexError, ValueError):
            continue
        writers[pid] = camera
        parent_fd = pipe_links(parent).get(pipe)
        if parent_fd is not None:
            pipes[(parent, parent_fd)] = (camera, pipe)

    readers = {}
    for (parent, fd), identify in pipes.items():
        old = next((tid for tid, details in previous.items() if details == (parent, fd, *identify)), None)
        tasks = Path('/proc') / str(parent) / 'task'
        if old and (tasks/str(old)).is_dir():
            readers[old] = (parent, fd, *identify)
            continue
        for syscall in tasks.glob('*/syscall'):
            values = proc_text(syscall)
            if len(values) > 1 and values[0] == '63' and int(values[1], 16) == fd:
                readers[int(syscall.parent.name)] = (parent, fd, *identify)
                break
    return writers, readers


def predicate(field, ids):
    return '(' + ' || '.join(f'{field} == {n}' for n in sorted(ids) or [-1]) + ')'


def update_filters(root, writers, readers):
    writer = predicate('common_pid', writers)
    reader = predicate('common_pid', readers)
    observed = set(writers) | set(readers)
    config = {
        'v4l2/v4l2_dqbuf': writer,
        'v4l2/v4l2_qbuf': writer,
        'raw_syscalls/sys_enter': f'id == 64 && {writer}',
        'raw_syscalls/sys_exit': f'(id == 64 && {writer}) || (id == 63 && ret > 1 && {reader})',
        'sched/sched_switch': f'{predicate("prev_pid", observed)} || {predicate("next_pid", observed)}',
    }
    for path, rule in config.items():
        event = root/'events'/path
        (event/'filter').write_text(rule)
        (event/'enable').write_text('1' if observed else '0')


class Pipeline:
    def __init__(self):
        self.writers = {}
        self.readers = {}
        self.in_frame = {}
        self.in_write = {}
        self.off_cpu = {}
        self.rows = []
        self.read_returns = []
        self.reader_off_cpu = []
        self.total = Counter()
        self.reads = Counter()
        self.trace_loss = 0
        self.saved = 0
        self.started = time.monotonic()

    def rebind(self, writers, readers):
        missing = set(self.writers) - set(writers)
        for pid in missing:
            self.finish_frame(pid)
            self.in_write.pop(pid, None)
        for pid in set(self.off_cpu) - (set(writers) | set(readers)):
            self.off_cpu.pop(pid, None)
        self.writers, self.readers = writers, readers

    def finish_frame(self, pid):
        frame = self.in_frame.pop(pid, None)
        if frame and frame['begin'] and frame['end'] and frame['bytes']:
            self.rows.append([frame['camera'],frame['sequence'],frame['capture'],frame['dq'],frame['qbuf'],
                              frame['header'],frame['begin'],frame['end'],frame['bytes'],
                              round(frame['offcpu']*1e6),pid])
            self.total[frame['camera']] += 1

    def switch(self, now, body):
        switch = SWITCH.search(body)
        if not switch:
            return
        away, state, back = int(switch[1]), switch[2], int(switch[3])
        if away in self.writers or away in self.readers:
            self.off_cpu[away] = now, state
        before = self.off_cpu.pop(back, None)
        if not before or now <= before[0]:
            return
        frame = self.in_frame.get(back)
        if frame and frame['qbuf'] and not frame['header']:
            frame['offcpu'] += now-max(before[0], frame['qbuf'])
        if back in self.readers and before[1].startswith(('R','D')) and now-before[0] >= .003:
            self.reader_off_cpu.append([before[0],now,self.readers[back][2],back,before[1]])

    def consume(self, line):
        if 'LOST ' in line:
            self.trace_loss += 1
        hit = EVENT.search(line)
        if not hit:
            return
        pid, now, event, body = int(hit[1]), float(hit[2]), hit[3], hit[4]
        if event == 'sched_switch':
            self.switch(now, body)
            return
        if event == 'v4l2_dqbuf':
            if pid in self.writers:
                self.finish_frame(pid)
                f = {name:int(value) for name,value in FIELD.findall(body)}
                if f.get('bytesused',0) and not re.search(r'\bERROR\b', body):
                    self.in_frame[pid] = dict(camera=self.writers[pid],sequence=f['sequence'],
                        capture=f['timestamp']/1e9,dq=now,qbuf=None,header=None,begin=None,end=None,bytes=0,offcpu=0.)
            return
        frame = self.in_frame.get(pid)
        if event == 'v4l2_qbuf' and frame:
            frame['qbuf'] = now
        elif event == 'sys_enter' and pid in self.writers:
            args = SYSCALL.search(body)
            if not args:
                return
            arguments = args[1].split(', ')
            fd, count = int(arguments[0],16),int(arguments[2],16)
            payload = bool(frame and fd == 1 and frame['header'])
            if frame and frame['qbuf'] and fd == 1:
                if not frame['header'] and count < 128:
                    frame['header'] = now
                elif payload and not frame['begin']:
                    frame['begin'] = now
            self.in_write[pid] = payload, frame
        elif event == 'sys_exit':
            if pid in self.writers and body.startswith('NR 64 = '):
                pending = self.in_write.pop(pid, None)
                written = int(body[8:])
                if pending and pending[0] and pending[1] is frame and written > 0:
                    frame['bytes'] += written
                    frame['end'] = now
            elif pid in self.readers and body.startswith('NR 63 = '):
                camera = self.readers[pid][2]
                self.read_returns.append([now,camera,int(body[8:]),pid])
                self.reads[camera] += 1

    def publish(self, *, closing=False):
        now = time.monotonic()
        if not closing and now-self.started < WINDOW:
            return
        if self.rows or self.read_returns:
            data = dict(schema=1,start_mono=self.started,end_mono=now, fields=FIELDS,
                        reader_fields=READ_FIELDS, reader_off_cpu_fields=OFF_CPU_FIELDS,
                        frames=self.rows,bulk_reader_returns=self.read_returns,reader_off_cpu=self.reader_off_cpu,
                        trace_loss=self.trace_loss)
            path = DIRECTORY/f'pipeline-{stamp()}.json.gz'
            publish(path,gzip.compress(compact(data).encode(), compresslevel=2))
            self.saved += 1
            files = [(f.stat().st_mtime,f.stat().st_size,f) for f in DIRECTORY.glob('pipeline-*.json.gz')]
            total = sum(x[1] for x in files)
            for old,size,item in sorted(files):
                if time.time()-old > KEEP or total > MAX_BYTES:
                    item.unlink()
                    total -= size
        self.rows.clear()
        self.read_returns.clear()
        self.reader_off_cpu.clear()
        self.started = now

    def status(self):
        path = DIRECTORY/'health.json'
        publish(path,compact(dict(mono=time.monotonic(),writers=self.writers,
                                 readers={i:x[2] for i,x in self.readers.items()},frames=self.total,
                                 bulk_reader_returns=self.reads,trace_loss=self.trace_loss,archives=self.saved)).encode())


def main():
    if os.uname().machine != 'aarch64':
        raise RuntimeError('Pipeline trace expects AArch64 syscall numbering')
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    root = Path('/sys/kernel/tracing/instances')/f'piper-pipeline-{os.getpid()}'
    sources = Sources()
    pipeline = Pipeline()
    fd = None
    try:
        root.mkdir()
        (root/'tracing_on').write_text('0')
        (root/'trace_clock').write_text('mono')
        (root/'buffer_size_kb').write_text('256')
        (root/'tracing_on').write_text('1')
        fd = os.open(root/'trace_pipe', os.O_RDONLY|os.O_NONBLOCK)
        sources.add('trace', fd)
        scan_at = health_at = 0.
        while not STOP:
            now = time.monotonic()
            if now >= scan_at:
                writers, readers = discover(pipeline.readers)
                if writers != pipeline.writers or readers != pipeline.readers:
                    update_filters(root,writers,readers)
                    pipeline.rebind(writers,readers)
                scan_at = now + (.2 if len(readers)<len(writers) else 2)
            for key, chunk in sources.chunks():
                if chunk:
                    for line in sources.lines(key,chunk):
                        pipeline.consume(line)
            pipeline.publish()
            if now >= health_at:
                pipeline.status()
                health_at = now + 5
    finally:
        try:
            pipeline.publish(closing=True)
        finally:
            sources.close()
            if fd is not None:
                os.close(fd)
            if root.exists():
                (root/'tracing_on').write_text('0')
                root.rmdir()


if __name__ == '__main__':
    main()
