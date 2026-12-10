"""Local disk writer receives only small control samples and record commands."""
from collections import deque
import json
from pathlib import Path
import threading
import time

import numpy as np
from camera_roles import camera_manifest
from local_capture import local_event
from recorder import Episode

DATA=Path('/home/cat/Piper网线遥操数据')


class Samples:
    def __init__(self,diagnostic=False):
        self.history=deque(maxlen=1000);self.lock=threading.Lock();self.episode=None
        self.diagnostic=diagnostic
    def add(self,sample):
        result=dict(sample)
        for name in ['state','action','leader','leader_raw','base_cmd','state_times','leader_times']:
            if name in result:result[name]=np.asarray(result[name],dtype=float)
        if any(result[name].shape!=(7,) or not np.isfinite(result[name]).all() for name in ['state','action']):
            raise ValueError('Invalid control sample')
        if not np.isfinite(result['state_times']).all():raise ValueError('Invalid timestamps')
        if not self.diagnostic and not np.isfinite(result['leader_times']).all():raise ValueError('Invalid leader timestamps')
        if not np.isfinite([result['t'],result['t_send']]).all():raise ValueError('Invalid sample time')
        with self.lock:
            if self.history and result['t']<=self.history[-1]['t']:raise ValueError('Control samples must remain ordered')
            self.history.append(result)
            episode=self.episode
        if episode and result['t']>=episode.started:episode.append_raw(result)
    def sample_before(self,stamp):
        with self.lock:
            sample=next((s for s in reversed(self.history) if s['t_send']<=stamp),None)
        if sample is None:raise RuntimeError('缺少图像之前的真实控制样本')
        return sample
    def request_stop(self,reason):
        if self.diagnostic:return
        try:local_event(dict(type='RECORDER_STOP',reason=str(reason)[:1000]))
        except OSError:pass  # The independent CAN watchdog also checks the peer lease.


class LocalRecorder:
    def __init__(self,cameras,profile):
        self.cameras=cameras;self.profile=profile;self.episode=None;self.samples=None
        self.request=None;self.error=None;self.report=None;self.report_path=None
        self.lock=threading.Lock()
    def command(self,message):
        kind=message['type']
        with self.lock:
            if kind=='START':
                if self.episode and not self.episode.done.is_set():raise RuntimeError('已有本地录制正在进行')
                request=message['request'];cfg=dict(message['cfg']);diagnostic=bool(message.get('diagnostic'))
                if not isinstance(request,str) or len(request)!=32:raise ValueError('Invalid record request')
                if camera_manifest(cfg)!=camera_manifest(self.cameras.cfg):raise ValueError('Camera identities differ')
                if any(cfg[k]!=self.cameras.cfg[k] for k in ['width','height','fps']):raise ValueError('Capture mode differs')
                relative=Path(cfg['data_root']).relative_to('/mnt/piper_cat')
                destination=(DATA/relative).resolve()
                if not destination.is_relative_to(DATA.resolve()):raise ValueError('Invalid data path')
                idx=message.get('episode_id')
                if idx is not None and (not isinstance(idx,int) or not 1<=idx<=99999999):raise ValueError('Invalid episode ID')
                task=message['task']
                if not isinstance(task,str) or not 0<len(task)<=8192:raise ValueError('Invalid task')
                cfg.update(data_root=str(destination),storage_host='local_nvidia',recording_host='cat',
                           record_on_nvidia=False,recorder_process=False,connection_profile=self.profile)
                if 'requested_wall' in message:
                    cfg.update(record_requested_wall=message['requested_wall'],
                               record_requested_monotonic=message['requested_nvidia_monotonic'])
                samples=Samples(diagnostic)
                for sample in message.get('history',[]):samples.add(sample)
                controller=samples if message.get('has_controller') else None
                if not diagnostic and controller is None:raise ValueError('Training data requires control samples')
                duration=message.get('duration')
                if duration is not None and (not isinstance(duration,(int,float)) or not 0<duration<=3600):raise ValueError('Invalid duration')
                episode=Episode(cfg,task,self.cameras,controller,diagnostic=diagnostic,duration=duration,episode_id=idx)
                with samples.lock:
                    samples.episode=episode
                    for sample in samples.history:
                        if sample['t']>=episode.started:episode.append_raw(sample)
                self.request=request;self.samples=samples;self.episode=episode
                self.error=None;self.report=None;self.report_path=None
            elif message.get('request')==self.request and self.episode:
                if kind=='SAMPLES':
                    for sample in message['samples']:self.samples.add(sample)
                elif kind=='FINISH':self.episode.finish(message.get('reason'))
                elif kind=='DISCARD':self.episode.discard()
                else:raise ValueError('Unknown recording command')
            else:raise ValueError('Unknown recording request')
    def fail(self,error):
        self.error=str(error)
        if self.episode and not self.episode.done.is_set():
            self.episode.finish(self.error)
            if self.samples:self.samples.request_stop(self.error)
    def status(self):
        with self.lock:
            episode=self.episode
            if episode is None:return None
            done=episode.done.is_set()
            if done and self.report is None:
                self.report=dict(path=episode.path,frames=episode.frames,error=episode.error,quality=episode.quality,
                                 started=episode.started,recording_host='cat')
                self.report_path=Path(episode.path).with_suffix('.status.json')
                temp=self.report_path.with_suffix('.tmp')
                temp.write_text(json.dumps(self.report,ensure_ascii=False,allow_nan=False)+'\n');temp.replace(self.report_path)
            result=dict(request=self.request,started=episode.started,frames=episode.frames,done=done,
                        stopping=episode.stop.is_set(),error=episode.error or self.error,
                        path=episode.path,report=str(self.report_path) if self.report_path else None)
            return result
    def close(self):
        if self.episode and not self.episode.done.is_set():
            self.fail('记录控制连接断开，已停止本地录制')
            self.episode.done.wait(5)
        self.status()
