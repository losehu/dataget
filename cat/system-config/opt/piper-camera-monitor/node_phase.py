"""Trace scheduling and syscall boundaries of the running Cat control process."""
from collections import Counter, deque
import argparse
import gzip
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

from monitor import Sources, compact, publish, stamp
from control_wire import BOOT_ID, retain

ROOT = Path('/var/log/piper-camera-monitor')
OUTPUT = ROOT/'control-phases'
TRACE = Path('/sys/kernel/tracing')
LINE = re.compile(r'\[(\d+)\]\s+\S+\s+(\d+\.\d+):\s+(\w+):\s+(.*)')
ENTER = re.compile(r'(?:NR )?(\d+) \(([^)]*)\)')
EXIT = re.compile(r'(?:NR )?(\d+) = (-?\d+)')
SWITCH = re.compile(r'prev_comm=(.*?) prev_pid=(\d+) .*?prev_state=(\S+) ==> next_comm=(.*?) next_pid=(\d+)')
WAKE = re.compile(r'pid=(\d+).*?target_cpu=(\d+)')
SYSCALL_NUMBERS = {
    'aarch64': 212,
    'x86_64': 47,
}
STOP = False


def stop(*unused):
    global STOP
    STOP = True


def binding(port):
    pid = int(subprocess.check_output(
        ['systemctl','show','-p','MainPID','--value','piper-cat-node.service'],timeout=2))
    if not pid:
        return 0, None
    process = Path('/proc')/str(pid)
    rows = (process/'net/udp').read_text().splitlines()[1:]
    inodes = {row[9] for line in rows if len(row:=line.split())>=10 and
              int(row[1].split(':')[1],16)==port}
    # The CAN submission timestamp itself comes from the successful ACK payload.
    for f in (process/'fd').iterdir():
        try:
            socket_path = os.readlink(f)
        except FileNotFoundError:
            continue
        if socket_path.startswith('socket:[') and socket_path[8:-1] in inodes:
            return pid,int(f.name)
    return pid,None


def configure(instance,pid,receive_syscall):
    receive = f'common_pid == {pid} && id == {receive_syscall}'
    rules = {
        'raw_syscalls/sys_enter': receive,
        'raw_syscalls/sys_exit': receive,
        'sched/sched_switch': f'prev_pid == {pid} || next_pid == {pid}',
        'sched/sched_wakeup': f'pid == {pid}',
    }
    for name, rule in rules.items():
        event = instance/'events'/name
        (event/'filter').write_text(rule)
        (event/'enable').write_text('1')


def write(prefix,data,limit,seconds):
    path = OUTPUT/f'{prefix}-{stamp()}.json.gz'
    publish(path,gzip.compress(compact(data).encode(),compresslevel=1))
    retain(OUTPUT,f'{prefix}-*.json.gz',limit,seconds)


class History:
    def __init__(self,pid,udp):
        self.pid,self.udp = pid,udp
        self.born = time.monotonic()
        self.boot_id = BOOT_ID.read_text().strip()
        self.cursor = time.time_ns()
        self.inside = None
        self.recent = deque(maxlen=60000)
        self.counts = Counter()
        self.archived = 0

    def add(self,row):
        self.recent.append(row)
        self.counts[row[1]] += 1

    def consume(self,line):
        if 'EVENTS LOST' in line or 'EVENTS DROPPED' in line:
            self.counts['trace_loss'] += 1
            return
        m = LINE.search(line)
        if not m:
            return
        cpu,seconds,event,data = m.groups()
        seconds,cpu = float(seconds),int(cpu)
        if event=='sys_enter':
            info=ENTER.match(data)
            if info:
                kind,args=info.groups()
                first=args.split(',',1)[0]
                self.inside=(int(kind),int(first,16) if first else -1,seconds)
        elif event=='sys_exit':
            info=EXIT.match(data)
            if not info or not self.inside:
                return
            kind,result=map(int,info.groups())
            before,fd,start=self.inside
            self.inside=None
            if kind!=before or seconds<start:
                return
            duration_us=round((seconds-start)*1e6)
            if fd==self.udp and result>0:
                self.add([seconds,'recvmsg',cpu,start,duration_us,fd,result])
        elif event=='sched_switch':
            info=SWITCH.search(data)
            if info:
                prev,pid,state,next_,next_pid=info.groups()
                if int(pid)==self.pid:
                    self.add([seconds,'switch_out',cpu,state,int(next_pid),next_])
                if int(next_pid)==self.pid:
                    self.add([seconds,'switch_in',cpu,state,int(pid),prev])
        elif event=='sched_wakeup':
            info=WAKE.search(data)
            if info:
                self.add([seconds,event,cpu,int(info[2])])

    def archive(self,now):
        wire = ROOT/'control-wire'
        for p in sorted(wire.glob('incident-*.json.gz')):
            try:
                modified=p.stat().st_mtime_ns
                if modified<=self.cursor:
                    continue
                with gzip.open(p,'rt') as stream:
                    record=json.load(stream)
            except FileNotFoundError:
                continue
            if record.get('boot_id') != self.boot_id:
                continue
            start,end=(v/1e9 for v in record['incident'][2:4])
            if now<end+.05:
                break
            self.cursor=modified
            if start<self.born:
                continue
            rows=[r for r in self.recent if start-.035<=r[0]<=end+.035]
            write('incident',dict(schema=2,boot_id=self.boot_id,request=record['incident'],udp_fd=self.udp,
                                  pid=self.pid,trace_loss=self.counts['trace_loss'],rows=rows),
                  24<<20,7*86400)
            self.archived+=1

    def flush(self,now):
        publish(OUTPUT/'health.json',compact(dict(mono=now,boot_id=self.boot_id,pid=self.pid,udp_fd=self.udp,
               counts=self.counts,archived=self.archived)).encode())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('network',type=Path)
    port = int(json.loads(parser.parse_args().network.read_text())['control_port'])
    receive_syscall = SYSCALL_NUMBERS[os.uname().machine]
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    OUTPUT.mkdir(mode=0o700,parents=True,exist_ok=True)
    instance=TRACE/'instances'/f'piper-node-phase-{os.getpid()}'
    instance.mkdir()
    source=Sources()
    fd=None
    try:
        pid,udp=binding(port)
        if not pid or udp is None:
            raise RuntimeError('Cat control process socket is unavailable')
        (instance/'tracing_on').write_text('0')
        (instance/'trace_clock').write_text('mono')
        (instance/'buffer_size_kb').write_text('256')
        configure(instance,pid,receive_syscall)
        history=History(pid,udp)
        fd=os.open(instance/'trace_pipe',os.O_RDONLY|os.O_NONBLOCK)
        source.add('phase',fd)
        (instance/'tracing_on').write_text('1')
        check=flush=time.monotonic()+2
        while not STOP:
            for key,data in source.chunks():
                for line in source.lines(key,data):
                    history.consume(line)
            now=time.monotonic()
            if now>=check:
                history.archive(now)
                if binding(port)!=(pid,udp):
                    raise RuntimeError('Cat control process changed')
                check=now+5
            if now>=flush:
                history.flush(now)
                flush=now+5
        history.flush(time.monotonic())
    finally:
        source.close()
        if fd is not None:
            os.close(fd)
        (instance/'tracing_on').write_text('0')
        instance.rmdir()


if __name__=='__main__':
    main()
