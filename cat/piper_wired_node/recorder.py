"""Bounded-memory episode writer; partial/aborted files are never training episodes."""
from contextlib import ExitStack, contextmanager
import datetime
import gc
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
    cv2 = None  # LubanCat writes sensor-native JPEG bytes, without decoding.
try:
    import h5py
except ImportError:
    import native_hdf5 as h5py
import numpy as np
from camera_roles import camera_manifest, stored_image_attributes
from camera_usb import require_usb3
from storage import require_storage
from link_timing import timing as link_timing


_recording_gc_lock = threading.Lock()
_active_cat_recordings = 0
_restore_automatic_gc = False
MAX_FEEDBACK_AGE = .025
MIN_FREE_RECORDING_BYTES = 128 * 1024 * 1024
# The acquisition cutoff is independent of the stricter training/export check.
CONTROL_SAMPLE_MAX_AGE = .05
CONTROL_SAMPLE_STARTUP = 2.0
ABORT_VIDEO_FINISH_S = 3.0  # Best effort only, on the writer thread after any control stop.


class QualityAbort(RuntimeError):
    """Abort the episode only. Camera, control and storage failures remain fatal."""


@contextmanager
def _hardware_output(cfg, f):
    """Keep encoder errors local to this episode. Storage errors propagate."""
    try:
        from hardware_hevc import HardwareHEVC, HardwareVideoError, hardware_enabled
    except ImportError as error:
        raise QualityAbort('LubanCat 硬件编码模块不可用：' + str(error)) from error
    try:
        if not hardware_enabled(cfg):
            raise QualityAbort('LubanCat 硬件编码配置与采集模式不符')
        writer = HardwareHEVC(cfg)
        try:
            writer.start(f)
            yield writer
        except BaseException:
            # A teardown fault must not downgrade an earlier disk or camera error.
            try:
                writer.close()
            except HardwareVideoError:
                pass
            raise
        else:
            writer.close()
    except HardwareVideoError as error:
        raise QualityAbort('LubanCat H.265 硬件编码失败：' + str(error)) from error


MAX_REPLACED_PICTURES = 3     # per camera; more than this is not training data


def describe_repairs(repairs):
    """One line per camera, for the operator and the quality report."""
    lines = []
    for name, row in repairs.items():
        replaced = [n + 1 for n in row['replaced']]
        if replaced:
            lines.append('%s 第 %s 帧图像损坏，已用相邻的一帧代替，共 %d 帧' %
                         (name, '、'.join(map(str, replaced)), len(replaced)))
        # A damaged picture that stopped the encoder accounts for its restarts.
        elif row['restarts']:
            lines.append('%s 视频编码在第 %s 帧中断，已自动恢复，画面没有缺失' %
                         (name, '、'.join(str(n + 1) for n in row['restarts'])))
    return lines


def mark_arm_drops(report, dropped):
    # ARM transmits a cumulative counter with SAMPLES/FINISH. Merge it once,
    # even when both sides independently report the same overflow.
    previous = report.get('arm_dropped_control_samples', 0)
    if dropped <= previous:
        return
    report['arm_dropped_control_samples'] = dropped
    report['dropped_control_samples'] = report.get('dropped_control_samples', 0) + dropped - previous
    report['issues'].append('ARM 样本队列已满，丢弃 %d 条控制样本，禁止训练导出' % dropped)


def measured_fps(stamps):
    if len(stamps) < 2 or not np.isfinite(stamps).all() or np.any(np.diff(stamps) <= 0):
        raise QualityAbort('图像时间戳无效或未严格递增，无法计算帧率')
    value = (len(stamps) - 1) / float(stamps[-1] - stamps[0])
    if not np.isfinite(value) or value <= 0:
        raise QualityAbort('无效的实测帧率')
    return value


def clock_limit_ms(cfg):
    value = cfg.get('clock_uncertainty_limit_ms', 2.5)
    if cfg.get('connection_profile') == 'wifi':
        return max(value, link_timing('wifi')['clock_uncertainty'] * 1000)
    return value


def classify_control_sample_age(sample_age, hard_sample_age):
    """Return ok/stale or abort the recording at the selected link's cutoff."""
    if not np.isfinite(sample_age) or sample_age < 0:
        raise QualityAbort('图像与控制样本时间戳无效')
    if sample_age <= CONTROL_SAMPLE_MAX_AGE:
        return 'ok'
    if not hard_sample_age:
        raise QualityAbort('图像与控制样本间隔超过 50 ms')
    if sample_age > hard_sample_age:
        raise QualityAbort('图像与控制样本间隔超过 %.0f ms，样本通道中断' % (hard_sample_age * 1000))
    return 'stale'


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



def feedback_replacements(anchors, chosen_times, recorded_times):
    """Select a fresher complete feedback sample whose packets precede each frame."""
    valid = np.flatnonzero(np.isfinite(recorded_times).all(axis=1))
    if not len(valid):
        return valid, valid
    history = recorded_times[valid]
    order = np.argsort(history.max(axis=1), kind='stable')
    latest = history.max(axis=1)[order]
    # Index by the newest constituent packet, then prioritize the snapshot
    # whose oldest packet is freshest among snapshots eligible for this frame.
    best_oldest = np.maximum.accumulate(history.min(axis=1)[order])
    eligible = np.searchsorted(latest, anchors, side='right') - 1
    rows = np.flatnonzero(eligible >= 0)
    best = best_oldest[eligible[rows]]
    current = chosen_times[rows]
    invalid = ~np.isfinite(current).all(axis=1) | (current.max(axis=1) > anchors[rows])
    better = invalid | (best > current.min(axis=1))
    replace = better & (anchors[rows] - best <= MAX_FEEDBACK_AGE)
    winners = np.searchsorted(best_oldest, best[replace])
    return rows[replace], valid[order[winners]]


