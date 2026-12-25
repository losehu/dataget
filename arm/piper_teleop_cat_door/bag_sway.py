"""How far the gripped bag swings, measured live in the wrist view.

A small network marks the bag body, corners on it are tracked, and their turn and
stretch about the fingertips give the swing. All of it runs in a separate low
priority process. A failure here only means "not measured": it never touches
following, recording or saving.
"""
from collections import deque
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time

LIMIT_DEG = 9.
MODEL = Path(__file__).with_name('bag_sway.onnx')
RATE = 15                          # the wrist preview's rate, and the filter's
SETTLE = 8                         # filter samples before a level counts
OPENED, CLOSED = .03, .02          # follower gripper, metres
GRIP_DELAY = 1.                    # seconds after closing before measuring starts
MIN_AREA = .04                     # visible body of the held bag, share of the picture
HEAD = struct.Struct('!Iid')       # JPEG size, grasp, capture time
# Second-order Butterworth band-pass, 0.7 to 5 Hz at 15 samples a second.
SECTIONS = ((.3637565837791784, .7275131675583568, .3637565837791784, .563714218347037, .274934289674615),
            (1., -2., 1., -1.5887120440783118, .6712018877830932))


class Level:
    """Amplitude in degrees over the last second, from unevenly timed angles."""

    def __init__(self):
        self.last = None
        self.count = 0
        self.state = [[[0., 0.], [0., 0.]] for _ in SECTIONS]
        self.squares = deque(maxlen=RATE)
        self.recent = deque(maxlen=3)

    def _filter(self, value, axis):
        for (b0, b1, b2, a1, a2), state in zip(SECTIONS, self.state):
            z = state[axis]
            out = b0*value + z[0]
            z[0] = b1*value - a1*out + z[1]
            z[1] = b2*value - a2*out
            value = out
        return value

    def add(self, t, angles):
        """Returns the level, or None while the filter settles."""
        if self.last is None:
            self.origin, self.next = angles, t
            self.last = t, angles
        t0, before = self.last
        while self.next <= t + 1e-9:
            share = (self.next-t0) / (t-t0) if t > t0 else 1.
            self.squares.append(sum(
                self._filter(a + (b-a)*share - zero, axis)**2
                for axis, (a, b, zero) in enumerate(zip(before, angles, self.origin))))
            self.count += 1
            self.next += 1 / RATE
            if self.count >= SETTLE:
                self.recent.append(math.sqrt(2*sum(self.squares)/len(self.squares)))
        self.last = t, angles
        # Three in a row, so one bad picture cannot raise an alarm.
        return min(self.recent) if len(self.recent) == 3 else None


