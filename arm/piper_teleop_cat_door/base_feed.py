#!/usr/bin/env python3
"""底盘手柄指令读取进程：把 X1W 工控机的 /galileo/joystick_data 映射到 ARM 单调时钟。

录到数据集里的是**操作员的手柄指令** u = (x, y, yaw) ∈ [-1, 1]（归一化摇杆量，
UserCommandData），不是底盘实测速度，也不是 m/s：
  - 本体收到的 velocity_commands = F(u)（死区 → expo → scale → max_velocity → 限加速度/jerk），
    这一步在机器人本体上做，ARM 侧不做任何换算；
  - 把 u 原样当 /cmd_vel 发回去，policy 收到的就是采集时的同一个量。
实测底盘速度（里程计）不在这条链路里，本文件不产生、也不冒充任何实测值。

进程边界是有意的（12-09 的教训：新数据通路绝不进控制循环的判定）：
  本进程负责 SSH、重连、解析、时钟映射；采集进程只做一次非阻塞的共享内存读取，
  任何异常都退化成 NaN，不抛错、不停机械臂。

用法：
  base_feed.py --settings base_velocity.json [--parent-pid PID] [--duration S]
  base_feed.py --selftest          # 纯离线自检：不连任何机器，不发任何指令
"""
import argparse
import collections
import datetime
import errno
import fcntl
import json
import math
import mmap
import os
from pathlib import Path
import random
import shlex
import struct
import subprocess
import sys
import tempfile
import threading
import time

APP = Path(__file__).resolve().parent
SETTINGS = APP / 'base_velocity.json'
SHM = '/dev/shm/piper-base-command'
STATUS = '~/.cache/piper-base-feed/status.json'
# <counter | source time | ARM time | x | y | yaw | flags | counter>
RECORD = struct.Struct('<QddfffIQ')
assert RECORD.size == 48
HEAD = struct.Struct('<Q')
BODY = slice(8, 40)
LIMIT = 1.5                 # |u| ≤ 1；留一点余量，更大的值当成坏数据丢掉
FLAG_LIVE = 1