def realign_recorded_feedback(f):
    anchors = f['timing/anchor_monotonic'][:]
    chosen = f['timing/state_source_monotonic'][:]
    history = f['control/state_times'][:]
    rows, sources = feedback_replacements(anchors, chosen, history)
    f.attrs['observation_feedback_alignment'] = 'latest_complete_at_or_before_image'
    if not len(rows):
        return
    values = f['observations/qpos'][:]
    values[rows] = f['control/state'][:][sources]
    chosen[rows] = history[sources]
    f['observations/qpos'][:] = values
    f['timing/state_source_monotonic'][:] = chosen
    f.attrs['feedback_realigned_frames'] = len(rows)


def require_recording_space(path):
    stat = os.statvfs(path)
    if stat.f_bavail * stat.f_frsize < MIN_FREE_RECORDING_BYTES:
        raise RuntimeError('LubanCat 磁盘剩余不足 128 MiB，已停止写入，请先归档采集数据')


@contextmanager
def _pause_automatic_gc_during_capture():
    """Keep cyclic GC pauses out of the process that drains the camera pipes."""
    global _active_cat_recordings, _restore_automatic_gc
    with _recording_gc_lock:
        if _active_cat_recordings == 0:
            _restore_automatic_gc = gc.isenabled()
            gc.disable()
        _active_cat_recordings += 1
    try:
        yield
    finally:
        with _recording_gc_lock:
            _active_cat_recordings -= 1
            if _active_cat_recordings == 0 and _restore_automatic_gc:
                # Reclaim the episode's cyclic garbage here, at a known moment after the
                # file is closed, instead of letting the first automatic full collection
                # land on the next START command while frames are being recorded.
                gc.collect()
                gc.enable()


