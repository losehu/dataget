"""Local disk writer receives only small control samples and record commands."""
from collections import deque
import copy
import json
import math
import os
from pathlib import Path
import threading
import time

import numpy as np
from camera_roles import camera_manifest
from link_timing import timing as link_timing
from local_capture import local_event
from recorder import Episode, QualityAbort
from storage import ensure_local_storage

DATA=Path('/home/cat/Piper网线遥操数据')
PAIR_WAIT_S = .025


def recording_codec(cfg, profile):
    """The local service chooses the encoder from its negotiated camera set."""
    cameras = cfg['cameras']
    if (profile not in ('usb_rndis', 'ethernet', 'wifi')
            or (cfg['width'], cfg['height'], cfg['fps']) != (1280, 720, 30)
            or len(cameras) != 3 or not all(c.get('identity_method') == 'uvc_port'
                                            and c.get('pixel_format') == 'MJPG' for c in cameras)):
        return 'mjpeg'
    codec = os.environ.get('PIPER_CAT_CODEC', 'rk3588_mpp')
    if codec not in ('mjpeg', 'rk3588_mpp'):
        raise ValueError('无效的 LubanCat 录制编码配置 PIPER_CAT_CODEC')
    return codec


class Samples:
    def __init__(self, diagnostic=False, *, profile=None, cfg=None, local_can=False):
        self.history=deque(maxlen=1000);self.lock=threading.Lock();self.episode=None
        self.live=0;self.live_from=None;self.duplicates=0
        self.diagnostic=diagnostic
        self.local_can = local_can and not diagnostic
        self.arrived = threading.Condition(self.lock)
        self.pairing = None
        if profile == 'wifi' and not diagnostic and not self.local_can:
            cfg = cfg or {}
            self.limit_s = cfg.get('max_image_action_skew_ms', 20) / 1000
            self.hard_age = link_timing(profile)['control_sample_hard_age']
            self.wait_s = min(PAIR_WAIT_S, 1. / cfg.get('fps', 30))
            self.pairing = dict(waited_frames=0, recovered_frames=0, timeouts=0, max_wait_ms=0.)

    def add(self,sample):
        result=dict(sample)
        for name in ['state','action','leader','leader_raw','base_cmd','state_times','leader_times']:
            if name in result:result[name]=np.asarray(result[name],dtype=float)
        if any(result[name].shape!=(7,) or not np.isfinite(result[name]).all() for name in ['state','action']):
            raise ValueError('Invalid control sample')
        if not np.isfinite(result['state_times']).all():raise ValueError('Invalid timestamps')
        if not self.diagnostic and not np.isfinite(result['leader_times']).all():raise ValueError('Invalid leader timestamps')
        if not np.isfinite([result['t'],result['t_send']]).all():raise ValueError('Invalid sample time')
        if self.local_can and 'cat_sent' in result:
            key = result['cat_sent']
            if type(key) not in (float, int) or not np.isfinite(key) or key <= 0:
                raise ValueError('无效的 Cat 本地动作标识')
        with self.lock:
            if self.history and result['t']<=self.history[-1]['t']:
                # A clock collision is not evidence that two commands match.
                for known in reversed(self.history):
                    if known['t'] == result['t']:
                        if known.keys() != result.keys() or any(
                                not np.array_equal(known[k], result[k], equal_nan=True)
                                for k in known):
                            raise ValueError('同一控制时间戳对应不同样本，拒绝该条记录')
                        self.duplicates += 1
                        return
                    if known['t'] < result['t']:
                        break
                raise ValueError('Control samples must remain ordered')
            self.history.append(result)
            if self.pairing is not None:
                self.arrived.notify_all()
            if self.episode is not None:
                self.live+=1
                # 第一条活样本的发出时刻。录制刚开始的那几帧图像可能拍在它之前，
                # 那几帧按定义就配不到活样本，recorder 用它来跳过而不是作废整条。
                if self.live_from is None:self.live_from=result['t_send']
            episode=self.episode
        if episode and self.in_episode(result, episode):
            episode.append_raw(result)

    def in_episode(self, sample, episode):
        # The cycle may have begun before START but enqueued its command after.
        if self.local_can and 'cat_sent' in sample:
            return sample['cat_sent'] >= episode.started
        return sample['t'] >= episode.started
    def sample_before(self, stamp):
        # Only the recorder thread waits. The receiver can continue adding
        # samples. Neither the camera nor the control loop waits on this frame.
        with self.arrived:
            sample = next((s for s in reversed(self.history) if s['t_send'] <= stamp
                           and not s.get('target_backfilled')), None)
            if sample is None:
                raise QualityAbort('缺少图像之前的真实控制样本')
            stats = self.pairing
            if (stats is None or self.live_from is None or self.episode.stop.is_set()
                    or not self.limit_s < stamp - sample['t_send'] <= self.hard_age
                    or self.history[-1]['t_send'] >= stamp):
                return sample

            # A packet past the anchor closes this interval. Do not extend
            # the deadline on each arrival or borrow a future command.
            start = time.monotonic()
            ready = self.arrived.wait_for(
                lambda: self.history[-1]['t_send'] >= stamp or self.episode.stop.is_set(),
                timeout=self.wait_s)
            stats['waited_frames'] += 1
            stats['timeouts'] += int(not ready)
            stats['max_wait_ms'] = max(stats['max_wait_ms'], (time.monotonic() - start) * 1000)
            # Keep every field from one real control cycle, including the
            # original joystick timestamp. A genuine gap remains a QC issue.
            for candidate in reversed(self.history):
                if candidate is sample:
                    break
                if sample['t_send'] < candidate['t_send'] <= stamp and not candidate.get('target_backfilled'):
                    sample = candidate
                    break
            if stamp - sample['t_send'] <= self.limit_s:
                stats['recovered_frames'] += 1
            return sample

    def wake_writer(self):
        with self.arrived:
            self.arrived.notify_all()

    def request_stop(self,reason):
        """Forward fatal recorder failures to the local control service."""
        if self.diagnostic:return
        try:local_event(dict(type='RECORDER_STOP',reason=str(reason)[:1000]))
        except OSError:pass  # The independent CAN watchdog also checks the peer lease.


