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
        # 活样本计数：START 带来的历史是在 episode 挂上之前灌进来的，所以用
        # episode 是否已设置就能把「历史」和「录制开始后真正送达的样本」分开。
        # recorder 用它判断录制是不是才刚起步，别把启动过程当质量事故。
        self.live=0;self.live_from=None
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
            if self.history and result['t']<=self.history[-1]['t']:
                # 幂等：时间戳和历史里某条完全相同 = 同一条样本被重复送达，静默跳过。
                # 必须在下面的 append_raw 之前判掉，否则重复的会被写进数据集。
                # 真正的乱序（比最后一条早、又不在历史里）仍然是错误。
                for known in reversed(self.history):
                    if known['t']==result['t']:return
                    if known['t']<result['t']:break
                raise ValueError('Control samples must remain ordered')
            self.history.append(result)
            if self.episode is not None:
                self.live+=1
                # 第一条活样本的发出时刻。录制刚开始的那几帧图像可能拍在它之前，
                # 那几帧按定义就配不到活样本，recorder 用它来跳过而不是作废整条。
                if self.live_from is None:self.live_from=result['t_send']
            episode=self.episode
        if episode and result['t']>=episode.started:episode.append_raw(result)
    def sample_before(self,stamp):
        with self.lock:
            sample=next((s for s in reversed(self.history) if s['t_send']<=stamp),None)
        if sample is None:raise RuntimeError('缺少图像之前的真实控制样本')
        return sample
    def request_stop(self,reason):
        """只有致命故障才调这里：RECORDER_STOP 会让 wired_node 锁停从臂（阻尼）。

        数据质量问题（样本偏旧、控制间隔异常、帧数不足、对齐跳号）不要走这里，
        用 recorder.QualityAbort 作废这条 episode 就够了——数据质量和运行安全是
        两件事。链路真断了有 Cat 自己的看门狗兜底（WIFI_TIMING 的 peer_lease
        0.30 s / control_lease 0.35 s），不需要靠录制质检来保安全。
        """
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
        # 录制控制通道（和预览共用的那条 TCP）出问题：作废这条 episode，但不停机械臂。
        # 跟随走的是另一条 UDP 链路；空口真断了，peer_lease / control_lease 看门狗会先
        # 一步锁停从臂，不该让「录制那条连接掉了」自己去停。
        self.error=str(error)
        if self.episode and not self.episode.done.is_set():
            self.episode.finish(self.error,quality_only=True)
    def status(self):
        with self.lock:
            episode=self.episode
            if episode is None:return None
            done=episode.done.is_set()
            if done and self.report is None:
                self.report=dict(path=episode.path,frames=episode.frames,error=episode.error,quality=episode.quality,
                                 started=episode.started,recording_host='cat',
                                 quality_only=bool(getattr(episode,'quality_only',False)))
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
