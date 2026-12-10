"""Bounded-memory episode writer; partial/aborted files are never training episodes."""
import datetime
import json
import itertools
import os
from pathlib import Path
import queue
import threading
import time

try:
    import cv2
except ImportError:
    cv2 = None  # NVIDIA writes sensor-native JPEG bytes, without decoding.
try:
    import h5py
except ImportError:
    import native_hdf5 as h5py
import numpy as np
from camera_roles import camera_manifest, stored_image_attributes
from camera_usb import require_usb3
from storage import require_storage

# 底盘记录的是操作员的手柄指令，不是实测速度。写死在文件属性里，分析时不用再猜。
BASE_COMMAND_ATTRS = {
    'base_command_semantics':
        'operator joystick command u = (x, y, yaw), normalized to [-1, 1], from the X1W '
        'industrial PC topic /galileo/joystick_data. NOT a measured chassis velocity and not m/s. '
        'The robot applies velocity_commands = F(u) (deadzone -> expo -> scale -> max_velocity -> '
        'acceleration/jerk limits) on board; republishing u unchanged as /cmd_vel reproduces the '
        'recorded command. Missing or stale samples are NaN; age = timing/control_monotonic - '
        'timing/base_command_monotonic.',
    'base_command_axes': 'x forward, y left, yaw counter-clockwise (normalized, dimensionless)',
    'base_measured_velocity': 'not recorded: no odometry/base feedback on this link',
}


def append_base_command(batch, sample, f=None, first=False):
    """Per-frame chassis command row. Absent key = this episode has no base link at all."""
    if 'base_cmd' not in sample:
        return False
    batch.append('base/command', sample['base_cmd'], 'float32')
    batch.append('timing/base_command_monotonic', sample['base_cmd_t'], 'float64')
    if first and f is not None:
        f.attrs.update(BASE_COMMAND_ATTRS)
    return True


class CameraPairer:
    """Consume capture buffers in order, never duplicating an image."""
    def __init__(self, names, started, fps, max_skew_s):
        self.names, self.started = names, started
        self.period, self.max_skew = 1/fps, max_skew_s
        self.last = {name: None for name in names}
        self.dropped = {name: 0 for name in names}
        self.initialized = False

    def take(self, buffers):
        if len(self.names) > 2:
            return self.take_many(buffers)
        a_name, b_name = self.names
        a = [x for x in buffers[a_name] if x['t'] >= self.started and
             (self.last[a_name] is None or x['number'] > self.last[a_name])]
        b = [x for x in buffers[b_name] if x['t'] >= self.started-self.period and
             (self.last[b_name] is None or x['number'] > self.last[b_name])]
        if not a or not b:
            return None
        ai, bi = 0, 0
        if not self.initialized:
            # Wait until the right-hand candidate exists before choosing the
            # initial phase. Older pre-roll frames are outside the episode.
            if b[-1]['t'] < a[0]['t']:
                return None
            bi = min(range(len(b)), key=lambda i: abs(b[i]['t']-a[0]['t']))
            if bi:
                self.last[b_name] = b[bi-1]['number']
            self.initialized = True
        while ai < len(a) and bi < len(b):
            anchor, other = a[ai], b[bi]
            skew = anchor['t']-other['t']
            if abs(skew) <= self.max_skew:
                if not anchor['clock_valid'] or not other['clock_valid']:
                    raise RuntimeError('相机配对帧全局时间戳无效')
                self.last[a_name], self.last[b_name] = anchor['number'], other['number']
                return anchor, other
            # A genuine missing/expired frame or clock drift must not shift all
            # subsequent pairs. Count every discarded eligible frame explicitly.
            name, frame = (a_name, anchor) if skew < 0 else (b_name, other)
            self.last[name] = frame['number']
            self.dropped[name] += 1
            if skew < 0:
                ai += 1
            else:
                bi += 1
        return None

    def take_many(self, buffers):
        available = [[frame for frame in buffers[name]
                      if frame['t'] >= self.started-(self.period if index else 0)
                      and (self.last[name] is None or frame['number'] > self.last[name])]
                     for index, name in enumerate(self.names)]
        while all(available):
            if not self.initialized:
                anchor = available[0][0]
                if any(items[-1]['t'] < anchor['t'] for items in available[1:]):
                    return None
                candidates = []
                for items in available[1:]:
                    right = next((i for i, frame in enumerate(items) if frame['t'] >= anchor['t']), len(items)-1)
                    candidates.append(sorted({max(0,right-1), right}))
                def score(choice):
                    stamps = [anchor['t']]+[available[i+1][index]['t'] for i,index in enumerate(choice)]
                    return max(stamps)-min(stamps), sum(abs(t-anchor['t']) for t in stamps)
                choice = min(itertools.product(*candidates), key=score)
                if score(choice)[0] <= self.max_skew:
                    for index, count in enumerate(choice, 1):
                        if count:
                            self.last[self.names[index]] = available[index][count-1]['number']
                            available[index] = available[index][count:]
                    self.initialized = True
                else:
                    earliest = min(range(len(available)), key=lambda i: available[i][0]['t'])
                    frame = available[earliest].pop(0)
                    self.last[self.names[earliest]] = frame['number']
                    self.dropped[self.names[earliest]] += 1
                    continue
            selected = tuple(items[0] for items in available)
            stamps = [frame['t'] for frame in selected]
            if max(stamps)-min(stamps) <= self.max_skew:
                if not all(frame['clock_valid'] for frame in selected):
                    raise RuntimeError('相机组时间戳无效，禁止采集')
                for name, frame in zip(self.names, selected):
                    self.last[name] = frame['number']
                return selected
            earliest = min(range(len(available)), key=lambda i: available[i][0]['t'])
            frame = available[earliest].pop(0)
            self.last[self.names[earliest]] = frame['number']
            self.dropped[self.names[earliest]] += 1
        return None