class LocalRecorder:
    def __init__(self,cameras,profile):
        self.cameras=cameras;self.profile=profile;self.episode=None;self.samples=None
        self.request=None;self.error=None;self.report=None;self.report_path=None
        self.lock=threading.Lock()
        self.rejected_start = None
        self.base_reader = None
        if getattr(cameras, 'cfg', {}).get('base_command_source') == 'cat_local':
            from base_local import Reader
            self.base_reader = Reader()
        # The ARM writes the catalog through SSHFS and cannot recreate the
        # mount root itself. Keep the folder present while a client is here.
        self._storage_stop = threading.Event()
        threading.Thread(target=self._keep_storage, name='storage-folder', daemon=True).start()

    def _keep_storage(self):
        reported = None
        while not self._storage_stop.wait(2):
            try:
                ensure_local_storage(DATA)
                reported = None
            except RuntimeError as error:
                if str(error) != reported:
                    reported = str(error)
                    print(reported, flush=True)

    def base_status(self, limit=.3):
        """UI diagnostics only. The writer matches the independent local ring."""
        if self.base_reader is None:
            return None
        now = time.monotonic()
        try:
            info = self.base_reader.status(now=now, max_age=limit)
        except (ValueError, OSError, RuntimeError):
            info = {}
        ready = info.get('fresh') is True
        try:
            battery, battery_age = self.base_reader.battery(now)
        except (ValueError, TypeError):         # a START also comes through here
            battery = battery_age = None
        reasons = {'warming': '手柄数据正在预热', 'stale': '手柄指令超龄',
                   'invalid': '手柄数据无效', 'offline': '工控机手柄源未连接'}
        return dict(type='BASE_STATUS', t=now, ready=ready,
                    age_ms=info.get('age_ms'), latency_ms=info.get('latency_ms'),
                    hz=info.get('hz'), u=info.get('u') if ready else None,
                    battery_pct=battery, battery_age_s=battery_age,
                    error=None if ready else reasons.get(info.get('state'), '手柄源不可用'))

    def check_base(self, cfg, diagnostic):
        if diagnostic:
            return
        if (cfg.get('base_command_source') == 'cat_local') != (self.base_reader is not None):
            return '主机与 RK3588 手柄来源设置不一致，请同步两端配置'
        if self.base_reader is None:
            return
        limit = cfg.get('base_command_max_age_s', .3)
        if type(limit) not in (int, float) or not math.isfinite(limit) or not 0 < limit <= .3:
            return '手柄指令年龄阈值无效'
        # A remote request cannot relax a mandatory local gate.
        required = (self.cameras.cfg.get('base_command_required', True) is not False or
                    cfg.get('base_command_required') is not False)
        cfg.update(base_command_required=required, base_command_max_age_s=limit)
        if required:
            status = self.base_status(limit)
            if not status['ready']:
                return '未开始录制：RK3588 ' + status['error']

    def command(self,message):
        kind=message['type']
        with self.lock:
            if (self.rejected_start and kind in ('SAMPLES', 'FINISH', 'SEAL', 'DISCARD')
                    and message.get('request') == self.rejected_start['request']):
                return
            if kind=='START':
                if self.episode and not self.episode.done.is_set():raise RuntimeError('已有本地录制正在进行')
                request=message['request'];cfg=dict(message['cfg']);diagnostic=bool(message.get('diagnostic'))
                if not isinstance(request,str) or len(request)!=32:raise ValueError('Invalid record request')
                self.rejected_start = None
                reason = self.check_base(cfg, diagnostic)
                if reason:
                    self.rejected_start = dict(request=request, frames=0, done=True, stopping=True,
                                               start_rejected=True, quality_only=True, error=reason)
                    return
                if camera_manifest(cfg)!=camera_manifest(self.cameras.cfg):raise ValueError('Camera identities differ')
                if any(cfg[k]!=self.cameras.cfg[k] for k in ['width','height','fps']):raise ValueError('Capture mode differs')
                # START cannot change the negotiated hardware, order, or metadata.
                # HDF5 config_json and individual image datasets must describe the
                # exact same binding as the running capture and preview.
                cfg['cameras'] = copy.deepcopy(self.cameras.cfg['cameras'])
                cfg['recording_codec'] = recording_codec(self.cameras.cfg, self.profile)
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
                # Do not accept an arbitrary config flag as a format negotiation.
                cfg.pop('independent_recording', None)
                if message.get('local_record_v1') is True:
                    if diagnostic or message.get('history') or not message.get('has_controller'):
                        raise ValueError('无效的板端独立采集请求')
                    cfg['independent_recording'] = True
                samples=Samples(diagnostic, profile=self.profile, cfg=cfg, local_can=not diagnostic)
                for sample in message.get('history',[]):samples.add(sample)
                controller=samples if message.get('has_controller') else None
                if not diagnostic and controller is None:raise ValueError('Training data requires control samples')
                duration=message.get('duration')
                if duration is not None and (not isinstance(duration,(int,float)) or not 0<duration<=3600):raise ValueError('Invalid duration')
                try:
                    episode=Episode(cfg,task,self.cameras,controller,diagnostic=diagnostic,duration=duration,episode_id=idx)
                except (OSError, RuntimeError) as error:
                    # Storage and camera preflight happen before the writer
                    # thread exists, so it cannot signal these failures itself.
                    samples.request_stop('录制设备检查失败：' + str(error))
                    raise
                with samples.lock:
                    samples.episode=episode
                    for sample in samples.history:
                        if samples.in_episode(sample, episode):episode.append_raw(sample)
                self.request=request;self.samples=samples;self.episode=episode
                self.error=None;self.report=None;self.report_path=None
            elif message.get('request')==self.request and self.episode:
                dropped = message.get('arm_dropped_control_samples', 0)
                if type(dropped) is not int or dropped < 0:
                    raise ValueError('Invalid ARM drop count')
                if dropped:
                    self.episode.arm_dropped_samples = max(self.episode.arm_dropped_samples, dropped)
                if (kind in ('SEAL','SAMPLES') and
                        getattr(self.episode,'cfg',{}).get('independent_recording')):
                    self.episode.finish('独立采集拒绝主机辅助流',quality_only=True)
                    return
                if kind=='SAMPLES':
                    if not self.episode.stop.is_set():
                        try:
                            for sample in message['samples']:
                                self.samples.add(sample)
                        except (ValueError, KeyError, TypeError) as error:
                            self.episode.finish('控制样本无效：' + str(error), quality_only=True)
                elif kind=='SEAL' and self.samples.local_can:
                    self.episode.seal.set()
                elif kind=='FINISH':
                    self.episode.finish(message.get('reason'),
                                        quality_only=message.get('quality_only') is True)
                elif kind=='DISCARD':self.episode.discard()
                else:raise ValueError('Unknown recording command')
                if self.episode.stop.is_set():
                    self.samples.wake_writer()
            else:raise ValueError('Unknown recording request')
    def fail(self,error):
        # Actual camera and disk failures are handled by Episode and capture
        # health. Losing the recording connection alone invalidates the episode.
        self.error = str(error) or type(error).__name__
        if self.episode and not self.episode.done.is_set():
            self.episode.finish(self.error, quality_only=True)
            if self.samples is not None:
                self.samples.wake_writer()
    def status(self):
        with self.lock:
            if self.rejected_start:
                return self.rejected_start.copy()
            episode=self.episode
            if episode is None:return None
            done=episode.done.is_set()
            if done and self.report is None:
                report=dict(request=self.request, path=episode.path, frames=episode.frames,
                            error=episode.error, quality=episode.quality,
                            started=episode.started, recording_host='cat',
                            quality_only=bool(getattr(episode, 'quality_only', False)))
                self.report_path=Path(episode.path).with_suffix('.status.json')
                temp=self.report_path.with_suffix('.tmp')
                try:
                    temp.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False)+'\n')
                    temp.replace(self.report_path)
                except OSError as error:
                    # Do not publish done or cache a report that failed to land.
                    if self.samples and self.error is None:
                        self.samples.request_stop('录制报告写入失败：' + str(error))
                    self.error = str(error)
                    raise
                self.report = report
            result=dict(request=self.request,started=episode.started,frames=episode.frames,done=done,
                        stopping=episode.stop.is_set(),error=episode.error or self.error,
                        quality_only=bool(getattr(episode, 'quality_only', False)),
                        path=episode.path,report=str(self.report_path) if self.report_path else None)
            notice = getattr(episode, 'video_notice', None)
            if isinstance(notice, str):
                result['video_notice'] = notice[:200]
            if self.samples is not None and getattr(self.samples, 'local_can', False) is True:
                result.update(local_can=1, sealed_key=episode.sealed_key)
            return result
    def close(self):
        self._storage_stop.set()
        if self.base_reader is not None:
            self.base_reader.close()
        if self.episode and not self.episode.done.is_set():
            self.fail('记录控制连接断开，已停止本地录制')
            self.episode.done.wait(5)
        self.status()
