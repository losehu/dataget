"""Isolate HDF5/SSHFS CPU and blocking calls from CAN/control/UI threads.

Only immutable encoded frames and recorded control samples cross the queues.
The child never opens CAN/network control sockets or sends robot commands.
"""
from collections import deque
import multiprocessing as mp
from pathlib import Path
import queue
import threading
import time

from camera_usb import require_usb3
from storage import require_storage


def writer_process(cfg, task, incoming, status, initial, counters, history,
                   diagnostic, duration, episode_id, requested):
    from recorder import Episode
    cfg = dict(cfg, recorder_process=False, writer_isolation='subprocess',
               record_requested_monotonic=requested)
    lock = threading.Lock()
    status_lock = threading.Lock()
    def emit(message):
        with status_lock:
            status.send(message)
    stopped = threading.Event()
    pending_stop = []
    episode = [None]

    class Cameras:
        def __init__(self):
            self.lock = lock
            self.buffers = {name: deque([frame], maxlen=120) for name, frame in initial.items()}
            self.counts = counters
            self.error = None

        def latest(self):
            if self.error:
                raise RuntimeError(self.error)
            with lock:
                frames = {name: values[-1] for name, values in self.buffers.items() if values}
            # The parent checks live freshness; startup snapshots can age while
            # spawn imports libraries. Frame pairing still uses original times.
            return frames

        def counter_snapshot(self):
            with lock:
                return {name: dict(values) for name, values in self.counts.items()}

    class Samples:
        def __init__(self):
            self.history = deque(history or [], maxlen=1000)
            self.lock = lock

        def sample_before(self, stamp):
            with lock:
                samples = [sample for sample in self.history if sample['t_send'] <= stamp
                           and not sample.get('target_backfilled')]
            if not samples:
                raise RuntimeError('保存进程缺少图像之前的真实控制样本')
            return samples[-1]

        def request_stop(self, reason):
            emit({'type': 'stop_control', 'reason': reason})

    cameras, samples = Cameras(), Samples()

    def feed():
        try:
            while not stopped.is_set():
                try:
                    kind, value = incoming.get(timeout=.05)
                except queue.Empty:
                    continue
                writer = episode[0]
                if kind == 'raw':
                    with lock:
                        samples.history.append(value)
                        writer = episode[0]
                    if writer and value['t'] >= writer.started:
                        writer.append_raw(value)
                elif kind == 'frames':
                    frames, counts = value
                    with lock:
                        for name, values in frames.items():
                            for frame in values:
                                if not cameras.buffers[name] or frame['number'] > cameras.buffers[name][-1]['number']:
                                    cameras.buffers[name].append(frame)
                        cameras.counts = counts
                elif kind in ('finish', 'discard'):
                    pending_stop.append((kind, value))
                    if writer:
                        writer.discard() if kind == 'discard' else writer.finish(value)
                elif kind == 'error':
                    cameras.error = value
        except Exception as error:
            cameras.error = '保存进程输入中断: '+str(error)
            if episode[0]:
                episode[0].finish(cameras.error)

    receiver = threading.Thread(target=feed, daemon=True)
    receiver.start()
    try:
        # Drain queued startup updates before establishing the capture boundary.
        time.sleep(.01)
        writer = Episode(cfg, task, cameras, samples if history is not None else None,
                         diagnostic=diagnostic, duration=duration, episode_id=episode_id)
        with lock:
            for sample in samples.history:
                if sample['t'] >= writer.started:
                    writer.append_raw(sample)
            episode[0] = writer
        for kind, value in pending_stop:
            writer.discard() if kind == 'discard' else writer.finish(value)
        emit({'type': 'ready', 'started': writer.started})
        while not writer.done.wait(.1):
            emit({'type': 'progress', 'frames': writer.frames, 'path': writer.path,
                  'stopping': writer.stop.is_set()})
        emit({'type': 'done', 'frames': writer.frames, 'path': writer.path,
                     'error': writer.error, 'quality': writer.quality, 'started': writer.started})
    except Exception as error:
        emit({'type': 'failure', 'error': str(error)})
    finally:
        stopped.set()
        receiver.join(.2)
        status.close()


