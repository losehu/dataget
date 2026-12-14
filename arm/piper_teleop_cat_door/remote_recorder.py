"""ARM sends small timestamped samples; all JPEG/HDF5 writes stay on LubanCat."""
import datetime
import json
from pathlib import Path
import queue
import threading
import time
import uuid

import numpy as np
from recorder import QualityAbort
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
        self.quality_only=False;self.dropped_samples=0
        self.stop,self.done=threading.Event(),threading.Event()
        self.discard_requested=False;self.abort_reason=None;self.raw=queue.Queue(maxsize=600)
        self.pending=queue.Queue(maxsize=8);self.link=get_link()
        history=[]
        if controller is not None:
            with controller.lock:history=list(controller.history)[-120:]
        # 用 ARM 自己的钟量一下这批历史有多旧。Cat 那边报的「样本比图像旧 N 秒」是
        # 换算到 Cat 钟之后的结果，分不清是「控制循环真的停了」还是「时钟映射偏了」。
        # 这个数只用 ARM 本地时间，不经过 offset，正好把两者区分开：
        # 接近 0 = 循环在跑，差值是换算出来的；明显为正 = 循环真的不产样本了。
        self.history_age=(time.monotonic()-history[-1]['t']) if history else float('inf')
        self.history_span=(history[-1]['t']-history[0]['t']) if len(history)>1 else 0.0
        self.sent_samples=0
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
        """把一条控制样本交给发送线程。这个方法是在控制循环里被调用的，绝不能抛异常。

        2026-12-11：这里原本是裸的 put_nowait。队列一满就抛 queue.Full，而它掀掉的是
        Controller.run 外面那个 except Exception —— finally 里 request_stop() 直接停跟随。
        更糟的是 queue.Full 不带消息，str(e) 是空字符串，于是 operations.jsonl 里
        没有 follow_stopped、界面上也看不到原因：「一启动录就停止跟随，日志里什么都没有」
        就是这么来的。而且控制循环一死，controller.history 就冻在原地，下一次按录制
        送过去的历史已经陈旧十几秒，Cat 必然报「样本间隔超过 300 ms」——症状全在下游，
        真正的原因在这一行。
        丢一条样本只是这条 episode 的质量问题，不该拿它换停机械臂。
        """
        if self.stop.is_set():return
        try:
            self.raw.put_nowait((sample,self.link.clock.offset))
        except queue.Full:
            self.dropped_samples+=1
    def finish(self,reason=None):
        if self.stop.is_set():return
        self.abort_reason=reason;self.stop.set();self.pending.put_nowait(dict(type='FINISH',reason=reason))
    def discard(self):
        if self.stop.is_set():return
        self.discard_requested=True;self.stop.set();self.pending.put_nowait(dict(type='DISCARD'))
    def arm_side_summary(self):
        """ARM 这一侧的实情，跟着中止原因一起报上去。

        Cat 只能看见「样本比图像旧多少」，看不见 ARM 到底有没有在产样本、有没有发出去。
        2026-12-11 为了分清这件事反复让操作员重试，不该再这样。
        """
        return ('ARM 侧: START 历史 %d 条/跨度 %.2f s/最新一条在 %.2f s 前(ARM 本地钟)；'
                '录制期间已发 %d 条样本，丢弃 %d 条；clock offset=%.3f uncertainty=%.1f ms'
                % (len(self.start_command.get('history') or ()),self.history_span,self.history_age,
                   self.sent_samples,self.dropped_samples,
                   self.link.clock.offset,self.link.clock.uncertainty*1000))

    @staticmethod
    def read_report(path,attempts=16,delay=.05):
        """读 LubanCat 写的 status.json，读到半截就重试。

        Cat 那边是原子写的（临时文件 + rename），但 ARM 是通过 sshfs 读的，rename 之后
        短时间内仍可能读到缓存里的半截内容。2026-12-11 实测：一条已经录满 358 帧、
        error=None 的 episode，就因为这个被判成失败（Unterminated string）。
        判据就用「能不能解析」：被截断的 JSON 一定解析不了（实测报的就是
        Unterminated string），所以解析成功即完整，不另加换行之类的约定——
        那会把离线测试里不带换行的合法报告误判成残缺。
        读不出来归为质量问题，不停机械臂——报告读不到说明不了跟随链路有事。
        """
        last=None
        for _ in range(attempts):
            try:
                return json.loads(Path(path).read_text())
            except (OSError,ValueError) as error:
                last=error
            time.sleep(delay)
        raise QualityAbort('LubanCat 保存报告读取失败：%s'%last)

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
                if samples:
                    self.cameras.send_record(dict(type='SAMPLES',request=self.request,samples=samples))
                    self.sent_samples+=len(samples)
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
                        report=self.read_report(report_path)
                        self.path=client_path(report['path']);self.frames=report['frames']
                        self.error=report['error'];self.quality=report['quality']
                        self.quality_only=bool(report.get('quality_only'))
                        if self.error:
                            self.quality.setdefault('issues',[]).append(self.arm_side_summary())
                        if self.dropped_samples:
                            # 发送线程没跟上，样本被丢了。数据上是空洞，必须让它可见。
                            self.quality.setdefault('issues',[]).append(
                                'ARM 侧样本发送队列溢出，丢弃 %d 条控制样本'%self.dropped_samples)
                            self.quality['dropped_control_samples']=self.dropped_samples
                        # 质量问题（样本偏旧、控制间隔异常、帧数不足、对齐跳号）只作废这条
                        # episode，手臂继续跟随；只有致命故障（存储、相机、CAN、控制链路真断）
                        # 才停。链路真断了由 Cat 的 peer_lease/control_lease 看门狗兜底。
                        if self.error and self.controller and not self.quality_only:
                            self.controller.request_stop('LubanCat 保存失败：'+self.error)
                        return
                if not remote_seen and time.monotonic()>started_deadline:raise QualityAbort('LubanCat 本地录制 5 秒未就绪')
                if self.stop.is_set():
                    if final_deadline is None:final_deadline=time.monotonic()+12
                    if time.monotonic()>final_deadline:raise QualityAbort('LubanCat 保存完成确认超时')
                if not self.link.healthy():raise RuntimeError('控制连接中断，本地录制已请求停止')
                # 录制通道坏了只停录制；跟随那条 UDP 链路的健康由上一行的 link.healthy() 判。
                if self.cameras.errors:raise QualityAbort('记录控制连接异常：'+str(self.cameras.errors))
                time.sleep(.008)
        except Exception as error:
            self.error=str(error);self.quality_only=isinstance(error,QualityAbort)
            self.quality={'issues':['LubanCat 本地录制中止：'+self.error,self.arm_side_summary()],
                          'fatal_error':self.error,'quality_only':self.quality_only}
            if self.controller and not self.quality_only:self.controller.request_stop(self.error)
            try:self.cameras.send_record(dict(type='FINISH',request=self.request,reason=self.error))
            except (OSError,RuntimeError):pass
        finally:self.stop.set();self.done.set()