def load_settings(path=SETTINGS):
    """永不抛错：配置坏了等于没开启这个功能，采集照常。"""
    try:
        data = json.loads(Path(path).expanduser().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def expand(path):
    return Path(str(path)).expanduser()


def source_command(cfg):
    """SSH 只跑工控机上那条受限的只读 feed，不发任何运动指令。"""
    explicit = cfg.get('source_command')
    if explicit:
        return list(explicit) if isinstance(explicit, list) else shlex.split(explicit)
    source = cfg.get('source') or {}
    identity = str(expand(source['identity'])) if source.get('identity') else None
    known_hosts = str(expand(source['known_hosts'])) if source.get('known_hosts') else None

    def common(connect_timeout):
        """两跳用同一套选项：BatchMode、超时、只用这把专用钥匙。"""
        options = ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=%d' % connect_timeout]
        if identity:
            # IdentitiesOnly：只许用这把受限钥匙，不要先把 agent 里的钥匙挨个试过去
            # （对面是 restrict + command= 的条目，多试几把会先撞上 MaxAuthTries）。
            options += ['-i', identity, '-o', 'IdentitiesOnly=yes']
        if known_hosts:
            options += ['-o', 'UserKnownHostsFile=' + known_hosts, '-o', 'StrictHostKeyChecking=yes']
        return options

    timeout = int(source.get('connect_timeout_s', 10))
    command = ['ssh'] + common(timeout) + ['-o', 'ServerAliveInterval=5',
                                           '-o', 'ServerAliveCountMax=2']
    if source.get('jump'):
        # 不用 -J：ProxyJump 起的那个子 ssh **不会**继承命令行上的 -i，
        # 跳板会退回默认钥匙/agent。这里显式把同一把 identity 也给跳板那一跳。
        proxy = ['ssh'] + common(timeout) + ['-W', '%h:%p', str(source['jump'])]
        command += ['-o', 'ProxyCommand=' + ' '.join(proxy)]
    for option in source.get('options') or []:
        command += ['-o', str(option)]
    command.append(str(source.get('host') or ''))
    if source.get('remote_command'):
        command.append(str(source['remote_command']))
    return command


class Shm:
    """48 字节 seqlock：单写者，多读者，读者永不阻塞写者。"""

    def __init__(self, path=SHM, write=False):
        self.path, self.write = str(expand(path)), write
        self.map = None
        self.counter = 0
        if write:
            handle = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                os.ftruncate(handle, RECORD.size)
                self.map = mmap.mmap(handle, RECORD.size, access=mmap.ACCESS_WRITE)
            finally:
                os.close(handle)

    def open_read(self):
        """返回是否可读；文件不在（feed 没跑）不是错误。"""
        if self.map is not None:
            return True
        try:
            handle = os.open(self.path, os.O_RDONLY)
        except OSError:
            return False
        try:
            if os.fstat(handle).st_size < RECORD.size:
                return False
            self.map = mmap.mmap(handle, RECORD.size, access=mmap.ACCESS_READ)
        except (OSError, ValueError):
            return False
        finally:
            os.close(handle)
        return True

    def publish(self, source_t, local_t, x, y, yaw, flags=FLAG_LIVE):
        self.counter += 1
        count = HEAD.pack(self.counter)
        self.map[0:8] = count                        # 开始标记
        self.map[BODY] = struct.pack('<ddfffI', source_t, local_t, x, y, yaw, flags)
        self.map[40:48] = count                      # 结束标记：两者相等才是完整记录

    def read(self):
        """非阻塞；撕裂读或没有数据返回 None。控制循环每周期只调这一次。"""
        if self.map is None and not self.open_read():
            return None
        for _ in range(3):
            try:
                end = HEAD.unpack(self.map[40:48])[0]
                body = bytes(self.map[BODY])
                begin = HEAD.unpack(self.map[0:8])[0]
            except (ValueError, OSError):
                self.close()
                return None
            if begin == end and begin:
                source_t, local_t, x, y, yaw, flags = struct.unpack('<ddfffI', body)
                return {'source_t': source_t, 'local_t': local_t, 'u': (x, y, yaw),
                        'flags': flags, 'counter': begin}
        return None

    def close(self):
        if self.map is not None:
            try:
                self.map.close()
            except (ValueError, OSError):
                pass
            self.map = None


class ClockMap:
    """工控机单调时钟 → ARM 单调时钟：取 (到达 - 源) 的滑动最小值，滤掉 SSH 抖动。"""

    def __init__(self, window_s=20.0):
        self.window, self.points, self.offset = window_s, collections.deque(), None

    def reset(self):
        self.points.clear()
        self.offset = None

    def update(self, source_t, local_t):
        delta = local_t - source_t
        while self.points and local_t - self.points[0][0] > self.window:
            self.points.popleft()
        while self.points and self.points[-1][1] >= delta:
            self.points.pop()
        self.points.append((local_t, delta))
        self.offset = self.points[0][1]
        return source_t + self.offset


class FeedTiming:
    """Diagnostics only. Never enqueue joystick values, command lines or SSH errors."""

    MAX_BYTES = 2 * 1024 * 1024

    def __init__(self, status_path, expected_hz, max_age):
        self.path = status_path.with_name('base-timing.jsonl')
        try:
            max_age = float(max_age)
        except (ValueError, TypeError, OverflowError):
            max_age = .3
        self.max_age = max_age if math.isfinite(max_age) and max_age > 0 else .3
        # Three expected periods (60 ms at 50 Hz) is a diagnostic threshold only.
        self.warn = min(self.max_age, 3 / expected_hz) if expected_hz > 0 else .06
        # Single producer (pump) and consumer (writer). Never wait for disk space.
        self.pending = collections.deque(maxlen=256)
        self.produced = self.consumed = 0
        self.last = None
        self.reconnecting_since = None
        self.stale = False
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.run, name='base-feed-timing', daemon=True)

    def push(self, event, received, source=None, mapped=None):
        self.produced += 1
        self.pending.append((self.produced, event, received, source, mapped))

    def flush(self, now):
        # Limit each kind to its worst occurrence per half-second, keeping paired
        # measurements from the SAME sample. The feed may resume between polls.
        peaks = {}

        def note(event, stamp, severity=0., **values):
            previous = peaks.get(event)
            count = previous['count'] + 1 if previous else 1
            if previous and previous['severity'] >= severity:
                previous['count'] = count
            else:
                peaks[event] = dict(event=event, monotonic=stamp, count=count,
                                    severity=severity, **values)

        def check_age(stamp):
            if self.last and not self.stale:
                received, _, mapped = self.last
                if stamp - mapped > self.max_age:
                    note('stale', stamp, stamp - mapped, age_ms=round((stamp - mapped)*1000, 2),
                         last_arrival=received, last_mapped=mapped, limit_ms=self.max_age*1000)
                    self.stale = True

        for _ in range(len(self.pending)):
            seq, event, received, source, mapped = self.pending.popleft()
            if seq != self.consumed + 1:
                # A blocked writer lost timing points. Don't attribute their
                # absence to an interruption in the joystick stream.
                self.last = self.reconnecting_since = None
                self.stale = False
                note('diagnostic_overflow', received, dropped=seq - self.consumed - 1)
            self.consumed = seq
            check_age(received)
            if event != 'sample':
                if event == 'reconnect' and self.reconnecting_since is None:
                    self.reconnecting_since = received
                if event == 'reconnect' and self.last:
                    note(event, received, last_arrival=self.last[0], last_mapped=self.last[2],
                         age_ms=round((received - self.last[2])*1000, 2))
                else:
                    note(event, received)
                if event in ('reconnect', 'clock_reset'):
                    self.last = None
                    self.stale = False
                continue
            if self.reconnecting_since is not None:
                note('reconnected', received, reconnect_ms=round((received - self.reconnecting_since)*1000, 2))
                self.reconnecting_since = None
            delay = received - mapped
            if self.last:
                arrival_gap = received - self.last[0]
                source_gap = source - self.last[1]
                # Delay is relative to the best observed source-to-ARM offset,
                # not an absolute one-way network measurement.
                timing = dict(source_gap_ms=round(source_gap*1000, 2),
                              arrival_gap_ms=round(arrival_gap*1000, 2),
                              latency_ms=round(delay*1000, 2), source_monotonic=source,
                              mapped_monotonic=mapped)
                for kind, seconds in (('source_gap', source_gap), ('arrival_gap', arrival_gap),
                                      ('latency', delay)):
                    if seconds >= self.warn:
                        note(kind, received, seconds, **timing)
            self.last = received, source, mapped
            if delay <= self.max_age:
                self.stale = False
            check_age(received)
        check_age(now)
        if not peaks:
            return
        clock = time.time() - time.monotonic()
        for row in sorted(peaks.values(), key=lambda item: item['monotonic']):
            row.pop('severity')
            wall = datetime.datetime.fromtimestamp(row['monotonic'] + clock).astimezone()
            row.update(time=wall.isoformat(timespec='milliseconds'), pid=os.getpid())
            line = (json.dumps(row, allow_nan=False) + '\n').encode()
            if self.path.exists() and self.path.stat().st_size + len(line) > self.MAX_BYTES:
                self.path.replace(self.path.with_suffix('.jsonl.1'))
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'ab') as output:
                output.write(line)

    def run(self):
        # A blocked SSH readline must not hide an ongoing outage.
        while True:
            stopping = self.stop.wait(.5)
            try:
                self.flush(time.monotonic())
            except Exception:  # best effort, including disk full or inaccessible logs
                pass
            if stopping:
                return


