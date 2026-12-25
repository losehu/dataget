"""LubanCat records independently. Legacy diagnostics may use host samples."""
import datetime
import json
import math
from pathlib import Path
import queue
import threading
import time
import uuid

import numpy as np
from recorder import QualityAbort, mark_arm_drops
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
        self.start_rejected = False
        self.video_notice = None      # the board repaired this recording's video
        self.cat_base = cfg.get('base_command_source') == 'cat_local'
        self.quality_only=False;self.dropped_samples=0
        self.stop,self.done=threading.Event(),threading.Event()
        self.discard_requested=False;self.abort_reason=None;self.raw=queue.Queue(maxsize=600)
        self.pending=queue.Queue(maxsize=8);self.link=get_link()
        self.board_only = bool(cfg.get('record_on_nvidia'))
        if self.board_only and (self.link.last_status.get('acquisition') or {}).get('local_record_v1') is not True:
            raise RuntimeError('采集板尚未确认独立录制能力，请检查两端版本和相机状态')
        history=[]
        if controller is not None and not self.board_only:
            with controller.lock:history=list(controller.history)[-120:]
        self.preroll_t = history[-1]['t'] if history else float('-inf')
        self.history_age=(time.monotonic()-history[-1]['t']) if history else float('inf')
        self.history_span=(history[-1]['t']-history[0]['t']) if len(history)>1 else 0.0
        self.sent_samples=0
        self.start_command=dict(type='START',request=self.request,cfg=cfg.copy(),task=task,diagnostic=diagnostic,
             duration=duration,episode_id=episode_id,has_controller=controller is not None,
             requested_wall=self.requested_wall,
             requested_nvidia_monotonic=self.requested_started+self.link.clock.offset)
        if self.board_only and diagnostic:
            # Camera-only, no motion. The board's existing diagnostic format
            # explicitly marks its zero placeholders as non-training data.
            self.start_command['has_controller'] = False
        elif self.board_only:
            self.start_command['local_record_v1'] = True
        self.thread=threading.Thread(target=self.run,args=(history,),name='LubanCat-record-status',daemon=True)
        self.thread.start()
    def mapped(self,sample,offset):
        offset=sample.get('_cat_mono_offset',offset)
        output={}
        # Shift ARM times (including base_cmd_t) only. cat_sent is already
        # Cat monotonic and must match the original ACK bit for bit.
        times={'t','t_send','state_times','leader_times','leader_link_response','base_cmd_t'}
        for name,value in sample.items():
            if name=='_cat_mono_offset':continue
            # Never mix joystick clocks, even if a cached controller sample
            # predates a switch to the direct Cat source.
            if name in ('base_cmd', 'base_cmd_t') and getattr(self, 'cat_base', False):
                continue
            if name in times:value=np.asarray(value)+offset
            if isinstance(value,np.ndarray):value=value.tolist()
            elif isinstance(value,np.generic):value=value.item()
            output[name]=value
        return output
    def append_raw(self,sample):
        """A full recording queue must never block the control loop."""
        if getattr(self,'board_only',False) or self.stop.is_set():return
        try:
            offset=sample['_cat_mono_offset'] if '_cat_mono_offset' in sample else self.link.clock.offset
            self.raw.put_nowait((sample,offset))
        except queue.Full:
            self.dropped_samples+=1
    def finish(self,reason=None):
        if self.stop.is_set():return
        self.abort_reason=reason;self.stop.set();self.pending.put_nowait(dict(type='FINISH',reason=reason))
    def discard(self):
        if self.stop.is_set():return
        self.discard_requested=True;self.stop.set();self.pending.put_nowait(dict(type='DISCARD'))
    def arm_side_summary(self):
        if getattr(self, 'board_only', False):
            return 'LubanCat 独立采集，主机未发送辅助样本'
        return ('ARM 侧: START 历史 %d 条/跨度 %.2f s/最新一条在 %.2f s 前(ARM 本地钟)；'
                '录制期间已发 %d 条样本，丢弃 %d 条；clock offset=%.3f uncertainty=%.1f ms'
                % (len(self.start_command.get('history') or ()),self.history_span,self.history_age,
                   self.sent_samples,self.dropped_samples,
                   self.link.clock.offset,self.link.clock.uncertainty*1000))

    @staticmethod
    def read_report(path,attempts=16,delay=.05):
        """Allow a short retry for SSHFS metadata propagation."""
        last = None
        for _ in range(attempts):
            try:
                report = json.loads(Path(path).read_text())
                if not (isinstance(report, dict) and 'error' in report
                        and (report['error'] is None or isinstance(report['error'], str))
                        and isinstance(report.get('path'), str)
                        and type(report.get('frames')) is int and report['frames'] >= 0
                        and isinstance(report.get('quality'), dict)
                        and isinstance(report['quality'].get('issues'), list)
                        and all(isinstance(s, str) for s in report['quality']['issues'])):
                    raise ValueError('保存报告字段不完整')
                q = report['quality']
                for key in ('dropped_control_samples', 'arm_dropped_control_samples'):
                    if type(q.get(key, 0)) is not int or q.get(key, 0) < 0:
                        raise ValueError('保存报告丢样计数无效')
                if q.get('arm_dropped_control_samples', 0) > q.get('dropped_control_samples', 0):
                    raise ValueError('保存报告丢样计数不一致')
                return report
            except (OSError, ValueError) as error:
                last = error
                time.sleep(delay)
        raise QualityAbort('LubanCat 保存报告读取失败：%s' % last)

    def _send_record(self, message):
        try:
            if self.dropped_samples:
                message['arm_dropped_control_samples'] = self.dropped_samples
            self.cameras.send_record(message)
        except (OSError, RuntimeError) as error:
            if not self.link.healthy():
                raise RuntimeError('控制连接中断，本地录制已请求停止') from error
            raise QualityAbort('记录控制连接异常：' + (str(error) or type(error).__name__)) from error

    def _send_samples(self, samples):
        self._send_record(dict(type='SAMPLES', request=self.request, samples=samples))
        self.sent_samples += len(samples)
        self.last_cat_sent = max(self.last_cat_sent, samples[-1].get('cat_sent', 0.))

    def _seal_tail(self, command):
        """Stop Cat image selection before filling the gap left by UI detachment."""
        if (command['type'] != 'FINISH' or command.get('reason') or self.discard_requested
                or self.diagnostic or not hasattr(self.controller, 'history')):
            return
        status = (self.link.last_status.get('acquisition') or {}).get('record') or {}
        if (status.get('request') != self.request or status.get('local_can') != 1
                or status.get('done') or status.get('stopping') or status.get('error')):
            return
        deadline = time.monotonic() + 1.
        self._send_record(dict(type='SEAL', request=self.request))
        cutoff = None
        while time.monotonic() < deadline:
            acquisition = self.link.last_status.get('acquisition') or {}
            if acquisition.get('error') or self.cameras.errors or not self.link.healthy():
                return
            status = acquisition.get('record') or {}
            if status.get('request') == self.request:
                if status.get('done') or status.get('error'):
                    return
                if cutoff is None:
                    key = status.get('sealed_key')
                    if type(key) in (int, float) and math.isfinite(key):
                        cutoff = key
            if cutoff is not None:
                if cutoff <= self.last_cat_sent:
                    return
                # The final action's ACK can arrive after the sealed status.
                # Never map rows, wait or perform I/O under the control lock.
                if self.controller.lock.acquire(False):
                    try:
                        history = list(self.controller.history)
                    finally:
                        self.controller.lock.release()
                    rows = []
                    newest = self.last_cat_sent
                    for sample in history:
                        key = sample.get('cat_sent', 0.)
                        if key <= newest:
                            continue
                        newest = key
                        if key > cutoff:
                            break  # Missing ACK. Cat will reject an incomplete match.
                        offset = sample['_cat_mono_offset'] if '_cat_mono_offset' in sample else self.link.clock.offset
                        rows.append(self.mapped(sample, offset))
                    for start in range(0, len(rows), 120):
                        if time.monotonic() >= deadline:
                            return
                        self._send_samples(rows[start:start+120])
                    if newest >= cutoff:
                        return
            time.sleep(min(.008, max(0., deadline - time.monotonic())))

    def _complete(self, status):
        self.stop.set()
        try:
            if not status.get('report'):
                raise QualityAbort('LubanCat 保存报告不可用')
            if getattr(self,'board_only',False) and getattr(getattr(self,'cameras',None),'split_preview',False) is True:
                try:
                    report = self.cameras.catalog_rpc('report', request=self.request)['result']
                except (RuntimeError,OSError) as exc:
                    raise QualityAbort('板端报告未确认：'+str(exc)) from exc
            else:
                report = self.read_report(client_path(status['report']))
            if (report.get('request', self.request) != self.request
                    or report['frames'] != status['frames'] or report['path'] != status.get('path')
                    or (status.get('error') and not report['error'])):
                raise QualityAbort('LubanCat 报告与本次录制不匹配')
        except QualityAbort as error:
            # A read failure cannot erase a storage or hardware fault already
            # published by the recorder over the live status channel.
            if status.get('error') and status.get('quality_only') is not True:
                raise RuntimeError(str(status['error'])) from error
            raise
        self.path = client_path(report['path'])
        self.frames = report['frames']
        self.error, self.quality = report['error'], report['quality']
        self.quality_only = report.get('quality_only') is True
        if not self.error and self.quality.get('fatal_error'):
            self.error = str(self.quality['fatal_error'])
            self.quality_only = False
        if (getattr(self,'board_only',False) and not self.diagnostic and not self.discard_requested and not self.error
                and self.quality.get('recording_mode') != 'cat_independent_v1'):
            self.quality['issues'].append('录制报告缺少板端独立采集标记')
        self.quality['quality_only'] = self.quality_only
        if not self.quality['issues']:
            if self.quality.get('quality_checked', True) is not True:
                self.quality['issues'].append('LubanCat 质检未完成，禁止训练导出')
            elif self.quality.get('dropped_control_samples'):
                self.quality['issues'].append('控制样本丢失，禁止训练导出')
            elif '.aborted.' in self.path or self.quality_only:
                self.quality['issues'].append('录制未正常完成，禁止训练导出')
        if self.error:
            if self.quality_only:
                self.quality['fatal_error'] = None
            if not self.quality_only and self.controller:
                self.controller.request_stop('LubanCat 保存失败：' + self.error)
            if not self.quality['issues']:
                self.quality['issues'].append(self.error)
            self.quality['issues'].append(self.arm_side_summary())
        if self.frames < 2 and not self.discard_requested and not self.quality['issues']:
            self.quality['issues'].append('不足两帧，禁止训练导出')

    def run(self,history):
        started_deadline=time.monotonic()+5;remote_seen=False
        final_deadline=None
        terminal_sent = False
        try:
            independent = getattr(self, 'board_only', False)
            if not independent:
                initial_offset=self.link.clock.offset
                self.start_command['history']=[self.mapped(s,initial_offset) for s in history]
            self._send_record(self.start_command)
            self.last_cat_sent = history[-1].get('cat_sent', 0.) if history else 0.
            while True:
                if not self.link.healthy():
                    raise RuntimeError('控制连接中断，本地录制已请求停止')
                acquisition = self.link.last_status.get('acquisition') or {}
                if acquisition.get('error'):
                    raise RuntimeError('LubanCat 相机采集端异常：' +
                                       str(acquisition.get('camera_detail') or acquisition['error']))
                if not terminal_sent:
                    if not independent:
                        samples = []
                        for _ in range(120):
                            try:
                                samples.append(self.mapped(*self.raw.get_nowait()))
                            except queue.Empty:
                                break
                        if samples:
                            self._send_samples(samples)
                    if not self.pending.empty() and (independent or self.raw.empty() or self.abort_reason or self.discard_requested):
                        command = self.pending.get_nowait()
                        command['request'] = self.request
                        if not independent:
                            self._seal_tail(command)
                        self._send_record(command)
                        terminal_sent = True
                acquisition=self.link.last_status.get('acquisition') or {}
                status=acquisition.get('record') or {}
                if status.get('request')==self.request:
                    # No writer or file exists for a rejected START. Do not
                    # enter the report/FINISH path or stop a healthy follower.
                    if (not remote_seen and status.get('start_rejected') is True
                            and status.get('done') is True and status.get('quality_only') is True
                            and status.get('error') and status.get('frames') == 0
                            and not status.get('path') and not status.get('report')):
                        self.start_rejected = self.quality_only = True
                        self.preparing = False
                        self.stop.set()
                        self.error = str(status['error'])
                        self.quality = dict(issues=[self.error], quality_only=True,
                                            quality_checked=False, fatal_error=None)
                        return
                    remote_seen = True
                    self.preparing = not (status['frames'] or status.get('stopping') or status.get('done'))
                    self.started=self.link.clock.local(status['started']);self.frames=status['frames']
                    notice = status.get('video_notice')
                    if isinstance(notice, str):self.video_notice = notice
                    if status.get('path'):self.path=client_path(status['path'])
                    if status.get('stopping'):self.stop.set()
                    if status.get('done'):
                        self._complete(status)
                        return
                if not remote_seen and time.monotonic()>started_deadline:raise QualityAbort('LubanCat 本地录制 5 秒未就绪')
                if self.stop.is_set():
                    if final_deadline is None:final_deadline=time.monotonic()+12
                    if time.monotonic()>final_deadline:raise QualityAbort('LubanCat 保存完成确认超时')
                if self.cameras.errors:raise QualityAbort('记录控制连接异常：'+str(self.cameras.errors))
                time.sleep(.008)
        except Exception as error:
            self.error = str(error) or type(error).__name__
            self.quality_only = isinstance(error, QualityAbort) and self.link.healthy()
            self.quality = {'issues': ['LubanCat 本地录制中止：' + self.error, self.arm_side_summary()],
                            'fatal_error': None if self.quality_only else self.error,
                            'quality_only': self.quality_only, 'quality_checked': False}
            if self.controller and not self.quality_only:
                self.controller.request_stop(self.error)
            try:
                self.cameras.send_record(dict(type='FINISH', request=self.request,
                                              reason=self.error, quality_only=self.quality_only,
                                              arm_dropped_control_samples=self.dropped_samples))
            except (OSError, RuntimeError):
                pass
        finally:
            self.stop.set()
            try:
                # Older Cat versions do not echo the ARM drop counter.
                mark_arm_drops(self.quality, self.dropped_samples)
            finally:
                self.done.set()
