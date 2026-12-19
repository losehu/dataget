"""Private Cat recording stream. No control socket, actuator writes or network input."""
from array import array
from collections import deque
import math
import socket
import struct
import threading
import time

import numpy as np

from can_record_feed import connect_feed, decode_packet
from recorder import BASE_COMMAND_ATTRS, Episode, QualityAbort


FEEDBACK = (0x2A5, 0x2A6, 0x2A7, 0x2A8)
RAD = math.pi / 180000
# Packets the reader thread may hold while the writer encodes or waits on the
# disk. The endpoint's own socket buffer and MAX_PENDING still bound the CAN
# side, so this only has to cover one slow write, not an unresponsive writer.
FEED_QUEUE_LIMIT = 8192
FEED_QUEUE_WARN = FEED_QUEUE_LIMIT // 4
FEED_POLL_S = .05


class FeedReader:
    """Drain the recording feed in its own thread.

    A slow HDF5 write or video drain must never stall the socket the Cat
    control loop writes to. This thread only moves bytes: it never decodes,
    pairs or writes. Packets stay in arrival order. A terminal error
    invalidates the episode, including errors during the final drain.
    """

    def __init__(self, sock, limit=FEED_QUEUE_LIMIT):
        self.sock = sock
        self.limit = limit
        self.lock = threading.Lock()
        self.packets = deque()
        self.ended = None
        self.ready = threading.Event()
        self.peak = 0
        self.warned = False
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, name='cat-can-feed', daemon=True)
        self.thread.start()

    def _run(self):
        try:
            # A receive timeout wakes the thread to observe the stop flag
            # without polling. Only a non-blocking test double needs the sleep.
            self.sock.settimeout(FEED_POLL_S)
            while not self.stopping.is_set():
                try:
                    packet = self.sock.recv(128)
                except socket.timeout:
                    continue
                except BlockingIOError:
                    time.sleep(.001)
                    continue
                with self.lock:
                    if not packet:
                        self.ended = 'Cat 本地 CAN 录制通道中断或积压，禁止训练导出'
                        return
                    if len(self.packets) >= self.limit:
                        self.ended = '录制写盘落后，Cat 本地 CAN 队列积压超限'
                        return
                    self.packets.append(packet)
                    self.peak = max(self.peak, len(self.packets))
                    if len(self.packets) >= FEED_QUEUE_WARN:
                        self.warned = True
                    self.ready.set()
        except OSError as error:
            with self.lock:
                self.ended = 'Cat 本地 CAN 录制数据无效或断开: ' + str(error)
        finally:
            self.ready.set()

    def take(self):
        with self.lock:
            packets, self.packets = self.packets, deque()
            return packets, self.ended

    def stop(self):
        """Join the thread, then hand the socket back for a final drain."""
        self.stopping.set()
        self.thread.join(FEED_POLL_S * 4 + 1)
        return not self.thread.is_alive()


def target(kind, data):
    """Decode the actual quantized position targets, not the requested float values."""
    if kind == 0x155:
        joints = [n * RAD for n in struct.unpack_from('>6i', data)]
    else:
        joints = [struct.unpack_from('>H', data, i*8)[0] * 25. / 65535 - 12.5
                  for i in range(6)]
    return joints + [struct.unpack_from('>i', data, len(data)-8)[0] / 1e6]


def position(packets):
    grip = packets[3]
    if grip[7] != 0:
        raise QualityAbort('Cat 夹爪反馈不是行程模式')
    values = [v * RAD for raw in packets[:3] for v in struct.unpack('>ii', raw)]
    return values + [struct.unpack_from('>i', grip)[0] / 1e6]