class FrameBatch:
    """Write 100 ms of aligned rows together, retaining every capture timestamp."""
    def __init__(self):
        self.columns = {}
        self.images = {}

    def append(self, name, value, dtype=None):
        values, previous_dtype = self.columns.setdefault(name, ([], dtype))
        if previous_dtype != dtype:
            raise ValueError('Batch column dtype changed: '+name)
        values.append(np.asarray(value, dtype=dtype).copy())

    def image(self, name, jpeg):
        self.images.setdefault(name, []).append(np.asarray(jpeg, dtype=np.uint8).reshape(-1))

    @property
    def count(self):
        return len(self.columns.get('timestamp', ([], None))[0])

    def flush(self, f):
        count = self.count
        if not count:
            return 0
        if any(len(values) != count for values, unused in self.columns.values()) or any(len(values) != count for values in self.images.values()):
            raise ValueError('Batch image/metadata row counts disagree')
        for name, (values, dtype) in self.columns.items():
            Episode.append_batch(f, name, values, dtype)
        for name, values in self.images.items():
            ds = f['observations/images/'+name]
            start = len(ds)
            ds.resize(start+count, axis=0)
            # h5py broadcasts equal-size VLEN arrays as a 2-D matrix. Keep
            # each JPEG opaque while batching the resize, metadata and flush.
            for index, value in enumerate(values):
                ds[start+index] = value
        Episode.append_batch(f, 'timing/write_monotonic', [time.monotonic()]*count, 'float64')
        self.columns.clear()
        self.images.clear()
        return count