class Reader:
    """采集进程这一侧：一次非阻塞读 + 新鲜度判断。永不抛错。"""

    def __init__(self, cfg):
        self.cfg = cfg or {}
        self.shm = Shm(self.cfg.get('shm_path') or SHM)
        self.max_age = float(self.cfg.get('max_age_s') or .3)
        self.stale_nan = float(self.cfg.get('stale_nan_s') or 1.)
        # 控制循环在周期开头取 now，几毫秒后才读这里；这期间 feed 很可能又写了一条，
        # 它的时间戳就比 now 新。那是最新鲜的数据，不是坏数据（12-10 episode 1418/1419
        # 丢掉 6~12% 的样本就是因为把它当成了"未来时间戳"）。只拒绝远在未来的记录。
        self.future_slack = float(self.cfg.get('future_slack_s') or .25)
        self.last = None
        self.retry_at = 0.
        self.torn = 0                             # 撞上写进程正在更新的次数（诊断用）

    def sample(self, now=None):
        """返回 (u(3 元组), 指令时间戳)；没有可用数据时为 (NaN, NaN)。"""
        now = time.monotonic() if now is None else now
        missing = ((float('nan'),) * 3, float('nan'))
        try:
            if self.shm.map is None and now < self.retry_at:
                return missing
            record = self.shm.read()
            if record is None:
                if self.shm.map is not None and self.last is not None:
                    # 撕裂读：写进程正在更新这 48 字节，不是"没有数据"。
                    # 上一条好记录最多 20 ms 旧，用它；新不新鲜下面照样按年龄判。
                    # （直接写 NaN 会在 120 Hz 控制流里丢掉约 7% 的样本。）
                    self.torn += 1
                    record = self.last
                else:
                    self.retry_at = now + 1.      # 文件不在就别每 8 ms stat 一次
                    return missing
            else:
                self.last = record
            # 年龄按**读取这一刻**算，不用调用方几毫秒前取的 now：否则刚到的指令会被
            # 当成"未来时间戳"丢掉。写进文件的仍是指令自己的时间戳，年龄分析用它去减。
            age = time.monotonic() - record['local_t']
            if not (-self.future_slack <= age <= self.stale_nan):
                return missing                    # 太旧，或远在未来（时钟/记录坏了）
            return tuple(float(v) for v in record['u']), float(record['local_t'])
        except Exception:                         # noqa: BLE001 - 控制循环永不因此停机
            return missing

    def age(self, now=None):
        """最新一条指令的年龄（秒）。

        None = 没有可用数据：共享内存里没有记录，或者记录是断链哨兵（NaN 时间戳）。
        负数 = 时间戳在未来（feed 重启、时钟被改、记录损坏）—— 同样**不是**新鲜数据，
        调用方必须按 0 <= age <= max_age 判断，不能只判 age > max_age。
        """
        now = time.monotonic() if now is None else now
        record = self.shm.read() or self.last
        if record is None:
            return None
        self.last = record
        age = now - record['local_t']
        return age if math.isfinite(age) else None

    def fresh(self, now=None, max_age=None):
        """(是否新鲜, 年龄或 None)。门槛只认这一个函数。

        刚到的指令年龄可能是小负数（控制循环的 now 比它早几毫秒），那是新鲜，不是异常；
        只有远在未来（超过 future_slack_s）才算坏记录。
        """
        age = self.age(now)
        limit = self.max_age if max_age is None else max_age
        return (age is not None and -self.future_slack <= age <= limit), age

    def close(self):
        self.shm.close()


