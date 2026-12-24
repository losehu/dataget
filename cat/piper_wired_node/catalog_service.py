"""Session-scoped, serialized local catalog. No paths from the peer."""
import json
import math
import queue
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from board_library import Library
from storage import LOCAL

SWAY_STATES = ('measured', 'partly_measured', 'no_grasp', 'no_bag', 'lost', 'no_picture', 'detector_off')
SWAY_NUMBERS = ('version', 'max_deg', 'limit_deg', 'over_s', 'max_at_s', 'held_s', 'measured_s')

def bag_sway(value):
    """The host's swing measurement for one recording. A note only, never a reason to refuse a save."""
    if not isinstance(value, dict) or value.get('status') not in SWAY_STATES:
        return {}
    report = dict(status=value['status'], over_limit=value.get('over_limit') is True)
    for name in SWAY_NUMBERS:
        number = value.get(name)
        if number is not None and (type(number) not in (int, float) or not math.isfinite(number)):
            return {}
        report[name] = number
    # A flag of its own, present only on recordings that swung past the limit.
    return dict(bag_sway=report, **({'bag_sway_alert': True} if report['over_limit'] else {}))

def summary(entry):
    if 'quality' not in entry:
        return entry
    return dict(entry, quality={k:v for k,v in entry['quality'].items()
        if k in ('issues','warnings','fatal_error','quality_only','quality_checked',
                 'camera_pair_skew_ms','image_feedback_skew_ms','image_action_skew_ms',
                 'operator_discarded','recording_aborted','recording_mode','dropped_control_samples',
                 'bag_sway','bag_sway_alert')})

class Catalog:
    def __init__(self, recorder, stopped, root=LOCAL):
        self.recorder, self.stopped, self.root = recorder, stopped, root
        self.library = None
        self.trial = None
        self.requests = queue.Queue(8)
        self.responses = queue.Queue(8)

    def handle(self, msg):
        op = msg['op']
        if op == 'report':
            with self.recorder.lock:
                report = self.recorder.report
                if not report or report['request'] != msg['request']:
                    raise ValueError('本次录制报告不可用')
                return summary(report)
        if self.library is None:
            self.library = Library(self.root)
        lib = self.library
        if op == 'summary':
            return None
        if op == 'reserve':
            return lib.reserve(created=msg.get('created'))
        idx = msg['id']
        if type(idx) is not int or idx < 1:
            raise ValueError('录制编号无效')
        entry = lib._entry(idx)
        if op == 'cancel':
            return lib.cancel(idx, msg['reason'])
        if op == 'pending':
            with self.recorder.lock:
                report = self.recorder.report
                if not report or report['request'] != msg['request']:
                    report = None
            if report:
                path = Path(report['path'])
                stem = 'episode_%06d' % idx
                if path.parent != self.root/'raw' or path.name not in (
                        stem+'.pending.hdf5', stem+'.aborted.hdf5'):
                    raise ValueError('录制报告编号或路径不匹配')
                quality = dict(report['quality'])
                quality['issues'] = list(dict.fromkeys(quality['issues'] + msg['issues']))
                episode = SimpleNamespace(episode_id=idx, path=str(path),
                    frames=report['frames'], quality=quality)
            else:
                # A lost reply may hide a sealed file. Never accept it silently.
                episode = SimpleNamespace(episode_id=idx, path='', frames=0,
                    quality={'issues':msg['issues'] + ['保存报告缺失，请人工核对'], 'quality_checked':False})
            episode.quality.update(bag_sway(msg.get('bag_sway')))
            return summary(lib.pending(episode))
        if op == 'decide':
            keep = msg['keep']
            if type(keep) is not bool or entry.get('created') != msg['created']:
                raise ValueError('审查条目已变更')
            if entry['status'] in (('accepted','retained_issues') if keep else ('discarded',)):
                return summary(entry)
            if entry['file'] != msg['file']:
                raise ValueError('待审文件已变更')
            return summary(lib.decide(entry,keep))
        raise ValueError('未知采集目录操作')

    def execute(self, msg):
        if 'trial' in msg:
            name = msg['trial']
            if not re.fullmatch(r'cycle-[0-9a-f]{32}',name):
                raise ValueError('测试批次无效')
            folder = self.root / ('.'+name)
            if folder.is_symlink():
                raise ValueError('测试目录无效')
            if self.trial is None:
                self.trial = Catalog(self.recorder,self.stopped,folder)
            if self.trial.root != folder:
                raise ValueError('已有其他测试批次')
            if msg['op']=='close_trial':
                if self.trial.library:
                    self.trial.library.close()
                self.trial = None
                return dict(token=msg['token'],result=True)
            return self.trial.execute({k:v for k,v in msg.items() if k!='trial'})
        result = self.handle(msg)
        reply = dict(token=msg['token'], result=result)
        lib = self.library
        if lib and msg['op'] != 'report':
            reply.update(counts=lib.counts(), next_id=lib.data['next_id'])
            if msg['op'] != 'summary' or msg.get('pending'):
                reply['pending'] = [summary(e) for e in lib.pending_entries()]
        return reply

    def run(self):
        try:
            while not self.stopped.is_set():
                try:
                    msg = self.requests.get(timeout=.2)
                except queue.Empty:
                    continue
                start = time.monotonic()
                try:
                    reply = self.execute(msg)
                    body = json.dumps(reply, ensure_ascii=False, allow_nan=False).encode()
                    if len(body)>1048576:
                        raise ValueError('采集目录结果超长')
                except Exception as exc:
                    body = json.dumps(dict(token=msg['token'], error=str(exc)[:400] or type(exc).__name__)).encode()
                if msg['op'] != 'summary':
                    print('catalog', msg['op'], msg.get('id'), round((time.monotonic()-start)*1000), 'ms',flush=True)
                while not self.stopped.is_set():
                    try:
                        self.responses.put(body, timeout=.2)
                        break
                    except queue.Full:
                        continue
        finally:
            if self.trial and self.trial.library:
                self.trial.library.close()
            if self.library:
                self.library.close()