def _sync_episode_file(f, cfg):
    """Make the episode durable, then drop its already-written pages from the page cache.

    On LubanCat a 720p recording streams ~25 MB/s of JPEG into the file.  Leaving those
    clean pages cached pushes the executable/library pages of the capture processes
    (python, libjpeg, libc) out of memory; the next frame then major-faults behind the
    eMMC write queue and every camera stalls for 40-90 ms at once.  The recorder never
    reads these pages back while recording, so evicting them right after fsync is free.
    """
    f.flush()
    handle = f.id.get_vfd_handle()
    os.fsync(handle)
    if cfg.get('recording_host') == 'cat':
        try:
            os.posix_fadvise(handle, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


class CameraPairer:
    """Consume capture buffers in order, never duplicating an image."""
    def __init__(self, names, started, fps, max_skew_s):
        self.names, self.started = names, started
        self.period, self.max_skew = 1/fps, max_skew_s
        self.last = {name: None for name in names}
        self.dropped = {name: 0 for name in names}
        self.initialized = False
        # Three or more cameras: time of the frame before the next one of each
        # view, and frames still to discard so all views stay in the same slot.
        self.previous = {name: None for name in names}
        self.owed = {name: 0 for name in names}

    def keep_slot(self, available):
        """Follow a frame one camera really lost by skipping its partners.

        Three free-running cameras can sit two thirds of a period apart, so the
        skew limit alone accepts a group shifted by one frame and would keep
        that shift for the rest of the episode. Return False to wait for more.
        """
        while True:
            for name, items in zip(self.names, available):
                while self.owed[name] and items:
                    frame = items.pop(0)
                    self.last[name], self.previous[name] = frame['number'], frame['t']
                    self.dropped[name] += 1
                    self.owed[name] -= 1
            if not all(available):
                return False
            # 53 ms at 30 fps: driver stamps move by 4 ms, a lost frame by 33.
            lost = [0 if self.previous[name] is None else
                    max(0, int((items[0]['t']-self.previous[name])/self.period + .4)-1)
                    for name, items in zip(self.names, available)]
            if not any(lost):
                return True
            for name, items, count in zip(self.names, available, lost):
                self.owed[name] = max(lost)-count
                if count:
                    self.previous[name] = items[0]['t']-self.period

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
                def stamps_of(choice):
                    return [anchor['t']]+[available[i+1][index]['t'] for i,index in enumerate(choice)]
                # One late stamp must not pick a looser grouping for the whole
                # episode: judge each choice on the preceding frames as well.
                history = [[frame['t'] for frame in buffers[name]] for name in self.names]
                def score(choice):
                    stamps = stamps_of(choice)
                    ends = [times.index(t)+1 for times, t in zip(history, stamps)]
                    depth = min(min(ends), 15)
                    rows = [times[end-depth:end] for times, end in zip(history, ends)]
                    spreads = sorted(max(row)-min(row) for row in zip(*rows))
                    return spreads[depth//2], sum(abs(t-anchor['t']) for t in stamps)
                choice = min(itertools.product(*candidates), key=score)
                stamps = stamps_of(choice)
                if max(stamps)-min(stamps) <= self.max_skew:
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
            if not self.keep_slot(available):
                return None
            selected = tuple(items[0] for items in available)
            stamps = [frame['t'] for frame in selected]
            if max(stamps)-min(stamps) <= self.max_skew:
                if not all(frame['clock_valid'] for frame in selected):
                    raise RuntimeError('相机组时间戳无效，禁止采集')
                for name, frame in zip(self.names, selected):
                    self.last[name], self.previous[name] = frame['number'], frame['t']
                return selected
            earliest = min(range(len(available)), key=lambda i: available[i][0]['t'])
            frame = available[earliest].pop(0)
            self.last[self.names[earliest]] = frame['number']
            self.previous[self.names[earliest]] = frame['t']
            self.dropped[self.names[earliest]] += 1
        return None


def group_anchor(frames):
    """Midpoint of the earliest and latest exposure in one camera group.

    Each view's capture time strictly increases, so this does as well.
    """
    stamps = [frame['t'] for frame in frames]
    return (min(stamps) + max(stamps)) / 2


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
            if hasattr(ds, 'write_jpeg_rows'):
                # The native backend keeps each JPEG as one opaque row, even
                # when several JPEGs have the same byte length.
                ds.write_jpeg_rows(start, values)
            else:
                # h5py may broadcast equal-size VLEN arrays as a 2-D matrix.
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
        if cfg.get('recording_host') == 'cat':
            require_recording_space('/home/cat/Piper网线遥操数据')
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
        self.dropped_samples = 0
        self.arm_dropped_samples = 0
        self.timeline = None
        self.seal = threading.Event()
        self.sealed_key = None
        self.video_notice = None      # shown in the ARM window while recording
        self.error, self.path, self.frames = None, None, 0
        self.abort_reason = None
        self.quality_only = False
        self.abort_quality_only = False
        self.discard_requested = False
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def append_raw(self, sample):
        if not self.stop.is_set():
            try:
                self.raw.put_nowait(sample)
            except queue.Full:
                self.dropped_samples += 1

    def finish(self, reason=None, quality_only=False):
        # A late recording error must not replace a previously reported control fault.
        if not getattr(self, 'abort_reason', None) or (reason and not quality_only and self.abort_quality_only):
            self.abort_reason = reason
            self.abort_quality_only = quality_only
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
        try:
            if self.cfg.get('recording_host') == 'cat':
                with _pause_automatic_gc_during_capture():
                    self._record()
            else:
                self._record()
        finally:
            self.done.set()

    def flush_frame_batch(self, root, f, batch):
        if self.cfg.get('recording_host') == 'cat' and batch.count:
            try:
                require_recording_space(root)
            except RuntimeError:
                self.frames -= batch.count
                raise
        batch.flush(f)

    def sample_diagnostics(self, anchor, sample):
        """Add timing context without interfering with abort handling."""
        try:
            history = list(getattr(self.controller, 'history', None) or ())
            newest = history[-1] if history else None
            return ('（诊断: 图像 t=%.3f；配到 t=%.3f t_send=%.3f；缓冲 %d 条；最新 t=%s t_send=%s；已写 %d 帧）'
                    % (anchor['t'], sample.get('t', sample['t_send']), sample['t_send'], len(history),
                       ('%.3f' % newest['t']) if newest else '无',
                       ('%.3f' % newest['t_send']) if newest else '无', self.frames))
        except Exception as error:                      # 诊断本身绝不能把中止搞砸
            return '（诊断不可用: %s）' % error

    def _record(self):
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
        hard_sample_age = link_timing(self.cfg.get('connection_profile'))['control_sample_hard_age']
        stale_samples, max_sample_age = 0, 0.0
        startup_at = time.monotonic()
        skipped = 0
        first_anchor_delay = None
        created = False
        stop_relayed = False
        camera_end = None
        public_config = self.cfg.copy()
        if self.cfg.get('connection_profile') == 'wifi':
            public_config['clock_uncertainty_limit_ms'] = clock_limit_ms(self.cfg)
        native_mjpeg = all(cam.get('pixel_format') == 'MJPG' for cam in self.cfg['cameras'])
        hardware = native_mjpeg and self.cfg.get('recording_codec') == 'rk3588_mpp'
        if native_mjpeg:
            public_config['camera_backend'] = ('remote_v4l2_mjpeg_rk3588_hevc' if hardware
                                               else 'remote_v4l2_mjpeg_passthrough')
        if self.cfg.get('recording_host')=='cat':
            relative = Path(self.cfg['data_root']).relative_to('/home/cat/Piper网线遥操数据')
            public_config.update(storage_host='nvidia',data_root=str(Path('/mnt/piper_cat')/relative))
        try:
            require_storage(self.cfg)
            root.mkdir(parents=True, exist_ok=True)
            if self.cfg.get('recording_host') == 'cat':
                require_recording_space(root)
            started_wall = datetime.datetime.now().astimezone()
            if self.cfg.get('record_requested_wall'):
                requested_wall = datetime.datetime.fromisoformat(self.cfg['record_requested_wall'])
                elapsed = max(0.0, self.started - self.cfg['record_requested_monotonic'])
                started_wall = requested_wall + datetime.timedelta(seconds=elapsed)
            with h5py.File(partial, 'x') as f, ExitStack() as outputs:
                created = True
                if not self.diagnostic and getattr(self.controller, 'local_can', False) is True:
                    try:
                        from can_timeline import CanTimeline
                    except ImportError as error:
                        raise QualityAbort('缺少 Cat 本地 CAN 录制模块，请同步更新') from error
                    self.timeline = outputs.enter_context(CanTimeline())
                    if self.cfg.get('base_command_source') == 'cat_local':
                        self.timeline.enable_local_base(f)
                if self.episode_id is not None:
                    f.attrs['episode_id'] = self.episode_id
                f.attrs['quality_checked'] = False
                f.attrs['image_action_export_limit_ms'] = self.cfg.get('max_image_action_skew_ms', 20)
                f.attrs['control_sample_age_limit_s'] = CONTROL_SAMPLE_MAX_AGE
                f.attrs['control_sample_hard_age_s'] = hard_sample_age or CONTROL_SAMPLE_MAX_AGE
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
                                'image_encoding': ('MJPEG, camera-encoded JPEG frames, device-defined quality'
                                                   if native_mjpeg else 'JPEG of RGB8, quality 95; cv2 decode is BGR'),
                                'time_alignment': 'global camera frame time mapped to host monotonic; both buffers consumed in order; timestamp-bounded one-to-one pairing; skipped unmatched frames counted; latest preceding command; no hardware exposure sync',
                                'camera_pairing_version': 'buffered_timestamp_v2'})
                f.attrs['storage_write_batch_frames'] = 3
                f.attrs['connection_profile'] = self.cfg.get('connection_profile','ethernet')
                f.attrs['recording_host'] = self.cfg.get('recording_host','arm')
                if self.cfg.get('transport'):
                    f.attrs.update({'transport': self.cfg['transport'],
                        'camera_backend': public_config['camera_backend'],
                        'action_semantics': ('DIAGNOSTIC: zeros, no commands sent' if self.diagnostic else
                            'quantized absolute targets enqueued on LubanCat SocketCAN; remote enqueue timestamp mapped to ARM; not a motor response timestamp'),
                        'state_semantics': 'LubanCat measured feedback; kernel RX timestamp mapped into ARM monotonic time',
                        'time_alignment': 'V4L2 kernel monotonic capture timestamps mapped over selected direct link; no hardware exposure synchronization; bounded one-to-one buffered pairing',
                        'clock_uncertainty_limit_ms': clock_limit_ms(self.cfg)})
                if self.cfg.get('recording_host')=='cat':
                    f.attrs.update(time_alignment='LubanCat-local V4L2 capture and disk write; ARM control timestamps mapped into LubanCat monotonic clock; no hardware exposure synchronization',
                                   image_transport='local capture to local disk; network preview may skip frames')
                if self.timeline is not None:
                    f.attrs.update(local_can_version=1,
                        action_alignment='latest real CAN submission at or before earliest capture, checked against each view',
                        action_semantics='Quantized joint and gripper targets from successful local SocketCAN batches',
                        state_semantics='Measured follower angles and gripper width from local CAN RX packets',
                        observation_feedback_alignment='latest_local_packet_per_group_at_or_before_anchor',
                        anchor_semantics='midpoint of the earliest and latest capture in the camera group',
                        time_alignment='Cat monotonic V4L2, CAN RX and completed enqueue. Host input joined by exact Cat enqueue timestamp.',
                        control_semantics='ARM intent and diagnostic samples. target_backfilled rows never reached CAN. Training action and observations/qpos come from local_can.',
                        local_can_payload='feedback: 8 bytes per CAN ID. commands: 0x155 first 32 bytes or 0x15a all 56 bytes including gripper.')
                if self.timeline is not None and self.cfg.get('independent_recording'):
                    f.attrs.update(recording_mode='cat_independent_v1',
                                   leader_semantics='No host trajectory or control samples stored')
                writer = None
                if hardware:
                    # Identify the format even if importing/starting the encoder fails.
                    f.attrs.update(archive_format='piper_hevc_mp4_v1', archive_encoder='rk3588_mpp',
                                   recording_aborted=False, video_finalized=False)
                    writer = outputs.enter_context(_hardware_output(self.cfg, f))
                    f.attrs.update(camera_backend=public_config['camera_backend'],
                                   write_monotonic_semantics='HDF5 action and timing batch written. '
                                   'HEVC video is asynchronous and finalized before episode publication.')
                for name_ in cam_names:
                    key = 'observations/images/' + name_
                    if writer is not None:
                        dataset = f[key]
                    else:
                        dataset = f.create_dataset(key, (0,), maxshape=(None,),
                                                   dtype=h5py.vlen_dtype(np.dtype('uint8')))
                    camera=next(c for c in self.cfg['cameras'] if c['name']==name_)
                    dataset.attrs.update(stored_image_attributes(camera))
                    dataset.attrs.update(capture_width=self.cfg['width'],capture_height=self.cfg['height'],capture_fps=self.cfg['fps'])
                    profile=camera.get('rgb_profiles',{}).get('%dx%d_%d' % (self.cfg['width'],self.cfg['height'],self.cfg['fps']))
                    if profile:
                        dataset.attrs['rgb_intrinsics_json']=json.dumps(profile)
                f.attrs['camera_roles_json']=json.dumps(camera_manifest(self.cfg),ensure_ascii=False)
                last_pair_at = time.monotonic()
                while not self.stop.is_set() and not self.seal.is_set():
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
                    # Image pairing does not wait for ARM metadata.
                    cutoff = min(frame['t'] for frame in pair)
                    anchor_t = anchor['t']
                    if self.timeline is not None:
                        # Free-running cameras keep a random phase, up to half
                        # a period apart. Centre the measured state on the group
                        # so a late view is not charged the whole phase offset.
                        anchor_t = group_anchor(pair)
                        sample = self.timeline.sample_before(anchor_t, cutoff)
                        self.timeline.flush_packets(f)
                        ready = sample is not None
                        if not ready and self.frames:
                            raise QualityAbort('Cat 本地 CAN 记录缺少图像之前的有效样本')
                    else:
                        live_from = getattr(self.controller, 'live_from', float('-inf'))
                        ready = live_from is not None and cutoff >= live_from
                    if not ready:
                        if time.monotonic() - startup_at > CONTROL_SAMPLE_STARTUP:
                            raise QualityAbort('录制启动 2 秒内没有与图像匹配的实时控制样本')
                        skipped += 1
                        time.sleep(.001)
                        continue
                    if first_anchor_delay is None:
                        first_anchor_delay = max(0., float(anchor_t - self.started))
                    if self.diagnostic and self.controller is None:
                        sample = {'t': anchor['t'], 't_send': anchor['t'], 'state': np.zeros(7),
                                  'action': np.zeros(7), 'leader': np.zeros(7),
                                  'state_times': np.full(4, anchor['t']), 'leader_times': np.full(4, anchor['t'])}
                    elif self.timeline is None:
                        try:
                            sample = self.controller.sample_before(cutoff)
                        except QualityAbort:
                            self.flush_frame_batch(root, f, batch)
                            raise
                    # t_send is CAN enqueue time. Preserve the original t for a
                    # separate cycle-to-enqueue statistic on every transport.
                    sample_age = anchor_t - sample['t_send']
                    try:
                        if self.timeline is not None:
                            stale_samples += sample_age > CONTROL_SAMPLE_MAX_AGE
                        else:
                            stale_samples += classify_control_sample_age(sample_age, hard_sample_age) == 'stale'
                    except QualityAbort as error:
                        # Preserve the last one or two previously valid rows
                        # for inspection in the aborted file.
                        self.flush_frame_batch(root, f, batch)
                        raise QualityAbort(str(error) + self.sample_diagnostics(anchor, sample))
                    max_sample_age = max(max_sample_age, sample_age)
                    batch.append('timing/control_sample_age', sample_age, 'float64')
                    batch.append('timestamp', self.frames / self.cfg['fps'], 'float64')
                    batch.append('timing/anchor_monotonic', anchor_t, 'float64')
                    batch.append('timing/action_sent_monotonic', sample['t_send'], 'float64')
                    batch.append('timing/state_source_monotonic', sample['state_times'], 'float64')
                    batch.append('observations/qpos', sample['state'], 'float32')
                    batch.append('action', sample['action'], 'float32')
                    if self.timeline is not None:
                        batch.append('timing/action_cutoff_monotonic', cutoff, 'float64')
                    if self.timeline is None:
                        batch.append('timing/control_command_ack_lag', sample['t_send'] - sample['t'], 'float64')
                        batch.append('timing/control_monotonic', sample['t'], 'float64')
                        batch.append('timing/leader_source_monotonic', sample['leader_times'], 'float64')
                        if 'leader_hold' in sample:
                            batch.append('timing/leader_hold', sample['leader_hold'], 'bool')
                            batch.append('timing/leader_link_response', sample['leader_link_response'], 'float64')
                        batch.append('leader/qpos', sample['leader'], 'float32')
                        if 'leader_raw' in sample:
                            batch.append('leader/raw_qpos', sample['leader_raw'], 'float32')
                            batch.append('timing/gripper_target_saturated', sample['gripper_saturated'], 'bool')
                        append_base_command(batch, sample, f, self.frames == 0)
                    for name_, frame in zip(cam_names, pair):
                        if native_mjpeg and ('jpeg' not in frame or frame.get('capture_pixel_format') != 'MJPG'):
                            raise QualityAbort('缺少相机原生 MJPEG 帧')
                        if writer is not None:
                            writer.append(name_, frame['jpeg'])
                        elif 'jpeg' in frame:
                            batch.image(name_, np.frombuffer(frame['jpeg'], dtype=np.uint8))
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
                            if native_mjpeg:
                                ds.attrs['capture_pixel_format'] = 'MJPG'
                            for key in ('usb_speed_mbps', 'usb_path', 'usb_serial', 'factory_serial'):
                                if key == 'factory_serial' and native_mjpeg:
                                    continue
                                if frame.get(key) is not None:
                                    # Actual connection details must never overwrite the
                                    # immutable configured identity/role manifest.
                                    ds.attrs[key if key=='usb_speed_mbps' else 'capture_'+key] = frame[key]
                    self.frames += 1
                    last_anchor, last_other = anchor['number'], other['number']
                    if batch.count >= 3:
                        require_storage(self.cfg)
                        self.drain_raw(f)
                        self.flush_frame_batch(root, f, batch)
                        if writer is not None:
                            writer.drain(f)
                            self.video_notice = '；'.join(describe_repairs(writer.repairs())) or None
                        if time.monotonic() - last_sync >= 1:
                            _sync_episode_file(f, self.cfg)
                            last_sync = time.monotonic()
                # Exclude preview-only frames arriving during MP4 finalization.
                if writer is not None or self.timeline is not None:
                    camera_end = self.cameras.counter_snapshot()
                if self.timeline is not None:
                    self.timeline.receive()
                    self.timeline.flush_packets(f, final=True)
                    self.timeline.close()
                    if self.seal.is_set():
                        # Freeze the image boundary first. ARM continues to
                        # supply final metadata until FINISH in the same stream.
                        self.sealed_key = self.timeline.final_key()
                        if not self.stop.wait(2.):
                            self.finish('主机未确认最后一帧的辅助数据', quality_only=True)
                if writer is not None:
                    # ARM has already stopped for an external control fault.
                    # Signal Cat before doing any optional video recovery.
                    if self.abort_reason and not self.abort_quality_only and self.controller:
                        self.controller.request_stop('记录失败: ' + str(self.abort_reason))
                        stop_relayed = True
                # Keep the final one/two rows on Space, stop, or short diagnostics.
                require_storage(self.cfg)
                self.flush_frame_batch(root, f, batch)
                while self.drain_raw(f):
                    pass
                f.attrs['camera_pairing_dropped_json'] = json.dumps(pairer.dropped)
                f.attrs['operator_discarded'] = self.discard_requested
                if not self.abort_reason and self.frames < 2 and not self.discard_requested:
                    raise QualityAbort('不足两帧，未保存为训练数据')
                if writer is not None and self.frames:
                    require_recording_space(root)
                    if self.abort_reason:
                        # An external abort can leave a perfectly aligned prefix.
                        # Seal it for diagnostics only. Never publish it as complete.
                        writer.finish(f, self.frames, deadline=time.monotonic() + ABORT_VIDEO_FINISH_S)
                    else:
                        writer.drain(f)
                        writer.finish(f, self.frames)
                    f.attrs['video_finalized'] = True
                    repairs = writer.repairs()
                    if repairs:
                        f.attrs['video_repairs_json'] = json.dumps(repairs)
                        self.video_notice = '；'.join(describe_repairs(repairs))
                if self.abort_reason:
                    raise (QualityAbort if self.abort_quality_only else RuntimeError)(self.abort_reason)
                if writer is not None and not self.frames:
                    raise QualityAbort('没有可封装的 H.265 视频帧')
                if self.timeline is not None and not self.discard_requested:
                    self.timeline.realign_late(f)
                    if self.timeline.late:
                        ages = f['timing/control_sample_age'][:]
                        max_sample_age = float(ages.max())
                        stale_samples = int((ages > CONTROL_SAMPLE_MAX_AGE).sum())
                    self.timeline.join_local_base(f)
                    if not self.cfg.get('independent_recording'):
                        self.timeline.join_host(f)
                    from action_alignment import finalize_feedback
                    finalize_feedback(f, self.append_batch)
                elif (self.cfg.get('recording_host') == 'cat' and not self.diagnostic
                        and not self.discard_requested and 'control/state_times' in f):
                    # Later control samples may contain feedback captured before
                    # an image, even when their associated targets were sent after it.
                    realign_recorded_feedback(f)
                if self.frames > 1:
                    actual = f['timing/anchor_monotonic'][:]
                    f.attrs['measured_fps'] = measured_fps(actual)
                f.attrs['control_sample_stale_frames'] = stale_samples
                f.attrs['control_sample_max_age_s'] = max_sample_age
                f.attrs[cam_names[1] + '_reused_frames'] = duplicates
                f.attrs['max_camera_frame_skew_s'] = largest_skew
                f.attrs['complete'] = not self.discard_requested
                _sync_episode_file(f, self.cfg)
            target = root / (name + ('.hdf5' if self.diagnostic else '.pending.hdf5'))
            if os.path.lexists(target):
                raise FileExistsError(str(target))
        except Exception as e:
            target = None
            self.error = str(e) or type(e).__name__
            self.quality_only = isinstance(e, QualityAbort)
            if self.abort_reason:
                if self.error != str(self.abort_reason):
                    self.error = str(self.abort_reason) + '；' + self.error
                self.quality_only = self.quality_only and self.abort_quality_only
            self.stop.set()
            if created:
                try:
                    with h5py.File(partial, 'r+') as f:
                        f.attrs['complete'] = False
                        if hardware:
                            f.attrs['recording_aborted'] = True
                        f.attrs['error'] = self.error
                        f.attrs['quality_only_abort'] = self.quality_only
                        f.attrs['operator_discarded'] = self.discard_requested
                        f.attrs['camera_pairing_dropped_json'] = json.dumps(pairer.dropped)
                    target = root / (name + '.aborted.hdf5')
                    if os.path.lexists(target):
                        raise FileExistsError(str(target))
                except Exception as cleanup:
                    target = None
                    self.error += '；保存中止记录失败：' + (str(cleanup) or type(cleanup).__name__)
                    self.quality_only = False
            if self.controller and not self.quality_only and not stop_relayed:
                self.controller.request_stop('记录失败: ' + self.error)
        if not created:
            self.quality = {'issues': [self.error], 'fatal_error': self.error}
            return
        # Quality attributes can extend the HDF5 file. Keep them private under
        # .partial until the last writer has flushed, fsynced and closed it.
        # Otherwise an ARM SSHFS directory scan can cache the earlier EOF.
        self._quality_report(skipped, first_anchor_delay, camera_end)
        if target is None or not self.quality.get('quality_checked'):
            return
        try:
            if os.path.lexists(target):
                raise FileExistsError(str(target))
            partial.rename(target)
            self.path = str(target)
        except OSError as exc:
            problem = '发布录制文件失败，已保留临时文件：' + str(exc)
            self.error = (self.error + '；' if self.error else '') + problem
            self.quality_only = False
            self.quality['issues'].append(problem)
            self.quality.update(quality_only=False, fatal_error=self.error)
            if self.controller and not stop_relayed:
                self.controller.request_stop(problem)

    def _quality_report(self, skipped, first_anchor_delay, camera_end=None):
        try:
            if camera_end is None:
                camera_end = self.cameras.counter_snapshot()
            report = inspect_quality(self.path, self.cfg, self.camera_start, camera_end, self.error)
            report.update(startup_skipped_frames=skipped, startup_delay_s=first_anchor_delay,
                          duplicate_samples=getattr(self.controller, 'duplicates', 0),
                          dropped_control_samples=self.dropped_samples,
                          quality_only=self.quality_only)
            pairing = getattr(self.controller, 'pairing', None)
            if isinstance(pairing, dict):
                report['action_pairing'] = pairing.copy()
            if self.quality_only:
                report['fatal_error'] = None
            if self.dropped_samples:
                report['issues'].append('本地录制样本队列已满，丢失 %d 条，禁止训练导出' % self.dropped_samples)
            mark_arm_drops(report, self.arm_dropped_samples)
            if self.error:
                self.frames = report.get('frames', self.frames)
            report['quality_checked'] = True
            encoded = json.dumps(report, ensure_ascii=False, allow_nan=False)
            self.quality = report
            with h5py.File(self.path, 'r+') as f:
                f.attrs['quality_json'] = encoded
                f.attrs['quality_checked'] = True
                f.flush()
                os.fsync(f.id.get_vfd_handle())
        except Exception as exc:
            problem = '质量检查失败: ' + (str(exc) or type(exc).__name__)
            self.quality.setdefault('issues', []).append(problem)
            if self.dropped_samples and not self.quality.get('dropped_control_samples'):
                self.quality['dropped_control_samples'] = self.dropped_samples
                self.quality['issues'].append('本地录制样本队列已满，丢失 %d 条，禁止训练导出' % self.dropped_samples)
            mark_arm_drops(self.quality, self.arm_dropped_samples)
            if self.error:
                self.quality['issues'].append('录制中止：' + self.error)
            # Failing to persist a report on disk must not be hidden by a
            # preceding quality-only abort.
            if isinstance(exc, OSError):
                self.quality_only = False
                self.error = (self.error + '；' + problem) if self.error else problem
                if self.controller:
                    self.controller.request_stop(problem)
            self.quality.update(quality_checked=False, quality_only=self.quality_only,
                                fatal_error=None if self.quality_only else self.error)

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
        if self.timeline is not None:
            if any('cat_sent' not in row for row in batch):
                raise QualityAbort('主机缺少 Cat 下发时间标识，请同步更新采集程序')
            fields['cat_sent'] = 'float64'
            self.timeline.remember_base(batch)
        if 'leader_hold' in batch[0]:
            fields.update(leader_hold='bool', leader_link_response='float64')
        if 'leader_raw' in batch[0]:
            fields.update(leader_raw='float32', gripper_target_saturated='bool')
        if 'network_rtt_ms' in batch[0]:
            fields.update(network_rtt_ms='float64', network_clock_uncertainty_ms='float64')
        if 'target_backfilled' in batch[0]:
            # True: a lost WiFi target recorded from a later packet's history,
            # stamped at its host send time. It was never written to CAN.
            fields['target_backfilled'] = 'bool'
        if self.timeline is not None and self.timeline.local_base is not None:
            if self.cfg.get('base_command_control_stream'):
                rows = np.asarray(self.timeline.base_rows([s['cat_sent'] for s in batch]), dtype=float)
                self.append_batch(f, 'control/base_cmd', rows[:, :3], 'float32')
                self.append_batch(f, 'control/base_cmd_t', rows[:, 3], 'float64')
        elif 'base_cmd' in batch[0] and self.cfg.get('base_command_control_stream'):
            # 默认关闭。开着的时候实测 LubanCat 的 RPC 应答尾部从 max 4.95 ms 涨到 24.78 ms，
            # ARM 的控制周期跟着晚同样多（max 10.77 → 25.15 ms），还会把指令顶过 25 ms 时效
            # 门限导致跟随停止。训练要的是每帧那列 base/command（和图像对齐），不是这个全速流。
            # control.py puts both keys on every sample once the base link is enabled,
            # exactly because this picks the columns from the first sample of the batch.
            fields.update(base_cmd='float32', base_cmd_t='float64')
        for key, dtype in fields.items():
            source_key = 'gripper_saturated' if key == 'gripper_target_saturated' else key
            self.append_batch(f, 'control/'+key, [sample.get(source_key, False) if key == 'target_backfilled'
                                                  else sample[source_key] for sample in batch], dtype)
        return len(batch)