class Episode:
    def __new__(cls, cfg=None, *args, **kwargs):
        if cls is Episode and cfg and cfg.get('record_on_nvidia'):
            from remote_recorder import RemoteEpisode
            return RemoteEpisode(cfg,*args,**kwargs)
        if cls is Episode and cfg and cfg.get('recorder_process'):
            from process_recorder import ProcessEpisode
            return ProcessEpisode(cfg, *args, **kwargs)
        return super().__new__(cls)

    def __init__(self, cfg, task, cameras, controller=None, diagnostic=False, duration=None, episode_id=None):
        require_storage(cfg)
        if cfg.get('require_usb3'):
            require_usb3(cameras.latest(), cfg)
        self.cfg, self.task, self.cameras, self.controller = cfg, task, cameras, controller
        self.diagnostic, self.duration = diagnostic, duration
        self.episode_id = episode_id
        self.quality = {'issues': []}
        self.camera_start = cameras.counter_snapshot()
        self.started = time.monotonic()
        self.stop = threading.Event()
        self.done = threading.Event()
        self.raw = queue.Queue(maxsize=600)
        self.error, self.path, self.frames = None, None, 0
        self.abort_reason = None
        self.discard_requested = False
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def append_raw(self, sample):
        if not self.stop.is_set():
            self.raw.put_nowait(sample)

    def finish(self, reason=None):
        self.abort_reason = reason
        self.stop.set()

    def discard(self):
        self.discard_requested = True
        self.stop.set()

    @staticmethod
    def append(f, name, value, dtype=None):
        a = np.asarray(value, dtype=dtype)
        if name not in f:
            f.create_dataset(name, (0,) + a.shape, maxshape=(None,) + a.shape,
                             chunks=(1,) + a.shape, dtype=a.dtype)
        ds = f[name]
        ds.resize(ds.shape[0] + 1, axis=0)
        ds[-1] = a

    @staticmethod
    def append_batch(f, name, values, dtype=None):
        a = np.asarray(values, dtype=dtype)
        if name not in f:
            f.create_dataset(name, (0,)+a.shape[1:], maxshape=(None,)+a.shape[1:],
                             chunks=(min(120, len(a)),)+a.shape[1:], dtype=a.dtype)
        ds = f[name]
        start = len(ds)
        ds.resize(start+len(a), axis=0)
        ds[start:] = a

    def run(self):
        root = Path(self.cfg['data_root']) / ('diagnostics' if self.diagnostic else 'raw')
        name = ('episode_%06d' % self.episode_id) if self.episode_id is not None else 'episode_' + datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        partial = root / (name + '.partial.hdf5')
        self.path = str(partial)
        cam_names = [c['name'] for c in self.cfg['cameras']]
        pairer = CameraPairer(cam_names, self.started, self.cfg['fps'], self.cfg.get('max_camera_skew_ms', 25)/1000)
        last_anchor, last_other = None, None
        duplicates, largest_skew = 0, 0.0
        last_sync = time.monotonic()
        batch = FrameBatch()
        public_config = self.cfg.copy()
        if self.cfg.get('recording_host')=='nvidia':
            relative = Path(self.cfg['data_root']).relative_to('/home/nvidia/Piper网线遥操数据')
            public_config.update(storage_host='nvidia',data_root=str(Path('/mnt/piper_cat')/relative))
        try:
            require_storage(self.cfg)
            root.mkdir(parents=True, exist_ok=True)
            started_wall = datetime.datetime.now().astimezone()
            if self.cfg.get('record_requested_wall'):
                requested_wall = datetime.datetime.fromisoformat(self.cfg['record_requested_wall'])
                elapsed = max(0.0, self.started - self.cfg['record_requested_monotonic'])
                started_wall = requested_wall + datetime.timedelta(seconds=elapsed)
            with h5py.File(partial, 'x') as f:
                f.attrs.update({'schema': 'piper_teleop_v1', 'sim': False, 'compress': True,
                                'complete': False, 'review_status': 'pending',
                                'diagnostic': self.diagnostic, 'fps': self.cfg['fps'],
                                'task': self.task, 'config_json': json.dumps(public_config),
                                'started_wall': started_wall.isoformat(),
                                'started_monotonic': self.started,
                                'units': 'j1..j6 radians; gripper width meters',
                                'action_semantics': 'DIAGNOSTIC: zeros, no commands sent' if self.diagnostic else 'quantized absolute target actually sent to can1',
                                'state_semantics': 'can1 measured feedback before command',
                                'leader_semantics': 'DIAGNOSTIC ONLY: missing silent leader data is NaN; no commands sent' if self.diagnostic else 'event-driven input; original source timestamps retained; leader_hold means last leader input held during silence, not a fresh measurement; command completes rate-limited catch-up while link remains alive',
                                'image_encoding': 'JPEG of RGB8, quality 95; cv2 decode is BGR',
                                'time_alignment': 'global camera frame time mapped to host monotonic; both buffers consumed in order; timestamp-bounded one-to-one pairing; skipped unmatched frames counted; latest preceding command; no hardware exposure sync',
                                'camera_pairing_version': 'buffered_timestamp_v2'})
                f.attrs['storage_write_batch_frames'] = 3
                f.attrs['connection_profile'] = self.cfg.get('connection_profile','ethernet')
                f.attrs['recording_host'] = self.cfg.get('recording_host','arm')
                if self.cfg.get('transport'):
                    f.attrs.update({'transport': self.cfg['transport'],
                        'camera_backend': self.cfg['camera_backend'],
                        'action_semantics': ('DIAGNOSTIC: zeros, no commands sent' if self.diagnostic else
                            'quantized absolute targets enqueued on NVIDIA SocketCAN; remote enqueue timestamp mapped to ARM; not a motor response timestamp'),
                        'state_semantics': 'NVIDIA measured feedback; kernel RX timestamp mapped into ARM monotonic time',
                        'time_alignment': 'V4L2 kernel monotonic capture timestamps mapped over selected direct link; no hardware exposure synchronization; bounded one-to-one buffered pairing',
                        'clock_uncertainty_limit_ms': self.cfg.get('clock_uncertainty_limit_ms', 2.5)})
                if self.cfg.get('recording_host')=='nvidia':
                    f.attrs.update(time_alignment='NVIDIA-local V4L2 capture and disk write; ARM control timestamps mapped into NVIDIA monotonic clock; no hardware exposure synchronization',
                                   image_transport='local capture to local disk; network preview may skip frames')
                for name_ in cam_names:
                    dataset=f.create_dataset('observations/images/'+name_,(0,),maxshape=(None,),
                                             dtype=h5py.vlen_dtype(np.dtype('uint8')))
                    camera=next(c for c in self.cfg['cameras'] if c['name']==name_)
                    dataset.attrs.update(stored_image_attributes(camera))
                    dataset.attrs.update(capture_width=self.cfg['width'],capture_height=self.cfg['height'],capture_fps=self.cfg['fps'])
                    profile=camera.get('rgb_profiles',{}).get('%dx%d_%d' % (self.cfg['width'],self.cfg['height'],self.cfg['fps']))
                    if profile:
                        dataset.attrs['rgb_intrinsics_json']=json.dumps(profile)
                f.attrs['camera_roles_json']=json.dumps(camera_manifest(self.cfg),ensure_ascii=False)
                last_pair_at = time.monotonic()
                while not self.stop.is_set():
                    if self.duration and time.monotonic() - self.started >= self.duration:
                        self.stop.set()
                        break
                    require_usb3(self.cameras.latest(), self.cfg)  # Also recheck while recording.
                    with self.cameras.lock:
                        buffered = {name: list(self.cameras.buffers[name]) for name in cam_names}
                    pair = pairer.take(buffered)
                    if pair is None:
                        if time.monotonic()-last_pair_at > .2:
                            raise RuntimeError('相机组连续 200 ms 无法按时间戳对齐')
                        time.sleep(.001)
                        continue
                    anchor, other = pair[:2]
                    last_pair_at = time.monotonic()
                    skew = max(frame['t'] for frame in pair)-min(frame['t'] for frame in pair)
                    largest_skew = max(largest_skew, skew)
                    duplicates += int(other['number'] == last_other)
                    if self.diagnostic and self.controller is None:
                        sample = {'t': anchor['t'], 't_send': anchor['t'], 'state': np.zeros(7),
                                  'action': np.zeros(7), 'leader': np.zeros(7),
                                  'state_times': np.full(4, anchor['t']), 'leader_times': np.full(4, anchor['t'])}
                    else:
                        sample = self.controller.sample_before(anchor['t'])
                    if anchor['t'] - sample['t'] > .05:
                        raise RuntimeError('图像与控制样本间隔超过 50 ms')
                    batch.append('timestamp', self.frames / self.cfg['fps'], 'float64')
                    batch.append('timing/anchor_monotonic', anchor['t'], 'float64')
                    batch.append('timing/control_monotonic', sample['t'], 'float64')
                    batch.append('timing/action_sent_monotonic', sample['t_send'], 'float64')
                    batch.append('timing/state_source_monotonic', sample['state_times'], 'float64')
                    batch.append('timing/leader_source_monotonic', sample['leader_times'], 'float64')
                    if 'leader_hold' in sample:
                        batch.append('timing/leader_hold', sample['leader_hold'], 'bool')
                        batch.append('timing/leader_link_response', sample['leader_link_response'], 'float64')
                    batch.append('observations/qpos', sample['state'], 'float32')
                    batch.append('action', sample['action'], 'float32')
                    batch.append('leader/qpos', sample['leader'], 'float32')
                    if 'leader_raw' in sample:
                        batch.append('leader/raw_qpos', sample['leader_raw'], 'float32')
                        batch.append('timing/gripper_target_saturated', sample['gripper_saturated'], 'bool')
                    append_base_command(batch, sample, f, self.frames == 0)
                    for name_, frame in zip(cam_names, pair):
                        if 'jpeg' in frame:
                            jpeg=np.frombuffer(frame['jpeg'],dtype=np.uint8)
                        else:
                            ok, jpeg = cv2.imencode('.jpg', cv2.cvtColor(frame['rgb'], cv2.COLOR_RGB2BGR),
                                                    [cv2.IMWRITE_JPEG_QUALITY, 95])
                            if not ok:
                                raise RuntimeError('JPEG 编码失败')
                        batch.image(name_, jpeg)
                        batch.append('timing/' + name_ + '/capture_monotonic', frame['t'], 'float64')
                        batch.append('timing/' + name_ + '/arrival_monotonic', frame['arrival_t'], 'float64')
                        batch.append('timing/' + name_ + '/clock_global', frame['clock_valid'], 'bool')
                        batch.append('timing/' + name_ + '/device_ms', frame['device_ms'], 'float64')
                        batch.append('timing/' + name_ + '/frame_number', frame['number'], 'int64')
                        if 'clock_uncertainty_ms' in frame:
                            batch.append('timing/'+name_+'/clock_uncertainty_ms', frame['clock_uncertainty_ms'], 'float64')
                        if self.frames == 0:
                            ds = f['observations/images/' + name_]
                            f.attrs[name_ + '_timestamp_domain'] = frame['domain']
                            for key in ('usb_speed_mbps', 'usb_path', 'usb_serial', 'factory_serial'):
                                if frame.get(key) is not None:
                                    # Actual connection details must never overwrite the
                                    # immutable configured identity/role manifest.
                                    ds.attrs[key if key=='usb_speed_mbps' else 'capture_'+key] = frame[key]
                    self.frames += 1
                    last_anchor, last_other = anchor['number'], other['number']
                    if batch.count >= 3:
                        require_storage(self.cfg)
                        self.drain_raw(f)
                        batch.flush(f)
                        f.flush()
                        if time.monotonic() - last_sync >= 1:
                            os.fsync(f.id.get_vfd_handle())
                            last_sync = time.monotonic()
                # Keep the final one/two rows on Space, stop, or short diagnostics.
                require_storage(self.cfg)
                batch.flush(f)
                while self.drain_raw(f):
                    pass
                f.attrs['camera_pairing_dropped_json'] = json.dumps(pairer.dropped)
                f.attrs['operator_discarded'] = self.discard_requested
                if self.abort_reason:
                    raise RuntimeError(self.abort_reason)
                if self.frames < 2 and not self.discard_requested:
                    raise RuntimeError('不足两帧，未保存为训练数据')
                if self.frames > 1:
                    actual = f['timing/anchor_monotonic'][:]
                    f.attrs['measured_fps'] = (len(actual) - 1) / (actual[-1] - actual[0])
                f.attrs['cam1_reused_frames'] = duplicates
                f.attrs['max_camera_frame_skew_s'] = largest_skew
                f.attrs['complete'] = not self.discard_requested
                f.flush()
                os.fsync(f.id.get_vfd_handle())
            target = root / (name + ('.hdf5' if self.diagnostic else '.pending.hdf5'))
            partial.rename(target)
            self.path = str(target)
        except Exception as e:
            self.error = str(e)
            self.stop.set()
            try:
                with h5py.File(partial, 'a') as f:
                    f.attrs['complete'] = False
                    f.attrs['error'] = self.error
                    f.attrs['operator_discarded'] = self.discard_requested
                    f.attrs['camera_pairing_dropped_json'] = json.dumps(pairer.dropped)
                target = root / (name + '.aborted.hdf5')
                partial.rename(target)
                self.path = str(target)
            except Exception:
                self.path = str(partial)
            if self.controller:
                self.controller.request_stop('记录失败: ' + self.error)
        finally:
            try:
                self.quality = inspect_quality(self.path, self.cfg, self.camera_start,
                                               self.cameras.counter_snapshot(), self.error)
                with h5py.File(self.path, 'r+') as f:
                    f.attrs['quality_json'] = json.dumps(self.quality, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.id.get_vfd_handle())
            except Exception as e:
                self.quality = {'issues': ['质量检查失败: ' + str(e)], 'fatal_error': self.error}
            self.done.set()

    def drain_raw(self, f, limit=240):
        # Resize each dataset once for the batch. Bound the batch so sustained
        # 120 Hz arrivals cannot monopolize the writer and starve image pairing.
        batch = []
        for _ in range(limit):
            try:
                batch.append(self.raw.get_nowait())
            except queue.Empty:
                break
        if not batch:
            return 0
        fields = {key: ('float64' if key in ('t', 't_send', 'state_times', 'leader_times') else 'float32')
                  for key in ('t', 't_send', 'state', 'action', 'leader', 'state_times', 'leader_times')}
        if 'leader_hold' in batch[0]:
            fields.update(leader_hold='bool', leader_link_response='float64')
        if 'leader_raw' in batch[0]:
            fields.update(leader_raw='float32', gripper_target_saturated='bool')
        if 'network_rtt_ms' in batch[0]:
            fields.update(network_rtt_ms='float64', network_clock_uncertainty_ms='float64')
        if 'base_cmd' in batch[0] and self.cfg.get('base_command_control_stream'):
            # 默认关闭。开着的时候实测 LubanCat 的 RPC 应答尾部从 max 4.95 ms 涨到 24.78 ms，
            # ARM 的控制周期跟着晚同样多（max 10.77 → 25.15 ms），还会把指令顶过 25 ms 时效
            # 门限导致跟随停止。训练要的是每帧那列 base/command（和图像对齐），不是这个全速流。
            # control.py puts both keys on every sample once the base link is enabled,
            # exactly because this picks the columns from the first sample of the batch.
            fields.update(base_cmd='float32', base_cmd_t='float64')
        for key, dtype in fields.items():
            source_key = 'gripper_saturated' if key == 'gripper_target_saturated' else key
            self.append_batch(f, 'control/'+key, [sample[source_key] for sample in batch], dtype)
        return len(batch)


