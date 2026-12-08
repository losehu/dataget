"""Run camera and recorder stress tests with synthetic 120 Hz samples, never CAN commands."""
import argparse
from collections import deque
import datetime
import fcntl
import json
import os
from pathlib import Path
import signal
import statistics
import sys
import threading
import time


APP = Path('/home/arm/piper_teleop_cat')
sys.path.insert(0, str(APP))
os.chdir(APP)

import h5py
import numpy as np
from camera_modes import MODES
from control_timing import ControlTiming
from remote_recorder import RemoteEpisode
import wired_client
from wired_cameras import Cameras


class Samples:
    def __init__(self):
        self.lock = threading.Lock()
        self.history = deque(maxlen=120)
        self.zero = np.zeros(7)
        self.error = None

    def request_stop(self, reason):
        self.error = reason

    def make(self, started, sent):
        times = np.full(4, started)
        sample = dict(t=started, t_send=sent, state=self.zero, action=self.zero,
                      leader=self.zero, state_times=times, leader_times=times)
        self.history.append(sample)
        return sample


def latency(values):
    if not values:
        return {'count': 0}
    values = sorted(values)
    return {'count': len(values), 'p50_ms': statistics.median(values),
            'p99_ms': values[int(.99*(len(values)-1))], 'max_ms': values[-1],
            'over_25_ms': sum(x>25 for x in values)}


def safe_link(link):
    status = link.last_status
    if status.get('armed') and not status.get('latched'):
        raise RuntimeError('Follower became active during passive pressure test')


