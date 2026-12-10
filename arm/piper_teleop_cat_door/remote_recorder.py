"""ARM sends small timestamped samples; all JPEG/HDF5 writes stay on LubanCat."""
import datetime
import json
from pathlib import Path
import queue
import threading
import time
import uuid

import numpy as np
from wired_client import get_link
from storage import require_storage
from camera_usb import require_usb3

DATA=Path('/home/cat/Piper网线遥操数据')
MOUNT=Path('/mnt/piper_cat')


def client_path(path):
    return str(MOUNT/Path(path).relative_to(DATA))


class RemoteEpisode:
    def __init__(self,cfg,task,cameras,controller=None,diagnostic=False,duration=None,episode_id=None):
        require_storage(cfg);require_usb3(cameras.capture_snapshot(),cfg)
        self.cfg,self.task,self.cameras,self.controller=cfg,task,cameras,controller
        self.diagnostic,self.duration,self.episode_id=diagnostic,duration,episode_id
        self.request=uuid.uuid4().hex;self.started=time.monotonic();self.requested_started=self.started
        self.requested_wall=datetime.datetime.now().astimezone().isoformat()
        self.preparing=True;self.frames=0;self.error=self.path=None;self.quality={'issues':[]}
        self.stop,self.done=threading.Event(),threading.Event()
        self.discard_requested=False;self.abort_reason=None;self.raw=queue.Queue(maxsize=600)
        self.pending=queue.Queue(maxsize=8);self.link=get_link()
        history=[]
        if controller is not None:
            with controller.lock:history=list(controller.history)[-120:]
        self.start_command=dict(type='START',request=self.request,cfg=cfg.copy(),task=task,diagnostic=diagnostic,
             duration=duration,episode_id=episode_id,has_controller=controller is not None,
             requested_wall=self.requested_wall,
             requested_nvidia_monotonic=self.requested_started+self.link.clock.offset)
        self.thread=threading.Thread(target=self.run,args=(history,),name='LubanCat-record-status',daemon=True)
        self.thread.start()
    def mapped(self,sample,offset):
        output={}
        # base_cmd_t must be in here: everything in this set is shifted into the LubanCat
        # clock, and a timestamp left out would put two clocks in one file.
        times={'t','t_send','state_times','leader_times','leader_link_response','base_cmd_t'}
        for name,value in sample.items():
            if name in times:value=np.asarray(value)+offset
            if isinstance(value,np.ndarray):value=value.tolist()
            elif isinstance(value,np.generic):value=value.item()
            output[name]=value
        return output
    def append_raw(self,sample):
        if not self.stop.is_set():self.raw.put_nowait((sample,self.link.clock.offset))
    def finish(self,reason=None):
        if self.stop.is_set():return
        self.abort_reason=reason;self.stop.set();self.pending.put_nowait(dict(type='FINISH',reason=reason))
    def discard(self):
        if self.stop.is_set():return
        self.discard_requested=True;self.stop.set();self.pending.put_nowait(dict(type='DISCARD'))
    def run(self,history):
        started_deadline=time.monotonic()+5;remote_seen=False
        final_deadline=None
        try:
            self.start_command['history']=[self.mapped(s,self.link.clock.offset) for s in history]
            self.cameras.send_record(self.start_command)
            while True:
                samples=[]
                for _ in range(120):
                    try:samples.append(self.mapped(*self.raw.get_nowait()))
                    except queue.Empty:break
                if samples:self.cameras.send_record(dict(type='SAMPLES',request=self.request,samples=samples))
                while not self.pending.empty():
                    command=self.pending.get_nowait();command['request']=self.request;self.cameras.send_record(command)
                acquisition=self.link.last_status.get('acquisition') or {}
                status=acquisition.get('record') or {}
                if status.get('request')==self.request:
                    remote_seen=True;self.preparing=False
                    self.started=self.link.clock.local(status['started']);self.frames=status['frames']
                    if status.get('path'):self.path=client_path(status['path'])
                    if status.get('stopping'):self.stop.set()
                    if status.get('done'):
                        report_path=client_path(status['report'])
                        report=json.loads(Path(report_path).read_text())
                        self.path=client_path(report['path']);self.frames=report['frames']
                        self.error=report['error'];self.quality=report['quality']
                        if self.error and self.controller:self.controller.request_stop('LubanCat 保存失败：'+self.error)
                        return
                if not remote_seen and time.monotonic()>started_deadline:raise RuntimeError('LubanCat 本地录制 5 秒未就绪')
                if self.stop.is_set():
                    if final_deadline is None:final_deadline=time.monotonic()+12
                    if time.monotonic()>final_deadline:raise RuntimeError('LubanCat 保存完成确认超时')
                if not self.link.healthy():raise RuntimeError('控制连接中断，本地录制已请求停止')
                if self.cameras.errors:raise RuntimeError('记录控制连接异常：'+str(self.cameras.errors))
                time.sleep(.008)
        except Exception as error:
            self.error=str(error);self.quality={'issues':['LubanCat 本地录制中止：'+self.error],'fatal_error':self.error}
            if self.controller:self.controller.request_stop(self.error)
            try:self.cameras.send_record(dict(type='FINISH',request=self.request,reason=self.error))
            except (OSError,RuntimeError):pass
        finally:self.stop.set();self.done.set()