def reader_for_app(app=APP):
    """给 control.py 用：没开启 / 配置缺失 / 任何异常都返回 None（= 不记录底盘列）。"""
    try:
        cfg = load_settings(Path(app) / 'base_velocity.json')
        if not cfg.get('enabled') or cfg.get('source_mode') == 'cat_local':
            return None
        return Reader(cfg)
    except Exception:                             # noqa: BLE001
        return None


class Feed:
    """子进程 → 解析 → 时钟映射 → 共享内存 + 状态文件。"""

    def __init__(self, cfg, duration=None):
        self.cfg = cfg
        self.command = source_command(cfg)
        self.shm = Shm(cfg.get('shm_path') or SHM, write=True)
        self.status_path = expand(cfg.get('status_path') or STATUS)
        self.status_path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = ClockMap(float(cfg.get('clock_window_s') or 20.))
        self.expected_hz = float(cfg.get('expected_hz') or 50.)
        self.timing = FeedTiming(self.status_path, self.expected_hz, cfg.get('max_age_s', .3))
        self.deadline = None if duration is None else time.monotonic() + duration
        self.stop = threading.Event()
        self.arrivals = collections.deque()
        self.jitter = collections.deque()
        self.last_source_t = None
        self.lines = self.rejected = self.restarts = 0
        self.battery = None, None                 # 百分比，本机收到的时刻
        self.state, self.error = 'starting', None

    # -- 解析 ---------------------------------------------------------------
    def reject(self, reason, local_t):
        self.rejected += 1
        self.timing.push(reason, local_t)

    def accept_battery(self, line, local_t):
        """'battery,<源端时间>,<百分比>'。只用于显示和低电量提示，不算手柄样本。"""
        try:
            percent = float(line.strip().split(',')[2])
            if 0 <= percent <= 100:
                self.battery = percent, local_t
        except (ValueError, IndexError):
            pass

    def accept(self, line, local_t):
        parts = line.strip().split(',')
        if len(parts) != 4:
            return self.reject('invalid_format', local_t)
        try:
            source_t, x, y, yaw = (float(p) for p in parts)
        except ValueError:
            return self.reject('invalid_format', local_t)
        if not all(math.isfinite(v) for v in (source_t, x, y, yaw)) or source_t <= 0:
            return self.reject('invalid_value', local_t)
        if max(abs(x), abs(y), abs(yaw)) > LIMIT:
            return self.reject('invalid_value', local_t)
        if self.last_source_t is not None and source_t <= self.last_source_t:
            if source_t < self.last_source_t - 1:
                self.clock.reset()                # 源端重启：旧偏移作废
                self.last_source_t = None
                self.timing.push('clock_reset', local_t)
            else:
                return self.reject('out_of_order', local_t)
        self.last_source_t = source_t
        mapped = self.clock.update(source_t, local_t)
        self.shm.publish(source_t, mapped, x, y, yaw)
        self.timing.push('sample', local_t, source_t, mapped)
        self.lines += 1
        self.arrivals.append(local_t)
        while self.arrivals and local_t - self.arrivals[0] > 2:
            self.arrivals.popleft()
        self.jitter.append((local_t, (local_t - mapped) * 1000))
        while self.jitter and local_t - self.jitter[0][0] > 2:
            self.jitter.popleft()
        return mapped

    # -- 状态 ---------------------------------------------------------------
    def hz(self):
        if len(self.arrivals) < 2:
            return 0.
        span = self.arrivals[-1] - self.arrivals[0]
        return (len(self.arrivals) - 1) / span if span > 0 else 0.

    def write_status(self):
        delays = sorted(value for _, value in self.jitter)
        status = {'updated': time.time(), 'updated_monotonic': time.monotonic(),
                  'state': self.state, 'hz': round(self.hz(), 2),
                  'expected_hz': self.expected_hz,
                  'latency_ms': round(delays[len(delays) // 2], 2) if delays else None,
                  'latency_max_ms': round(delays[-1], 2) if delays else None,
                  'clock_offset_s': self.clock.offset, 'lines': self.lines,
                  'rejected': self.rejected, 'restarts': self.restarts,
                  'pid': os.getpid(), 'error': self.error,
                  'battery_pct': self.battery[0],
                  'battery_age_s': None if self.battery[1] is None else round(time.monotonic() - self.battery[1], 1),
                  'source': ' '.join(self.command),
                  'semantics': 'normalized joystick command u (x, y, yaw) in [-1, 1]; not m/s'}
        temp = self.status_path.with_suffix('.tmp')
        try:
            temp.write_text(json.dumps(status, ensure_ascii=False) + '\n')
            temp.replace(self.status_path)
        except OSError:
            pass

    # -- 主循环 -------------------------------------------------------------
    def run(self):
        try:
            self.timing.thread.start()
        except RuntimeError:
            pass
        try:
            self._run()
        finally:
            self.timing.stop.set()
            if self.timing.thread.is_alive():
                self.timing.thread.join(.2)

    def _run(self):
        backoff = 1.
        while not self.stop.is_set() and not self.expired():
            started = time.monotonic()
            try:
                self.pump()
            except Exception as error:            # noqa: BLE001 - 永远重试，不退出
                self.error = str(error)
            self.state = 'reconnecting'
            self.last_source_t = None
            self.clock.reset()
            self.shm.publish(float('nan'), float('nan'), float('nan'),
                             float('nan'), float('nan'), 0)
            self.write_status()
            if self.stop.is_set() or self.expired():
                break
            backoff = 1. if time.monotonic() - started > 30 else min(backoff * 2, 30.)
            self.restarts += 1
            self.timing.push('reconnect', time.monotonic())
            self.stop.wait(backoff * (.75 + .5 * random.random()))
        self.state = 'stopped'
        self.write_status()

    def expired(self):
        return self.deadline is not None and time.monotonic() >= self.deadline

    def pump(self):
        self.state = 'connecting'
        self.write_status()
        process = subprocess.Popen(self.command, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   bufsize=1, universal_newlines=True)
        stderr = []

        def drain_stderr():
            try:
                stderr.extend(process.stderr.read().splitlines()[-3:])
            except Exception:                     # noqa: BLE001 - 管道随时可能被关掉
                pass

        def heartbeat():
            # 工控机那头的脚本靠 stdin 判断 SSH 还在：心跳断了它就退出，不留孤儿进程。
            # 单独的线程：读数据的循环不能被一次阻塞的写拖住。
            while not self.stop.wait(float(self.cfg.get('heartbeat_s') or 2.)):
                if process.poll() is not None:
                    return
                try:
                    process.stdin.write('B\n')    # B：这一端认得电量行；旧脚本会忽略
                    process.stdin.flush()
                except Exception:                 # noqa: BLE001 - 对面已经走了
                    return

        threading.Thread(target=drain_stderr, name='base-feed-stderr', daemon=True).start()
        threading.Thread(target=heartbeat, name='base-feed-heartbeat', daemon=True).start()
        last_status = 0.
        try:
            for line in process.stdout:
                local_t = time.monotonic()
                if self.stop.is_set() or self.expired():
                    break
                if line.startswith('battery,'):
                    self.accept_battery(line, local_t)
                elif self.accept(line, local_t) is not None:
                    self.state = 'live'
                    self.error = None
                if local_t - last_status >= .5:
                    last_status = local_t
                    self.write_status()
        finally:
            for finish in (process.terminate, process.kill):
                if process.poll() is None:
                    finish()
                    try:
                        process.wait(2)
                    except subprocess.TimeoutExpired:
                        continue
                break
            try:
                process.stdin.close()
                process.stderr.close()
                process.stdout.close()
            except Exception:                     # noqa: BLE001
                pass
        if not self.stop.is_set() and not self.expired():
            detail = ' / '.join(line.strip() for line in stderr if line.strip())
            self.error = ('底盘手柄数据源结束（退出码 %s）' % process.poll()) + (': ' + detail if detail else '')

    def close(self):
        self.stop.set()
        self.shm.close()


def watch_parent(pid, stop):
    def loop():
        while not stop.wait(1):
            try:
                os.kill(pid, 0)
            except OSError:
                stop.set()
                return
    threading.Thread(target=loop, name='base-feed-parent', daemon=True).start()


def single_instance(path):
    """同时只允许一个 feed 写共享内存；已被占用时退出码 3（UI 据此退避重试）。"""
    handle = os.open(str(expand(path)) + '.lock', os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise
    return handle


# -- 离线自检（不连任何机器、不发任何指令）---------------------------------
def selftest():
    failures = []
    random.seed(11)                               # 自检必须可复现

    def check(name, condition, detail=''):
        print(('PASS ' if condition else 'FAIL ') + name +
              (('  ' + str(detail)) if detail and not condition else ''))
        if not condition:
            failures.append(name)

    with tempfile.TemporaryDirectory() as folder:
        shm_path = os.path.join(folder, 'base-command')
        writer, reader = Shm(shm_path, write=True), Reader({'shm_path': shm_path, 'stale_nan_s': 1.})
        ok = True
        for n in range(500):
            source_t, local_t = 1000. + n * .02, 5000. + n * .02
            u = (round(random.uniform(-1, 1), 4), round(random.uniform(-1, 1), 4),
                 round(random.uniform(-1, 1), 4))
            writer.publish(source_t, local_t, *u)
            back = reader.shm.read()
            ok &= (back is not None and back['source_t'] == source_t and back['local_t'] == local_t
                   and all(abs(a - b) < 1e-6 for a, b in zip(back['u'], u)))
        check('seqlock 读写 500 条数值与时间戳一致', ok)

        writer.map[0:8] = HEAD.pack(writer.counter + 7)     # 模拟写到一半
        check('撕裂读被识别（返回 None，不返回半条记录）', reader.shm.read() is None)
        # 12-10 episode 1418 的教训：撞上写进程正在更新时写 NaN，120 Hz 控制流丢了 7% 的样本。
        # 撕裂读 = 写进程正在更新，不是没有数据；上一条好记录最多 20 ms 旧，必须用它。
        writer.publish(500., time.monotonic(), .11, .22, .33)
        good = reader.sample()
        writer.map[0:8] = HEAD.pack(writer.counter + 7)     # 又写到一半
        torn_u, torn_t = reader.sample()
        check('撕裂读时退回上一条好记录，而不是丢掉这个控制周期',
              not math.isnan(torn_t) and abs(torn_t - good[1]) < 1e-9
              and all(abs(a - b) < 1e-6 for a, b in zip(torn_u, good[0])))
        check('撕裂读被计数（诊断用）', reader.torn >= 1)
        writer.publish(1., 2., .1, .2, .3)
        check('写完后恢复可读', reader.shm.read() is not None)

        now = time.monotonic()                    # 新鲜度按真实单调时钟判，时间戳要真实
        writer.publish(1., now - .05, .4, -.2, .9)
        u, stamp = reader.sample(now)
        check('新鲜样本原样返回（u 不做任何缩放）',
              abs(u[0] - .4) < 1e-6 and abs(u[1] + .2) < 1e-6 and abs(u[2] - .9) < 1e-6
              and abs(stamp - (now - .05)) < 1e-6)
        ok, age = reader.fresh(now, .3)
        check('新鲜样本：fresh() 为真，年龄 50 ms', ok is True and abs(age - .05) < 1e-6)
        writer.publish(1., now - 5., .4, -.2, .9)
        u, stamp = reader.sample(now)
        check('超过 stale_nan_s 的样本退化成 NaN', all(math.isnan(v) for v in u) and math.isnan(stamp))

        # 门槛不能只判 age > max_age，下面三种都要分清
        writer.publish(1., now + 30., .4, -.2, .9)        # 远在未来：坏记录
        fresh, age = reader.fresh(now, .3)
        check('远在未来的时间戳（负年龄）不算新鲜', fresh is False and age is not None and age < 0)
        u, stamp = reader.sample(now)
        check('远在未来的时间戳也不会被写进数据集', all(math.isnan(v) for v in u) and math.isnan(stamp))
        # "刚到几毫秒"的指令必须留下：控制循环的 now 取在周期开头，几毫秒后才读这里。
        # episode 1418/1419 就是因为把这些当坏数据丢了，120 Hz 控制流缺了 6~12%。
        writer.publish(1., time.monotonic() + .004, .4, -.2, .9)
        u, stamp = reader.sample(time.monotonic() - .003)
        check('比控制周期 now 新几毫秒的指令要留下（这是最新鲜的数据）',
              not math.isnan(stamp) and abs(u[0] - .4) < 1e-6)
        fresh, age = reader.fresh(max_age=.3)
        check('刚到的指令门槛判为新鲜（年龄可以是小负数）', fresh is True and age < 0)
        writer.publish(float('nan'), float('nan'), float('nan'), float('nan'), float('nan'), 0)
        fresh, age = reader.fresh(now, .3)
        check('断链哨兵（NaN 时间戳）既不新鲜、年龄也是 None（不能当成 0）',
              fresh is False and age is None)
        writer.publish(1., now - 2., .4, -.2, .9)
        fresh, age = reader.fresh(now, .3)
        check('普通超龄仍然判为不新鲜', fresh is False and abs(age - 2.) < 1e-6)
        reader.close()

        missing = Reader({'shm_path': os.path.join(folder, 'nope')})
        u, stamp = missing.sample()
        check('共享内存不存在时返回 NaN 且不抛错', all(math.isnan(v) for v in u) and math.isnan(stamp))

    # 固定种子：时钟映射的偏差只取决于窗口内见过的最小延迟，预热阶段天然偏大。
    rng = random.Random(7)
    clock, offset, worst, early = ClockMap(20.), 1234.5678, 0., 0.
    for n in range(1000):
        source_t = 100. + n * .02
        local_t = source_t + offset + rng.expovariate(1 / .004)
        error = clock.update(source_t, local_t) - (source_t + offset)
        early = min(early, error)
        if n >= 100:                              # 预热 2 秒之后
            worst = max(worst, abs(error))
    check('时钟映射预热后偏差 < 1 ms（滑动最小值滤掉 SSH 抖动）', worst < .001)
    check('映射出来的时刻永不早于源端发出时刻', early >= -1e-9)
    clock.update(100.5, 100.5 + offset + 5.)
    check('一次 5 秒延迟不污染偏移估计', abs(clock.offset - offset) < .001)

    feed = Feed({'shm_path': os.path.join(tempfile.mkdtemp(), 'shm'),
                 'status_path': os.path.join(tempfile.mkdtemp(), 'status.json'),
                 'source_command': ['true']})
    base = 10.
    check('正常行被接受', feed.accept('100.0,0.5,-0.25,1.0', base) is not None)
    bad = [('字段数不对', '100.1,0.5,0.5'), ('非数字', '100.1,a,b,c'),
           ('超出 [-1,1] 很多', '100.1,9.0,0,0'), ('NaN', '100.1,nan,0,0'),
           ('时间戳倒退', '99.9,0,0,0'), ('重复时间戳', '100.0,0,0,0')]
    for name, line in bad:
        base += .02
        check('坏数据被丢弃：' + name, feed.accept(line, base) is None)
    check('坏数据计数正确', feed.rejected == len(bad))
    feed.close()

    # 两跳都必须用那把专用受限钥匙：ProxyJump 起的子 ssh 不继承命令行 -i
    command = source_command({'source': {'host': 'galileo@192.168.99.106', 'jump': 'cat@192.168.56.1',
                                         'identity': '/home/arm/.ssh/id_x1w_base'}})
    proxy = next((part for part in command if part.startswith('ProxyCommand=')), '')
    check('SSH 目标用专用 identity', '-i' in command and '/home/arm/.ssh/id_x1w_base' in command)
    check('跳板那一跳也用同一把 identity（不是默认钥匙/agent）',
          '-i /home/arm/.ssh/id_x1w_base' in proxy and '-W %h:%p' in proxy
          and proxy.endswith('cat@192.168.56.1'), proxy)
    check('只用这把钥匙（IdentitiesOnly），两跳都设',
          command.count('IdentitiesOnly=yes') == 1 and 'IdentitiesOnly=yes' in proxy)
    check('没有配跳板时不生成 ProxyCommand',
          not any(p.startswith('ProxyCommand=') for p in
                  source_command({'source': {'host': 'galileo@192.168.99.106'}})))
    check('配了 known_hosts 就连同 StrictHostKeyChecking 一起设',
          'StrictHostKeyChecking=yes' in source_command(
              {'source': {'host': 'h', 'known_hosts': '/tmp/kh'}}))

    print('selftest: %d failed' % len(failures))
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(description='X1W 底盘手柄指令 → ARM 共享内存（只读，不发任何运动指令）')
    parser.add_argument('--settings', default=str(SETTINGS))
    parser.add_argument('--parent-pid', type=int, default=0)
    parser.add_argument('--duration', type=float, default=None, help='跑 N 秒后退出（测试用）')
    parser.add_argument('--source-command', default=None, help='覆盖数据源命令（测试用）')
    parser.add_argument('--selftest', action='store_true', help='纯离线自检')
    args = parser.parse_args()
    if args.selftest:
        return selftest()
    cfg = load_settings(args.settings)
    if cfg.get('source_mode') == 'cat_local':
        print('底盘手柄由 RK3588 直采，无需启动主机转发', file=sys.stderr)
        return 0
    if args.source_command:
        cfg['source_command'] = shlex.split(args.source_command)
    if not cfg.get('enabled') and not args.source_command:
        print('base_velocity.json 未启用底盘手柄采集', file=sys.stderr)
        return 0
    lock = single_instance(cfg.get('shm_path') or SHM)
    if lock is None:
        print('已有 base_feed 在运行', file=sys.stderr)
        return 3
    feed = Feed(cfg, duration=args.duration)
    if args.parent_pid:
        watch_parent(args.parent_pid, feed.stop)
    try:
        feed.run()
    except KeyboardInterrupt:
        pass
    finally:
        feed.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