class ProcessEpisode:
    def __init__(self, cfg, task, cameras, controller=None, diagnostic=False, duration=None, episode_id=None):
        require_storage(cfg)
        initial = cameras.latest()
        require_usb3(initial, cfg)
        self.cfg, self.task, self.cameras, self.controller = cfg, task, cameras, controller
        self.diagnostic, self.duration, self.episode_id = diagnostic, duration, episode_id
        self.started = time.monotonic()
        self.requested_started = self.started
        self.preparing = True
        self.stop, self.done = threading.Event(), threading.Event()
        self.frames, self.error, self.path = 0, None, None
        self.quality = {'issues': []}
        self.abort_reason, self.discard_requested = None, False
        if episode_id is not None:
            self.path = str(Path(cfg['data_root'])/'raw'/('episode_%06d.partial.hdf5' % episode_id))
        context = mp.get_context('spawn')
        self.incoming = context.Queue(maxsize=600)
        self.status, child_status = context.Pipe(duplex=False)
        if controller is not None:
            with controller.lock:
                history = list(controller.history)
        else:
            history = None
        self.camera_start = cameras.counter_snapshot()
        self.initial_numbers = {name: frame['number'] for name, frame in initial.items()}
        self.process = context.Process(target=writer_process,
            args=(cfg, task, self.incoming, child_status,
                  {name: dict(frame) for name, frame in initial.items()}, self.camera_start,
                  history, diagnostic, duration, episode_id, self.requested_started), daemon=True)
        self.process.start()
        child_status.close()
        self.thread = threading.Thread(target=self.bridge, name='Recorder-bridge', daemon=True)
        self.thread.start()

    def append_raw(self, sample):
        if not self.stop.is_set():
            self.incoming.put_nowait(('raw', sample))

    def finish(self, reason=None):
        self.abort_reason = reason
        self.stop.set()
        self.incoming.put(('finish', reason), timeout=.2)

    def discard(self):
        self.discard_requested = True
        self.stop.set()
        self.incoming.put(('discard', None), timeout=.2)

    def bridge(self):
        previous = dict(self.initial_numbers)
        terminal = False
        try:
            while not terminal:
                if not self.stop.is_set():
                    self.cameras.latest()  # Parent performs live clock/freshness checks.
                    with self.cameras.lock:
                        frames = {name: [dict(frame) for frame in values
                                  if name not in previous or frame['number'] > previous[name]]
                                  for name, values in self.cameras.buffers.items()}
                    for name, values in frames.items():
                        if values:
                            previous[name] = values[-1]['number']
                    if any(frames.values()):
                        self.incoming.put_nowait(('frames', (frames, self.cameras.counter_snapshot())))
                while self.status.poll():
                    message = self.status.recv()
                    kind = message.pop('type')
                    if kind == 'stop_control':
                        if self.controller:
                            self.controller.request_stop(message['reason'])
                    elif kind == 'failure':
                        raise RuntimeError(message['error'])
                    else:
                        if message.pop('stopping', False):
                            self.stop.set()
                        for key, value in message.items():
                            if value is not None:
                                setattr(self, key, value)
                        if kind == 'ready':
                            self.preparing = False
                        if kind == 'done':
                            terminal = True
                            break
                if not terminal and not self.process.is_alive():
                    # Give the pipe one iteration to expose a final buffered result.
                    if not self.status.poll(.05):
                        raise RuntimeError('数据保存进程退出，当前条需检查恢复')
                if not terminal:
                    time.sleep(.003)
        except Exception as error:
            self.error = str(error)
            self.quality = {'issues': ['保存失败: '+self.error], 'fatal_error': self.error}
            if self.controller:
                self.controller.request_stop('记录失败: '+self.error)
        finally:
            self.stop.set()
            if not terminal and self.process.is_alive():
                try:
                    self.incoming.put(('error', self.error), timeout=.1)
                    self.incoming.put(('finish', self.error), timeout=.1)
                except queue.Full:
                    pass
            self.process.join(2)
            if self.process.is_alive():
                self.process.terminate()
                self.process.join(1)
            self.status.close()
            self.incoming.cancel_join_thread()
            self.incoming.close()
            self.done.set()