class Tracker:
    """One grasp at a time. Pictures are 384 x 216, BGR."""
    SIZE = (384, 216)
    PIVOT = (192., 186.)                   # between the fingertips
    MAX_GAP = .4

    def __init__(self, model=MODEL):
        import cv2
        import numpy
        self.cv2, self.np = cv2, numpy
        cv2.setNumThreads(2)               # one efficiency core of an Ultra 7 155H needs 61 ms, two 37
        self.net = cv2.dnn.readNetFromONNX(str(model))
        self.fingers = numpy.array([[150, 216], [185, 150], [199, 150], [234, 216]])
        self.kernel = numpy.ones((5, 5), numpy.uint8)
        self.lk = dict(winSize=(31, 31), maxLevel=3, criteria=(3, 20, .03))
        self.grasp()

    def grasp(self):
        """The gripper closed again: nothing is known to be in it yet."""
        self.gripped = False
        self.near = deque(maxlen=RATE)
        self.reset()

    def reset(self):
        self.before = None
        self.total = [0., 0.]
        self.level = Level()
        self.quality = deque(maxlen=RATE)

    def segment(self, picture):
        """The body of the bag in the gripper. The network leaves all other bags out."""
        blob = self.cv2.dnn.blobFromImage(picture, 1, self.SIZE, swapRB=True)
        self.net.setInput(blob)
        return (self.net.forward()[0].argmax(0) == 1).astype(self.np.uint8)

    def motion(self, old, new, mask):
        """Turn and stretch about the fingertips in degrees, None when lost."""
        cv2, np = self.cv2, self.np
        mask = cv2.erode(mask*255, self.kernel)
        cv2.fillPoly(mask, [self.fingers], 0)
        points = cv2.goodFeaturesToTrack(old, 150, .005, 6, mask=mask)
        if points is None or len(points) < 10:
            return None
        moved, ahead, _ = cv2.calcOpticalFlowPyrLK(old, new, points, None, **self.lk)
        back, behind, _ = cv2.calcOpticalFlowPyrLK(new, old, moved, None, **self.lk)
        points, moved, back = points[:, 0], moved[:, 0], back[:, 0]
        arm = points - self.PIVOT
        reach = np.hypot(*arm.T)
        keep = (ahead & behind).astype(bool)[:, 0] & (np.hypot(*(back-points).T) < .7) & (reach > 35)
        if keep.sum() < 10:
            return None
        arm, reach, step = arm[keep], reach[keep]**2, (moved-points)[keep]
        return [math.degrees(np.median(part/reach)) for part in
                (arm[:, 0]*step[:, 1]-arm[:, 1]*step[:, 0], (arm*step).sum(1))]

    def feed(self, t, picture):
        """Swing in degrees, None when it cannot be measured, and whether a bag is held."""
        if picture.shape[1::-1] != self.SIZE:
            picture = self.cv2.resize(picture, self.SIZE, interpolation=self.cv2.INTER_AREA)
        grey = self.cv2.cvtColor(picture, self.cv2.COLOR_BGR2GRAY)
        if self.before is not None and not 0 < t-self.before[0] <= self.MAX_GAP:
            self.reset()
        if self.before is not None:
            step = self.motion(self.before[1], grey, self.before[2])
            self.quality.append((step is not None, float(self.before[2].mean())))
            if step is not None:
                self.total = [a+b for a, b in zip(self.total, step)]
        level = self.level.add(t, tuple(self.total))
        mask = self.segment(picture)
        self.before = t, grey, mask
        # Seen for most of a second, it is in there until the gripper opens, even if
        # it is hidden for a moment.
        self.near.append(float(mask.mean()) >= MIN_AREA)
        self.gripped = self.gripped or (len(self.near) >= SETTLE and sum(self.near) >= .8*len(self.near))
        if self.quality:
            tracked = sum(good for good, _ in self.quality) / len(self.quality)
            area = sorted(area for _, area in self.quality)[len(self.quality)//2]
            if tracked < .6 or area < MIN_AREA:
                level = None
        return level if self.gripped else None, self.gripped


def worker_cpus(freqs=None, efficient=None):
    """The efficiency cores, without the low power pair of a Core Ultra: those need
    95 ms for a picture, more than the 67 between two. Empty when all cores are alike."""
    from control_timing import _cpu_max_freqs, _performance_cpus
    freqs = _cpu_max_freqs() if freqs is None else freqs
    if efficient is None:
        try:
            efficient = Path('/sys/devices/cpu_atom/cpus').read_text()
        except OSError:
            efficient = ''
    slower = set()
    for part in filter(None, efficient.strip().split(',')):
        first, _, last = part.partition('-')
        slower.update(range(int(first), int(last or first) + 1))
    slower = slower & set(freqs) or set(freqs) - _performance_cpus(freqs)
    top = max((freqs[cpu] for cpu in slower), default=0)
    return {cpu for cpu in slower if freqs[cpu] >= .8*top}


def worker():
    import cv2
    import numpy as np
    try:
        os.nice(5)
        cpus = worker_cpus()
        if cpus:
            os.sched_setaffinity(0, cpus)        # leave the fast cores to arm control
    except (ImportError, OSError, AttributeError, ValueError):
        pass
    source, output = sys.stdin.buffer, sys.stdout
    tracker, grasp = Tracker(), None
    print(json.dumps(dict(ready=True)), file=output, flush=True)
    while True:
        head = source.read(HEAD.size)
        if len(head) < HEAD.size:
            return
        size, number, t = HEAD.unpack(head)
        picture = cv2.imdecode(np.frombuffer(source.read(size), np.uint8), cv2.IMREAD_COLOR)
        if picture is None:
            continue
        if number != grasp:
            tracker.grasp()
            grasp = number
        level, held = tracker.feed(t, picture)
        # Rounded here, so the alarm, the mark and the number on screen always agree.
        level = None if level is None else round(level, 1)
        print(json.dumps(dict(t=t, grasp=grasp, level=level, held=held)), file=output, flush=True)


class SwayMonitor:
    """The window's side. Only `update` and `summary` run on the UI thread."""

    def __init__(self, camera, limit=LIMIT_DEG, command=None, clock=time.monotonic):
        self.camera, self.limit, self.clock = camera, float(limit), clock
        self.command = command or (sys.executable, '-B', __file__, '--worker')
        self.lock = threading.Condition()
        self.waiting = deque(maxlen=3)            # a slow detector skips pictures
        self.results = deque(maxlen=30*60*RATE)   # half an hour
        self.held = deque(maxlen=4000)            # [start, end] of each grasp
        self.grasp = 0
        self.opened = self.holding = False
        self.accept_from = 0.
        self.episode = None
        self.ended = None                         # (episode, when its recording stopped)
        self.sounded = self.checked = -math.inf
        self.armed = True
        self.ready = self.closed = False
        self.error = None
        self.process = None
        threading.Thread(target=self._run, name='bag-sway', daemon=True).start()

    # --- detector process -------------------------------------------------
    def _run(self):
        for attempt in range(3):
            try:
                with self.lock:
                    if self.closed:
                        return
                    self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE,
                                                    stdout=subprocess.PIPE, bufsize=0)
                process = self.process
                threading.Thread(target=self._send, args=(process,), name='bag-sway-send', daemon=True).start()
                with os.fdopen(os.dup(process.stdout.fileno()), 'rb') as lines:
                    for line in lines:
                        reply = json.loads(line)
                        with self.lock:
                            if reply.get('ready'):
                                self.ready, self.error = True, None
                            else:
                                self.results.append(reply)
                reason = '检测进程已退出（%s）' % process.wait(5)
            except Exception as error:
                reason = str(error) or type(error).__name__
            with self.lock:
                self.ready, self.error = False, reason
                self.lock.notify_all()
                if self.process is not None:
                    self.process.kill()
                    self.process.stdin.close()
                    self.process.stdout.close()
                if self.closed:
                    return
            print('晃动检测中断：%s' % reason, flush=True)
            time.sleep(2)

    def _send(self, process):
        try:
            while True:
                with self.lock:
                    while not self.waiting or not self.ready:
                        if self.closed or process is not self.process or process.poll() is not None:
                            return
                        self.lock.wait(.5)
                    grasp, t, jpeg = self.waiting.popleft()
                data = memoryview(HEAD.pack(len(jpeg), grasp, t) + jpeg)
                while data:                       # an unbuffered pipe may take part of it
                    data = data[process.stdin.write(data):]
        except (OSError, ValueError):
            pass

    def frame(self, name, item):
        """From the camera thread, for every valid preview. Never waits."""
        if name != self.camera or not self.holding or item['t'] < self.accept_from:
            return
        with self.lock:
            self.waiting.append((self.grasp, item['t'], bytes(item['jpeg'])))
            self.lock.notify_all()

    # --- UI thread --------------------------------------------------------
    def update(self, following, gripper, episode, recording):
        """Ten times a second. True when the operator should hear the alarm."""
        now = self.clock()
        # A grasp starts with opening the gripper during this very recording. It is
        # also closed, and empty, on the way to the bag and after putting it down.
        if not following or episode is None or episode is not self.episode or episode.stop.is_set():
            self.opened = False
        elif gripper is not None and gripper > OPENED:
            self.opened = True
        holding = self.opened and (
            self.holding if gripper is None else gripper < CLOSED)
        if holding and not self.holding:
            self.grasp += 1
            self.accept_from = now + GRIP_DELAY
            self.held.append([self.accept_from, now])
        elif self.holding:
            self.held[-1][1] = now
        self.holding = holding
        if episode is not self.episode:
            self.episode, self.ended = episode, None
            self.sounded, self.armed = -math.inf, True
        if episode is not None and self.ended is None and episode.stop.is_set():
            self.ended = now
        if not recording or not holding or episode is None:
            return False
        # Every result since the last call: a short peak must not slip between two.
        fresh, since = [], max(self.checked, now-.7, episode.started)
        with self.lock:
            for result in reversed(self.results):
                if result['t'] <= since:
                    break
                fresh.append(result)
        if fresh:
            self.checked = fresh[0]['t']
        levels = [r['level'] for r in fresh if r['grasp'] == self.grasp and r['level'] is not None]
        if not levels:
            return False
        if min(levels) < .8*self.limit:
            self.armed = True
        if (max(levels) < self.limit or now-self.sounded < 2
                or not (self.armed or now-self.sounded >= 4)):
            return False
        self.sounded, self.armed = now, False
        return True

    def summary(self, episode):
        """What was measured during one recording, for its saved report."""
        start = episode.started
        end = self.ended if episode is self.episode and self.ended is not None else self.clock()
        gripped = sum(max(0., min(b, end)-max(a, start)) for a, b in self.held)
        with self.lock:
            rows = [r for r in self.results if start <= r['t'] <= end]
            broken = not self.ready
        levels = [(r['level'], r['t']) for r in rows if r['level'] is not None]

        def seconds(times):
            # Each result stands for the time to the next one, a gap for one picture.
            times = times + [times[-1] + 1/RATE] if times else []
            return [b-a if b-a < .2 else 1/RATE for a, b in zip(times, times[1:])]
        held = sum(seconds([r['t'] for r in rows if r['held']]))
        report = dict(version=2, status='measured', max_deg=None, over_limit=False, limit_deg=self.limit,
                      over_s=0., max_at_s=None, held_s=round(held, 2), measured_s=0.)
        if levels:
            peak, when = max(levels)
            spans = seconds([t for _, t in levels])
            report.update(max_deg=peak, over_limit=peak >= self.limit,
                          max_at_s=round(when-start, 2), measured_s=round(sum(spans), 2),
                          over_s=round(sum(s for (level, _), s in zip(levels, spans) if level >= self.limit), 2))
            if report['measured_s'] < .5*held:
                report['status'] = 'partly_measured'
        elif gripped < .5:
            report['status'] = 'no_grasp'
        elif not rows:
            report['status'] = 'detector_off' if broken else 'no_picture'
        elif held < 1:
            report['status'] = 'no_bag'
        else:
            report['status'] = 'lost'
        return report

    def annotate(self, episode):
        """Add the result to a finished recording's report. Never raises."""
        try:
            if getattr(episode, 'start_rejected', False) is True:
                return
            report = self.summary(episode)
            episode.quality['bag_sway'] = report
            if report['over_limit']:
                episode.quality['bag_sway_alert'] = True
        except Exception as error:
            print('晃动结果未写入：%s' % (str(error) or type(error).__name__), flush=True)

    def close(self):
        with self.lock:
            self.closed = True
            process = self.process
            self.lock.notify_all()
        if process is not None:
            process.kill()