def inspect_quality(path, cfg, camera_start=None, camera_end=None, error=None):
    report = {'issues': [], 'warnings': [], 'cameras': {}, 'fatal_error': error}
    frame_interval_limit = 1.8 / cfg['fps']
    with h5py.File(path) as f:
        if f.attrs.get('operator_discarded', False):
            report['operator_discarded'] = True
            report['issues'].append('操作员按 Backspace 作废本条')
        pairing_dropped = json.loads(f.attrs.get('camera_pairing_dropped_json', '{}'))
        if any(pairing_dropped.values()):
            report['pairing_unmatched_frames'] = pairing_dropped
            report['issues'].append('相机时间戳配对丢弃无法匹配的帧: ' + str(pairing_dropped))
        n = len(f.get('action', []))
        report['frames'] = n
        if error:
            report['issues'].append('异常中止: ' + error)
        if n < 2:
            report['issues'].append('少于两帧')
        for c in cfg['cameras']:
            name = c['name']
            base = 'timing/' + name + '/'
            ids = f[base + 'frame_number'][:] if base + 'frame_number' in f else np.array([])
            ts = f[base + 'arrival_monotonic'][:] if base + 'arrival_monotonic' in f else np.array([])
            delta = np.diff(ids)
            row = {'selected_frames': len(ids), 'selection_skipped': int(np.maximum(delta - 1, 0).sum()),
                   'reused': int((delta == 0).sum()), 'backwards': int((delta < 0).sum()),
                   'arrival_gaps': int((np.diff(ts) > frame_interval_limit).sum())}
            continuous_capture = False
            if base + 'capture_monotonic' in f:
                capture = f[base + 'capture_monotonic'][:]
                capture_intervals = np.diff(capture)
                row['capture_gaps'] = int((capture_intervals > frame_interval_limit).sum())
                row['camera_clock_backwards'] = int((capture_intervals <= 0).sum())
                valid_timing = (len(capture) == len(ts) == len(ids)
                                and np.isfinite(capture).all() and np.isfinite(ts).all())
                if valid_timing:
                    latency = (ts - capture) * 1000
                    row['frame_to_arrival_ms'] = metrics(latency)
                    valid_timing = not (np.any(latency > 100) or np.any(latency < -1))
                if base + 'clock_global' in f:
                    clock_flags = f[base + 'clock_global'][:]
                    valid_timing = valid_timing and len(clock_flags) == len(capture) and bool(np.all(clock_flags))
                if not valid_timing or row['camera_clock_backwards']:
                    report['issues'].append(name + ' 相机时钟或传输延迟异常')
                if row['capture_gaps']:
                    report['issues'].append('%s: 原始采集间隔异常%d次' % (name, row['capture_gaps']))
                continuous_capture = (valid_timing and len(capture) == n and n >= 2
                                      and not row['capture_gaps'] and not row['camera_clock_backwards'])
            if camera_start and camera_end:
                row['device_frames_skipped'] = camera_end[name]['skipped'] - camera_start[name]['skipped']
                row['device_counter_backwards'] = camera_end[name]['backwards'] - camera_start[name]['backwards']
            report['cameras'][name] = row
            if len(ids) != n:
                report['issues'].append(name + ' 图像/动作条数不一致')
            lost_or_repeated = any(row.get(k, 0) for k in (
                'selection_skipped', 'reused', 'backwards', 'device_frames_skipped', 'device_counter_backwards'))
            arrival_only = (row['arrival_gaps'] and continuous_capture and not lost_or_repeated
                            and not pairing_dropped.get(name) and not error)
            if arrival_only:
                report['warnings'].append('%s: 到达间隔抖动%d次，原始帧号及采集间隔连续' %
                                          (name, row['arrival_gaps']))
            if lost_or_repeated or (row['arrival_gaps'] and not arrival_only):
                report['issues'].append('%s: 设备漏帧%d，对齐跳号%d，复用%d，倒退%d，到达间隔异常%d' %
                                        (name, row.get('device_frames_skipped', 0), row['selection_skipped'], row['reused'],
                                         row['backwards'], row['arrival_gaps']))
        keys = ['timing/' + c['name'] + '/capture_monotonic' for c in cfg['cameras']]
        if not all(k in f for k in keys):
            keys = ['timing/' + c['name'] + '/arrival_monotonic' for c in cfg['cameras']]
        if n and all(k in f and len(f[k]) == n for k in keys):
            skew = np.ptp(np.stack([f[key][:] for key in keys]), axis=0)
            report['camera_pair_skew_ms'] = metrics(skew * 1000)
            if np.any(skew > cfg.get('max_camera_skew_ms', 25) / 1000):
                report['issues'].append('相机组对齐时间差超过设定阈值')
            ts = f[keys[0]][:]
            if n > 1 and ts[-1] > ts[0]:
                report['measured_fps'] = (n - 1) / (ts[-1] - ts[0])
                if abs(report['measured_fps'] - cfg['fps']) > .5:
                    report['issues'].append('平均采样率偏离设定超过 0.5 FPS')
        if n and 'timing/anchor_monotonic' in f and 'timing/action_sent_monotonic' in f:
            delta = (f['timing/anchor_monotonic'][:] - f['timing/action_sent_monotonic'][:]) * 1000
            report['image_passive_sample_skew_ms' if f.attrs.get('diagnostic', False) else 'image_action_skew_ms'] = metrics(delta)
            if np.any(delta < 0) or np.any(delta > cfg.get('max_image_action_skew_ms', 20)):
                report['issues'].append('图像-动作时间差超过设定阈值')
            if 'timing/state_source_monotonic' in f:
                source = np.asarray(f['timing/state_source_monotonic'])
                age = (f['timing/anchor_monotonic'][:] - source.min(axis=1)) * 1000
                report['image_feedback_source_age_ms'] = metrics(age)
                if np.any(age < 0) or np.any(age > 25):
                    report['issues'].append('图像-关节反馈时间差超过 25 ms')
        if n and 'timing/write_monotonic' in f:
            delta = (f['timing/write_monotonic'][:] - f['timing/anchor_monotonic'][:]) * 1000
            report['frame_to_write_ms'] = metrics(delta)
        if 'control/t' in f:
            deltas = np.diff(f['control/t'][:])
            gaps = int((deltas > 1.8 / cfg['control_hz']).sum())
            report['control_timing_gaps'] = gaps
            if gaps or np.any(deltas <= 0):
                report['issues'].append('控制样本间隔异常 %d 次' % gaps)
        if 'control/leader_hold' in f:
            report['leader_silent_hold_samples'] = int(f['control/leader_hold'][:].sum())
            ages = (f['control/t'][:] - f['control/leader_link_response'][:]) * 1000
            report['leader_link_response_age_ms'] = metrics(ages)
            if np.any(ages > 500):
                report['issues'].append('主臂在线回复超时')
        if 'control/network_rtt_ms' in f:
            report['network_command_ack_rtt_ms'] = metrics(f['control/network_rtt_ms'][:])
            uncertainty = f['control/network_clock_uncertainty_ms'][:]
            report['network_clock_uncertainty_ms'] = metrics(uncertainty)
            if np.any(uncertainty > cfg.get('clock_uncertainty_limit_ms', 2.5)):
                report['issues'].append('网络时钟映射误差界超过阈值')
        if 'control/gripper_target_saturated' in f:
            report['gripper_target_saturated_samples'] = int(f['control/gripper_target_saturated'][:].sum())
        if 'base/command' in f:
            # 底盘手柄指令：缺失帧和超龄帧各算一条 issue（存的是归一化手柄量 u，不是实测速度）。
            command = np.asarray(f['base/command'][:], dtype=float)
            present = np.isfinite(command).all(axis=1)
            report['base_command_frames'] = int(len(command))
            report['base_command_frames_missing'] = int((~present).sum())
            stale = 0
            if 'timing/base_command_monotonic' in f and 'timing/control_monotonic' in f:
                stamps = np.asarray(f['timing/base_command_monotonic'][:], dtype=float)
                control = np.asarray(f['timing/control_monotonic'][:], dtype=float)
                if len(stamps) == len(control):
                    ages = (control - stamps) * 1000
                    usable = present & np.isfinite(ages)
                    if usable.any():
                        # metrics() 不能见 NaN：状态报告用 allow_nan=False 写盘。
                        report['base_command_age_ms'] = metrics(ages[usable])
                    stale = int((usable & (ages > cfg.get('base_command_max_age_s', .3) * 1000)).sum())
                    report['base_command_frames_stale'] = stale
            if report['base_command_frames_missing']:
                report['issues'].append('底盘手柄指令缺失 %d 帧（共 %d 帧）' %
                                        (report['base_command_frames_missing'], len(command)))
            if stale:
                report['issues'].append('底盘手柄指令超龄 %d 帧（阈值 %.0f ms）' %
                                        (stale, cfg.get('base_command_max_age_s', .3) * 1000))
        if n and (not np.isfinite(f['action'][:]).all() or not np.isfinite(f['observations/qpos'][:]).all()):
            report['issues'].append('动作/状态有 NaN 或 Inf')
    return report


def metrics(values):
    if not len(values):
        return {}
    return {'p50': float(np.percentile(values, 50)), 'p95': float(np.percentile(values, 95)),
            'max': float(np.max(values))}