def inspect_quality(path, cfg, camera_start=None, camera_end=None, error=None):
    report = {'issues': [], 'warnings': [], 'cameras': {}, 'fatal_error': error}
    frame_interval_limit = 1.8 / cfg['fps']
    with h5py.File(path) as f:
        if 'video_finalized' in f.attrs:
            report['recording_aborted'] = bool(f.attrs['recording_aborted'])
            report['video_finalized'] = bool(f.attrs['video_finalized'])
        if f.attrs.get('operator_discarded', False):
            report['operator_discarded'] = True
            report['issues'].append('操作员按 Backspace 作废本条')
        pairing_dropped = json.loads(f.attrs.get('camera_pairing_dropped_json', '{}'))
        if any(pairing_dropped.values()):
            report['pairing_unmatched_frames'] = pairing_dropped
            report['issues'].append('相机时间戳配对丢弃无法匹配的帧: ' + str(pairing_dropped))
        repairs = json.loads(f.attrs.get('video_repairs_json', '{}'))
        if repairs:
            report['video_repairs'] = repairs
            report['warnings'] += describe_repairs(repairs)
            for name, row in repairs.items():
                if len(row['replaced']) > MAX_REPLACED_PICTURES:
                    report['issues'].append('%s 损坏图像超过 %d 帧，禁止训练导出' % (name, MAX_REPLACED_PICTURES))
        n = len(f.get('action', []))
        if f.attrs.get('local_can_version'):
            count = int(f.attrs.get('host_metadata_matched_frames', 0))
            report['local_can'] = dict(version=int(f.attrs['local_can_version']),
                feedback_packets=len(f.get('local_can/feedback/monotonic', [])),
                command_batches=len(f.get('local_can/commands/monotonic', [])),
                realigned_frames=int(f.attrs.get('local_can_realigned_frames', 0)),
                host_metadata_matched_frames=count)
            if f.attrs.get('recording_mode') == 'cat_independent_v1':
                report['recording_mode'] = 'cat_independent_v1'
                report['local_can'].pop('host_metadata_matched_frames')
                if bool(f.attrs.get('operator_discarded')):
                    report['local_can']['host_metadata_matched_frames'] = 0
            elif count != n or not count:
                report['issues'].append('Cat 本地动作与主机辅助数据未完整匹配，禁止训练导出')
        report['frames'] = n
        from action_alignment import inspect_actions, FEEDBACK_LABEL
        feedback_labels = f.attrs.get('action_source') == FEEDBACK_LABEL
        inspect_actions(f, cfg, report, n)
        if error:
            report['issues'].append('异常中止: ' + error)
        if n < 2:
            report['issues'].append('少于两帧')
        camera_delivery = {}
        shared_bursts = []
        for c in cfg['cameras']:
            name = c['name']
            base = 'timing/' + name + '/'
            ids = f[base + 'frame_number'][:] if base + 'frame_number' in f else np.array([])
            ts = f[base + 'arrival_monotonic'][:] if base + 'arrival_monotonic' in f else np.array([])
            delta = np.diff(ids)
            arrival_intervals = np.diff(ts)
            arrival_gaps = np.flatnonzero(arrival_intervals > frame_interval_limit) + 1
            row = {'selected_frames': len(ids), 'selection_skipped': int(np.maximum(delta - 1, 0).sum()),
                   'reused': int((delta == 0).sum()), 'backwards': int((delta < 0).sum()),
                   'arrival_gaps': len(arrival_gaps)}
            continuous_capture = False
            bad_clock = False
            local_clock_verified = False
            late = np.array([], dtype=int)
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
                    late = np.flatnonzero(latency > 100)
                    valid_timing = not np.any(latency < -1)
                if base + 'clock_global' in f:
                    clock_flags = f[base + 'clock_global'][:]
                    valid_timing = valid_timing and len(clock_flags) == len(capture) and bool(np.all(clock_flags))
                    local_clock_verified = valid_timing and bool(np.all(clock_flags == 1))
                bad_clock = not valid_timing or bool(row['camera_clock_backwards'])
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
            clean_capture = continuous_capture and not lost_or_repeated and not pairing_dropped.get(name) and not error
            if (clean_capture and local_clock_verified and 'device_frames_skipped' in row
                    and np.all(delta == 1) and np.all(arrival_intervals > 0)
                    and 1 <= len(late) <= 3 and len(arrival_gaps) == 1 and arrival_gaps[0] == late[0]
                    and late[-1] - late[0] == len(late) - 1 and row['frame_to_arrival_ms']['max'] <= 160):
                shared_bursts.append((int(late[0]), int(late[-1])))
            camera_delivery[name] = (bad_clock, len(late), clean_capture, lost_or_repeated)
        # Only a short, overlapping delivery stall on all three local cameras
        # can explain away late arrival after native frame continuity is proven.
        common_stall = (cfg.get('recording_host') == 'cat' and f.attrs.get('recording_host') == 'cat'
                        and len(cfg['cameras']) == len(camera_delivery) == len(shared_bursts) == 3
                        and not any(pairing_dropped.values()) and not report.get('operator_discarded'))
        if common_stall:
            starts, ends = zip(*shared_bursts)
            common_stall = max(starts) - min(starts) <= 1 and max(starts) <= min(ends)
        for name, (bad_clock, late_count, clean_capture, lost_or_repeated) in camera_delivery.items():
            row = report['cameras'][name]
            if bad_clock or (late_count and not common_stall):
                report['issues'].append(name + ' 相机时钟或传输延迟异常')
            arrival_only = row['arrival_gaps'] and clean_capture and (not late_count or common_stall)
            if arrival_only:
                if common_stall:
                    report['warnings'].append('%s: 三路同次到达抖动，延迟超过 100 ms 的帧数 %d，峰值 %.1f ms，原始帧号及采集间隔连续' %
                                              (name, late_count, row['frame_to_arrival_ms']['max']))
                else:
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
            if n > 1:
                try:
                    report['measured_fps'] = measured_fps(ts)
                except QualityAbort as error_fps:
                    report['issues'].append(str(error_fps))
                else:
                    if abs(report['measured_fps'] - cfg['fps']) > .5:
                        report['issues'].append('平均采样率偏离设定超过 0.5 FPS')
        if n and 'timing/anchor_monotonic' in f and 'timing/action_sent_monotonic' in f:
            anchors = f['timing/anchor_monotonic'][:]
            delta = (anchors - f['timing/action_sent_monotonic'][:]) * 1000
            report['image_passive_sample_skew_ms' if f.attrs.get('diagnostic', False) else ('image_command_skew_ms' if feedback_labels else 'image_action_skew_ms')] = metrics(delta)
            limit = cfg.get('max_image_action_skew_ms', 20)
            report['image_action_export_limit_ms'] = limit
            invalid = ~np.isfinite(delta) | (delta < 0) | (delta > limit)
            if feedback_labels:
                report['command_skew_over_limit_frames'] = int(invalid.sum())
            elif np.any(invalid):
                report['issues'].append('图像-动作时间差有 %d 帧不在 0–%g ms 范围，禁止训练导出' %
                                        (int(invalid.sum()), limit))
            if 'timing/control_monotonic' in f:
                cycle_age = (f['timing/anchor_monotonic'][:] - f['timing/control_monotonic'][:]) * 1000
                report['control_cycle_age_ms'] = metrics(cycle_age)
            if 'timing/state_source_monotonic' in f:
                source = np.asarray(f['timing/state_source_monotonic'])
                age = (anchors - source.min(axis=1)) * 1000
                finite = np.isfinite(age) & np.isfinite(source).all(axis=1)
                report['image_feedback_source_age_ms'] = metrics(age[finite])
                if f.attrs.get('feedback_realigned_frames', 0):
                    report['feedback_realigned_frames'] = int(f.attrs['feedback_realigned_frames'])
                if not finite.all() or np.any(source > anchors[:, None]):
                    report['issues'].append('关节反馈时间戳缺失或晚于图像拍摄')
                if np.any(age > MAX_FEEDBACK_AGE * 1000):
                    report['issues'].append('图像-关节反馈时间差超过 25 ms')
        if n and 'timing/write_monotonic' in f:
            delta = (f['timing/write_monotonic'][:] - f['timing/anchor_monotonic'][:]) * 1000
            report['frame_to_write_ms'] = metrics(delta)
            if 'write_monotonic_semantics' in f.attrs:
                report['write_monotonic_semantics'] = f.attrs['write_monotonic_semantics']
        if 'control/t' in f:
            deltas = np.diff(f['control/t'][:])
            # Control samples are paced by the link round trip; only that limit follows the profile.
            interval_limit = link_timing(cfg.get('connection_profile'))['control_interval_factor'] / cfg['control_hz']
            gaps = int((deltas > interval_limit).sum())
            report['control_timing_gaps'] = gaps
            report['control_interval_ms'] = metrics(deltas * 1000)
            if gaps:
                report['warnings' if feedback_labels else 'issues'].append('控制样本间隔异常 %d 次（最大 %.2f ms，阈值 %.2f ms）' %
                                        (gaps, deltas.max() * 1000, interval_limit * 1000))
            if np.any(deltas <= 0):
                report['issues'].append('控制样本时间戳未严格递增')
        if 'timing/control_sample_age' in f:
            ages = np.asarray(f['timing/control_sample_age'][:], dtype=float) * 1000
            limit = float(f.attrs.get('control_sample_age_limit_s', CONTROL_SAMPLE_MAX_AGE)) * 1000
            report['control_sample_age_ms'] = metrics(ages)
            stale = int((ages > limit).sum())
            report['control_sample_stale_frames'] = stale
            if len(ages) and stale:
                ratio = stale / len(ages)
                report['control_sample_stale_ratio'] = ratio
                text = ('图像配到的控制样本偏旧 %d 帧（共 %d 帧，占 %.2f%%，最大 %.1f ms，阈值 %.0f ms）'
                        % (stale, len(ages), ratio * 100, ages.max(), limit))
                # 偶尔几帧只是标记；占比过高说明这条的时间对齐整体不可信，挑出来人工审。
                if feedback_labels:
                    text = '原始指令诊断（不作为训练动作）：' + text
                report['issues' if ratio > .02 and not feedback_labels else 'warnings'].append(text)
        if 'timing/control_command_ack_lag' in f:
            # Retain the legacy column name. It excludes the ACK return trip.
            lag = np.asarray(f['timing/control_command_ack_lag'][:], dtype=float) * 1000
            report['control_command_ack_lag_ms'] = metrics(lag)
            if len(lag) and lag.max() > 50:
                report['warnings'].append('控制周期至 CAN 发送偏慢（p50 %.1f ms，最大 %.1f ms）：'
                                          '控制循环会被它拖慢，样本也会出现空洞'
                                          % (float(np.median(lag)), lag.max()))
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
            clock_limit = clock_limit_ms(cfg)
            if np.any(uncertainty > clock_limit):
                report['issues'].append('网络时钟映射误差界超过阈值')
        if 'control/gripper_target_saturated' in f:
            report['gripper_target_saturated_samples'] = int(f['control/gripper_target_saturated'][:].sum())
        if 'control/target_backfilled' in f:
            report['target_backfilled_samples'] = int(f['control/target_backfilled'][:].sum())
        from base_quality import inspect_base
        inspect_base(f, cfg, report, n)
        if n and (not np.isfinite(f['action'][:]).all() or not np.isfinite(f['observations/qpos'][:]).all()):
            report['issues'].append('动作/状态有 NaN 或 Inf')
    return report


def metrics(values):
    if not len(values):
        return {}
    return {'p50': float(np.percentile(values, 50)), 'p95': float(np.percentile(values, 95)),
            'max': float(np.max(values))}