UNMEASURED = {
    'no_grasp': '没有夹住东西',
    'no_bag': '夹爪处没看到袋子',
    'lost': '画面太近或太糊',
    'no_picture': '没有收到腕部画面',
    'detector_off': '检测没有运行',
}


def note(entry):
    """One line for the bottom of the window after each save."""
    report = entry.get('quality', {}).get('bag_sway')
    if not isinstance(report, dict):
        return ''
    head = '第 %06d 条' % entry['id']
    if report.get('max_deg') is None:
        return head + '晃动未测出（%s）' % UNMEASURED.get(report.get('status'), '原因不明')
    text = head + '最大晃动 %.1f°' % report['max_deg']
    if report.get('over_limit'):
        text += '，超过 %g°，已标注' % report['limit_deg']
    elif report.get('status') == 'partly_measured':
        text += '（只测到一部分）'
    return text


class Readout:
    """What the window shows: the last kept recording's angle and two averages."""

    def __init__(self):
        self.last = None            # (recording, report)
        self.count, self.total = 0, 0.
        self.today = None           # [recordings, sum], None when the board does not tell

    def saved(self, entry):
        report = entry.get('quality', {}).get('bag_sway')
        self.last = (entry['id'], report) if isinstance(report, dict) else None
        if self.last and report.get('max_deg') is not None:
            self.count += 1
            self.total += report['max_deg']

    def lines(self):
        """The large angle, whether it is over the limit, and the small lines beside it."""
        angle, over, about = '—', False, '保存后显示最大晃动角度'
        if self.last:
            number, report = self.last
            over = bool(report.get('over_limit'))
            about = '第 %06d 条' % number
            if report.get('max_deg') is None:
                about = '未测出：' + UNMEASURED.get(report.get('status'), '原因不明')
            else:
                angle = '%.1f°' % report['max_deg']
                about += (' · 超过 %g°' % report['limit_deg'] if over else
                          ' · 只测到部分' if report.get('status') == 'partly_measured' else '最大晃动')

        def average(name, count, total):
            return '%s平均 %s' % (name, '%.1f°（%d 条）' % (total/count, count) if count else '—')
        lines = [about, average('本次', self.count, self.total)]
        if self.today is not None:
            lines.append(average('今天', *self.today))
        return angle, over, tuple(lines)


if __name__ == '__main__' and sys.argv[1:] == ['--worker']:
    worker()
