"""Archive UVC worker timing and retain the samples around source-frame gaps."""
from collections import deque
import gzip
import json
from pathlib import Path
import signal
import time

from monitor import Sources, compact, publish, stamp

ROOT = Path('/var/log/piper-camera-monitor')
DIRECTORY = ROOT/'uvc-worker'
CHILD = Path(__file__).with_name('uvc-work')
STOP = False


def stop(*unused):
    global STOP
    STOP = True


def write(prefix, data, max_bytes, max_age):
    publish(DIRECTORY/f'{prefix}-{stamp()}.json.gz', gzip.compress(compact(data).encode(), compresslevel=1))
    files = []
    for p in DIRECTORY.glob(f'{prefix}-*.json.gz'):
        s = p.stat()
        files.append((s.st_mtime,s.st_size,p))
    total = sum(size for _,size,_ in files)
    cutoff = time.time()-max_age
    for modified,size,p in sorted(files):
        if modified<cutoff or total>max_bytes:
            p.unlink()
            total -= size


class WorkerHistory:
    def __init__(self):
        self.started = time.monotonic()
        self.cursor = time.time_ns()
        self.rows = []
        self.recent = deque(maxlen=12000)
        self.summary = None
        self.delays = 0
        self.incidents = 0

    def add(self, line):
        row = json.loads(line)
        self.recent.append(row)
        self.rows.append(row)
        if row['kind']=='summary':
            self.summary = row
        else:
            self.delays += 1

    def save_incidents(self, now):
        for p in sorted((ROOT/'uvc-history').glob('incident-*.json.gz')):
            try:
                written = p.stat().st_mtime_ns
                if written<=self.cursor:
                    continue
                with gzip.open(p,'rt') as stream:
                    facts = json.load(stream)
            except FileNotFoundError:
                continue
            if now-facts['cat_mono']<2:
                break
            self.cursor = written
            gaps = [x for x in facts['triggers'] if x['kind']=='v4l2_frame_gap']
            if not gaps:
                continue
            point = min(x['event_mono'] for x in gaps)
            if point<self.started:
                continue
            rows = [r for r in self.recent if point-.35<=r['mono_ns']/1e9<=point+.35]
            write('incident',dict(schema=1,event_mono=point,source=p.name,
                                  rows=rows,summary=self.summary,coverage_start_mono=self.started),
                  16<<20,7*86400)
            self.incidents += 1

    def flush(self, now, child):
        if self.rows:
            write('worker',dict(schema=1,rows=self.rows),32<<20,3600)
            self.rows.clear()
        publish(DIRECTORY/'health.json',compact(dict(mono=now,started=self.started,child=child,
            summary=self.summary,delays=self.delays,incidents=self.incidents)).encode())


def main():
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    DIRECTORY.mkdir(parents=True,exist_ok=True,mode=0o700)
    h = WorkerHistory()
    source = Sources()
    try:
        source.start('worker',[str(CHILD)])
        worker = source.children['worker']
        flush_at = scan_at = time.monotonic()
        while not STOP:
            for key, data in source.chunks():
                if not data and not STOP:
                    raise RuntimeError(f'UVC worker sampler exited with {worker.poll()}')
                for line in source.lines(key,data):
                    h.add(line)
            now = time.monotonic()
            if now>=scan_at:
                h.save_incidents(now)
                scan_at = now+2
            if now>=flush_at or len(h.rows)>=2400:
                h.flush(now,worker.pid)
                flush_at = now+5
    finally:
        source.close()
        h.flush(time.monotonic(),None)


if __name__=='__main__':
    main()