class CanTimeline:
    """One subscription per training episode. The video writer is the only consumer."""

    def __init__(self):
        self.feedback = {cid: deque(maxlen=2048) for cid in FEEDBACK}
        self.commands = deque(maxlen=2048)
        self.raw = {'feedback': [], 'commands': []}
        self.base = array('d')
        self.has_base = None
        self.local_base = None
        self.last_anchor = None
        self.late = False
        self.sock = None
        self.reader = None
        self.feed_ended = None

    def __enter__(self):
        try:
            self.sock = connect_feed()
            self.sock.setblocking(False)
        except OSError as error:
            raise QualityAbort('无法连接 Cat 本地 CAN 录制通道，请检查两端版本') from error
        self.reader = FeedReader(self.sock)
        return self

    def __exit__(self, *args):
        self.close()
        if self.local_base is not None:
            self.local_base.close()

    def enable_local_base(self, f):
        """Keep joystick sampling on the recording side of the CAN feed."""
        from base_local import Reader
        self.local_base = Reader()
        attributes = dict(BASE_COMMAND_ATTRS)
        attributes['base_command_semantics'] = attributes['base_command_semantics'].replace(
            'timing/control_monotonic', 'timing/action_sent_monotonic')
        f.attrs.update(attributes)
        f.attrs.update(base_command_source='cat_local',
                       base_command_reference='timing/action_sent_monotonic',
                       base_command_selection='latest X1W source mapped to Cat and received by local CAN submission')

    def base_rows(self, stamps):
        # Do not let a missing feed become a motion stop or a zero command.
        try:
            values = self.local_base.samples(stamps)
        except (OSError, ValueError, RuntimeError) as error:
            raise QualityAbort('读取板端手柄数据失败') from error
        if len(values) != len(stamps):
            raise QualityAbort('板端手柄样本数异常')
        return [(*u, t) for u, t in values]

    def close(self):
        if self.reader is not None:
            self.reader.stop()
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def _consume(self, packet):
        stamp, kind, data = decode_packet(packet)
        if self.last_anchor is not None and stamp <= self.last_anchor:
            self.late = True
        if kind in self.feedback:
            history = self.feedback[kind]
            if history and stamp < history[-1][0]:
                raise QualityAbort('Cat 本地 CAN 反馈时间倒退')
            history.append((stamp, data))
            self.raw['feedback'].append((stamp, kind, data))
        else:
            if self.commands and stamp <= self.commands[-1][0]:
                raise QualityAbort('Cat 下发时间未严格递增')
            self.commands.append((stamp, kind, data))
            self.raw['commands'].append((stamp, kind, data.ljust(56, b'\0')))

    def receive(self, final=False):
        """Decode what the reader thread has already taken off the socket.

        The socket drain runs elsewhere, so a slow write only delays decoding.
        On the final call the thread is stopped and the socket drained here,
        so every packet the endpoint sent before the stop is still recorded.
        """
        if self.reader is None:
            return
        if final and not self.reader.stop():
            raise QualityAbort('Cat CAN 接收线程未退出')
        if not self.commands and not final:
            self.reader.ready.wait(.01)
        packets, ended = self.reader.take()
        if ended:
            self.feed_ended = ended
            raise QualityAbort(ended)
        try:
            for packet in packets:
                self._consume(packet)
            if final:
                # No concurrent recv after join. A closed socket can also mean
                # the endpoint discarded backlog, even during finalization.
                self.sock.settimeout(0)
                for _ in range(FEED_QUEUE_LIMIT + 1):
                    try:
                        packet = self.sock.recv(128)
                    except BlockingIOError:
                        return
                    if not packet:
                        raise QualityAbort('Cat 本地 CAN 录制通道中断或积压')
                    self._consume(packet)
                raise QualityAbort('Cat 本地 CAN 录制积压超限')
        except (OSError, ValueError, struct.error) as error:
            raise QualityAbort('Cat 本地 CAN 录制数据无效或断开') from error

    @staticmethod
    def _before(history, anchor):
        # CameraPairer emits strictly increasing anchors. Keep the current
        # value for slower channels, never look ahead or interpolate.
        while len(history) >= 2 and history[1][0] <= anchor:
            history.popleft()
        return history[0] if history and history[0][0] <= anchor else None

    def sample_before(self, anchor, cutoff=None):
        self.receive()
        # Keep feedback at the original anchor. A shared action must already
        # have been submitted when the earliest view was captured.
        cutoff = anchor if cutoff is None else min(anchor, cutoff)
        action = self._before(self.commands, cutoff)
        packets = [self._before(self.feedback[k], anchor) for k in FEEDBACK]
        if action is None or None in packets:
            return None
        self.last_anchor = anchor
        self.last_cutoff = cutoff
        state = position([p[1] for p in packets])
        sent, kind, data = action
        return dict(t_send=sent, action=target(kind, data), state=state,
                    state_times=[p[0] for p in packets])

    def final_key(self):
        if self.last_anchor is None:
            return 0.
        return self._before(self.commands, self.last_cutoff)[0]

    def realign_late(self, f):
        # Uncommon: the Cat process received a delayed packet with an earlier
        # kernel timestamp after the writer had already selected a row.
        if not self.late:
            return
        anchors = f['timing/anchor_monotonic'][:]
        changed = np.zeros(len(anchors), dtype=bool)
        for name in ('commands', 'feedback'):
            prefix = 'local_can/' + name + '/'
            stamps = f[prefix+'monotonic'][:]
            ids = f[prefix+'first_id'][:]
            if name == 'commands':
                cutoffs = f['timing/action_cutoff_monotonic'][:]
                chosen = np.searchsorted(stamps, cutoffs, side='right')-1
                if np.any(chosen < 0):
                    raise QualityAbort('本地命令晚于图像')
                sent = stamps[chosen]
                update = sent != f['timing/action_sent_monotonic'][:]
                if update.any():
                    payload = f[prefix+'payload'][:]
                    values = f['action'][:]
                    for i in np.flatnonzero(update):
                        j = chosen[i]
                        values[i] = target(ids[j], payload[j, :32 if ids[j] == 0x155 else 56].tobytes())
                    f['action'][:] = values
                    f['timing/action_sent_monotonic'][:] = sent
                    f['timing/control_sample_age'][:] = anchors - sent
            else:
                indices = []
                for kind in FEEDBACK:
                    group = np.flatnonzero(ids == kind)
                    index = np.searchsorted(stamps[group], anchors, side='right')-1
                    if np.any(index < 0):
                        raise QualityAbort('本地反馈晚于图像')
                    indices.append(group[index])
                chosen = np.column_stack(indices)
                times = stamps[chosen]
                update = (times != f['timing/state_source_monotonic'][:]).any(axis=1)
                if update.any():
                    payload = f[prefix+'payload'][:]
                    values = f['observations/qpos'][:]
                    for i in np.flatnonzero(update):
                        values[i] = position([payload[j].tobytes() for j in chosen[i]])
                    f['observations/qpos'][:] = values
                    f['timing/state_source_monotonic'][:] = times
            changed |= update
        f.attrs['local_can_realigned_frames'] = int(changed.sum())

    def feed_attrs(self, f):
        reader = self.reader
        if reader is None:
            return
        f.attrs['local_can_feed_peak_packets'] = int(reader.peak)
        f.attrs['local_can_feed_queue_limit'] = int(reader.limit)
        f.attrs['local_can_feed_backlog_warned'] = bool(reader.warned)
        f.attrs['local_can_feed_ended'] = self.feed_ended or ''

    def flush_packets(self, f, final=False):
        # Numeric columns also work with the Cat native HDF5 adapter. Command
        # payloads omit the mode refresh. Position batches use the first 32 bytes.
        for name, rows in self.raw.items():
            if not rows or (not final and len(rows) < 256):
                continue
            prefix = 'local_can/' + name + '/'
            stamps, ids, packets = zip(*rows)
            if name == 'commands' and self.local_base is not None:
                # Keep four scalars in local CAN order. The final frame index
                # can change when a late CAN batch is realigned at FINISH.
                for value in self.base_rows(stamps):
                    self.base.extend(value)
            Episode.append_batch(f, prefix+'monotonic', stamps, 'float64')
            Episode.append_batch(f, prefix+'first_id', ids, 'uint16')
            payload = np.frombuffer(b''.join(packets), dtype='uint8').reshape(len(rows), -1)
            Episode.append_batch(f, prefix+'payload', payload)
            rows.clear()

    def remember_base(self, batch):
        if self.local_base is not None:
            return
        # Only four scalars per host cycle. Keep the original opt-in semantics
        # of control/base_cmd, even when ARM metadata arrives after the image.
        for sample in batch:
            if self.has_base is None:
                self.has_base = 'base_cmd' in sample
            if self.has_base != ('base_cmd' in sample):
                raise QualityAbort('录制期间手柄数据列发生变化')
            if self.has_base:
                stamp = sample.get('base_cmd_t')
                if np.shape(sample['base_cmd']) != (3,) or type(stamp) not in (int, float):
                    raise QualityAbort('手柄数据维度无效')
                self.base.extend(sample['base_cmd'])
                self.base.append(stamp)

    def join_local_base(self, f):
        if self.local_base is None:
            return
        keys = f['local_can/commands/monotonic'][:]
        sent = f['timing/action_sent_monotonic'][:]
        rows = np.frombuffer(self.base, dtype=np.float64).reshape(-1, 4)
        which = np.searchsorted(keys, sent)
        if (len(keys) != len(rows) or np.any(which >= len(keys))
                or not np.array_equal(keys[which], sent)):
            raise QualityAbort('手柄数据与板端实际动作时间不匹配')
        base = rows[which]
        Episode.append_batch(f, 'base/command', base[:, :3], 'float32')
        Episode.append_batch(f, 'timing/base_command_monotonic', base[:, 3], 'float64')

    def join_host(self, f):
        """Join only supplemental columns, after FINISH has drained ARM samples."""
        if 'control/cat_sent' not in f:
            raise QualityAbort('缺少主机控制周期标识，请同步更新主机采集程序')
        keys = f['control/cat_sent'][:]
        sent = f['timing/action_sent_monotonic'][:]
        if not len(keys) or not np.isfinite(keys).all() or np.any(np.diff(keys) <= 0):
            raise QualityAbort('主机回传的 Cat 下发时间缺失、重复或乱序')
        which = np.searchsorted(keys, sent)
        missing = (which >= len(keys)) | (keys[which.clip(max=len(keys)-1)] != sent)
        if missing.any():
            fields = '主臂和手柄' if self.has_base else '主臂'
            raise QualityAbort('有 %d 帧找不到同一次下发的%s数据，禁止训练导出' %
                               (int(missing.sum()), fields))
        if 'control/target_backfilled' in f:
            flags = f['control/target_backfilled'][:]
            if flags.shape != keys.shape or np.any(flags[which]):
                raise QualityAbort('历史补发目标不能用作实际下发动作')
        # The local command always wins. Reject disagreement instead of
        # silently attaching metadata from a different operation.
        if not np.allclose(f['control/action'][:][which], f['action'][:], atol=1e-6, rtol=0):
            raise QualityAbort('Cat 实际下发目标与对应的主机控制样本不一致')
        def copy(src, dest):
            values = f['control/'+src][:]
            if len(values) != len(keys):
                raise QualityAbort('主机控制数据列不完整：' + src)
            Episode.append_batch(f, dest, values[which])
        copy('t', 'timing/control_monotonic')
        copy('leader', 'leader/qpos')
        copy('leader_times', 'timing/leader_source_monotonic')
        for name in ('leader_hold', 'leader_link_response', 'gripper_target_saturated'):
            if 'control/'+name in f:
                copy(name, 'timing/'+name)
        if 'control/leader_raw' in f:
            copy('leader_raw', 'leader/raw_qpos')
        if self.has_base:
            base = np.frombuffer(self.base, dtype=np.float64).reshape(-1, 4)[which]
            Episode.append_batch(f, 'base/command', base[:, :3], 'float32')
            Episode.append_batch(f, 'timing/base_command_monotonic', base[:, 3], 'float64')
            f.attrs.update(BASE_COMMAND_ATTRS)
        Episode.append_batch(f, 'timing/control_command_ack_lag',
                             sent - f['timing/control_monotonic'][:], 'float64')
        f.attrs['host_metadata_matched_frames'] = len(which)