def verify_and_delete(episode, root, link):
    if not episode.path:
        return {}
    record = (link.last_status.get('acquisition') or {}).get('record') or {}
    if record.get('request') != episode.request or not record.get('done'):
        raise RuntimeError('Temporary writer has not confirmed it closed')
    path = Path(episode.path)
    folder = root / 'diagnostics'
    if path.parent != folder or path.suffix!='.hdf5' or not path.name.startswith('episode_'):
        raise RuntimeError(f'Unrecognized temporary test path: {path}')
    result = {}
    can_remove = False
    try:
        with h5py.File(path, 'r') as f:
            if not f.attrs['diagnostic']:
                raise RuntimeError('Temporary pressure file is missing its diagnostic flag')
            can_remove = True
            result['hdf5_rows'] = len(f['action'])
            result['camera_sequence_gaps'] = {}
            result['camera_rows'] = {}
            for name in ('cam0','cam1','cam2'):
                key = f'timing/{name}/frame_number'
                if key in f:
                    numbers = f[key][:]
                    result['camera_rows'][name] = len(numbers)
                    result['camera_sequence_gaps'][name] = int(np.count_nonzero(np.diff(numbers)!=1))
    finally:
        # The writer has acknowledged completion. Only its private test output
        # and its matching small status sidecar are eligible for removal.
        if can_remove:
            path.with_suffix('.status.json').unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            result['deleted'] = not path.exists()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('output',type=Path)
    parser.add_argument('--count',type=int,default=100)
    parser.add_argument('--seconds',type=int,default=20)
    parser.add_argument('--mode',choices=MODES,default='1280x720_30')
    args = parser.parse_args()
    if args.count<=0 or not 2<=args.seconds<=60:
        parser.error('Use a positive count and a duration of 2–60 seconds')
    if not args.output.name.startswith('piper-pressure-'):
        parser.error('Choose a new output directory whose name starts with piper-pressure-')
    args.output.mkdir()
    stop = threading.Event()
    signal.signal(signal.SIGTERM,lambda *_:stop.set())
    signal.signal(signal.SIGINT,lambda *_:stop.set())
    original_send = wired_client.Link.send
    original_observe = wired_client.Link.observe_clock_reply
    replies = deque(maxlen=7500)

    def read_only(self,kind,**fields):
        if kind not in ('HELLO','PING'):
            raise RuntimeError(f'Pressure test denied outgoing {kind}')
        return original_send(self,kind,**fields)

    def observe(self,message,arrived):
        original_observe(self,message,arrived)
        replies.append((message['t0'], (arrived-message['t0'])*1000))

    wired_client.Link.send = read_only
    wired_client.Link.observe_clock_reply = observe
    cfg = json.loads((APP/'config.json').read_text())
    cfg.update({k:v for k,v in MODES[args.mode].items() if k!='label'})
    root = Path('/mnt/piper_cat/validation')/args.output.name
    if root.exists():
        raise RuntimeError(f'Pressure test directory already exists: {root}')
    cfg['data_root'] = str(root)
    link = wired_client.get_link()
    link.require_ready()
    cameras = Cameras(cfg)
    timing = ControlTiming(120, args.output/'shadow-control-timing.jsonl')
    samples = Samples()
    period = 1/120

    def tick(deadline, episode, index):
        safe_link(link)
        now = time.monotonic()
        cycle = timing.begin(now, index)
        link.send('PING')
        sent = time.monotonic()
        cycle.mark('ping_sent')
        sample = samples.make(now, sent)
        if episode is not None:
            episode.append_raw(sample)
        cycle.mark('shadow_sample_enqueued')
        deadline = max(time.monotonic(), deadline+period)
        cycle.next_deadline = deadline
        cycle.mark('deadline_scheduled')
        if stop.is_set():
            time.sleep(max(0,deadline-time.monotonic()))
        else:
            stop.wait(max(0,deadline-time.monotonic()))
        return deadline

    def report(data):
        row=json.dumps(data,ensure_ascii=False)
        with (args.output/'runs.jsonl').open('a',encoding='utf-8') as f:
            f.write(row+'\n')
        print(row,flush=True)

    try:
        ready = time.monotonic()+23
        deadline = time.monotonic()
        while True:
            tick_ready = False
            try:
                cameras.latest()
                cameras.require_capture_ready()
                tick_ready = len(samples.history)>=120
            except RuntimeError:
                if time.monotonic()>=ready:
                    raise
            if tick_ready:
                break
            deadline=tick(deadline,None,None)
        report(dict(event='started',mode=[cfg[k] for k in ('width','height','fps')], count=args.count, seconds=args.seconds,
                    connection=link.cfg['connection_profile'],
                    clock=datetime.datetime.now().astimezone().isoformat(), output=str(root)))
        for index in range(1,args.count+1):
            if stop.is_set():
                break
            samples.error = None
            episode = RemoteEpisode(cfg,'PIPER_STRESS_PRIVATE',cameras,controller=samples,
                                    diagnostic=True,duration=args.seconds)
            started=time.monotonic()
            deadline=started
            while not episode.done.is_set():
                if stop.is_set() or time.monotonic()-started>args.seconds+20:
                    episode.finish('Pressure test timeout or stopped')
                    if not episode.done.wait(14):
                        raise RuntimeError('Temporary episode still active')
                    break
                deadline=tick(deadline,episode,index)
            quality=episode.quality
            reply_snapshot=list(replies.copy())
            wire=latency([ms for t,ms in reply_snapshot if t>=started])
            try:
                validated=verify_and_delete(episode,root,link)
            except (OSError,RuntimeError,KeyError) as error:
                validated={'verification_error':str(error)}
            report(dict(event='result', index=index, frames=episode.frames,
                        measured_fps=quality.get('measured_fps'),error=episode.error or samples.error,
                        issues=quality.get('issues',[]),warnings=quality.get('warnings',[]),
                        control_interval_ms=quality.get('control_interval_ms'),
                        control_timing_gaps=quality.get('control_timing_gaps'),
                        cameras={k:{f:v[f] for f in ('device_frames_skipped','arrival_gaps',
                                                   'frame_to_arrival_ms') if f in v}
                                 for k,v in quality.get('cameras',{}).items()},
                        ping=wire,**validated))
            # Refill the synthetic pre-roll after any interrupted transaction.
            timing.cycle = None
            deadline=time.monotonic()
            pause=deadline+.15
            while time.monotonic()<pause and not stop.is_set():
                deadline=tick(deadline,None,None)
        if (root/'diagnostics').exists():
            (root/'diagnostics').rmdir()
            root.rmdir()
        report(dict(event='finished', stopped=stop.is_set()))
    finally:
        timing.close()
        cameras.close()
        wired_client.reset_link()


if __name__=='__main__':
    with (APP/'.app.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('Close the ARM collector before starting the passive pressure test')
        main()
