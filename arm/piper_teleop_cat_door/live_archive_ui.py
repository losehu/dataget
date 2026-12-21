"""Bottom status bar for 边录边传 (live archive) + supervision of its background process.

teleop.py calls exactly three functions (inserted by patch_live_archive.py):
  start(app)   after the layout is built — launches arm/piper_live_archive/live_archive.py
  tick(app)    from App.tick — refreshes the bar from the archiver's status.json
  close(app)   from App.close — leaves the archiver running so it can finish the backlog
The archiver never touches the collector's data path; if it dies or is not installed the
collector is unaffected and the bar just says so.
"""
import fcntl
import json
import os
from pathlib import Path
import subprocess
from collector_support import StatusCache
import threading
import time
import tkinter as tk

ARCHIVER = Path.home() / 'piper_live_archive' / 'live_archive.py'
STATUS = Path.home() / '.cache' / 'piper-live-archive' / 'status.json'
LOCK_RETRY = 1.0
RESTART_INTERVAL = 20.0
BG = '#101827'
LABELS = {'starting': '启动中', 'waiting': '空闲（无可传条目）', 'waiting_storage': '等待 LubanCat 挂载',
          'transferring': '传输中', 'paused_follow': '跟随中已暂停', 'paused_recording': '录制中已暂停', 'paused_quiet': '录制刚结束，等待中',
          'verifying': '校验视频',
          'stopped': '已停止', 'error': '异常', 'not_installed': '未安装'}


def settings(app):
    """App-directory live_archive.json. config.json is not used: teleop.py rewrites it."""
    path = Path(app.config_path).resolve().parent / 'live_archive.json'
    try:
        return path, json.loads(path.read_text())
    except (OSError, ValueError):
        return path, {}


def human(n):
    return '—' if not isinstance(n, (int, float)) else '%.1f GB' % (n / 1e9)


NORMAL, CAUTION, ERROR = '#8ad8ff', '#ffdc8c', '#ff7777'


class ArchiveBar:
    """Give each field its own cell. Neither traffic nor alerts change the layout."""
    def __init__(self, window):
        self.frame = tk.Frame(window, bg=BG)
        self.frame.pack(side='bottom', fill='x', padx=14, pady=(0, 4))
        self.cells = []
        self.details = tk.StringVar(master=window)
        for weights in ((21, 20, 19, 19, 21), (25, 6, 9, 60)):
            row = tk.Frame(self.frame, bg=BG)
            row.pack(fill='x')
            for col, weight in enumerate(weights):
                row.columnconfigure(col, weight=weight, uniform='archive')
                # Explicit width and height prevent Tk from resizing the camera
                # panes even when a long path or a multiline error arrives.
                cell = tk.Label(row, bg=BG, fg=NORMAL, font=('Sans', 10), width=1,
                                height=1, anchor='w', borderwidth=0, padx=0, pady=1)
                cell.grid(row=0, column=col, sticky='ew')
                self.cells.append(cell)
        self.last = None

    def show(self, fields, colour):
        for i, (cell, value) in enumerate(zip(self.cells, fields)):
            if self.last is None or self.last[0][i] != value or self.last[1] != colour:
                cell.configure(text=' '.join(value.splitlines()), fg=colour)
        self.details.set('  |  '.join(value for value in fields if value))
        self.last = fields, colour


def _show(state, fields, colour):
    if (fields, colour) != state['shown']:
        state['bar'].show(fields, colour)
        state['shown'] = fields, colour


def _notice(state, text, colour):
    _show(state, ('边录边传', '待传 —', '本次已搬 —', 'H.265 已验 —',
                  'LubanCat 剩余 —', '当前文件 —', '—', '—', text), colour)


def start(app):
    """Never raise: this runs inside App.__init__, before the collector is usable."""
    app.live_archive = None
    try:
        path, cfg = settings(app)
        if not cfg.get('enabled') or app.library is None:
            return
        bar = ArchiveBar(app.window)
        state = dict(bar=bar, proc=None, shown=None, settings=path, note=None, closed=threading.Event())
        state["cache"] = StatusCache(STATUS)
        app.live_archive = state
        _notice(state, '启动中', NORMAL)
        state['worker'] = threading.Thread(target=_supervise, args=(state,),
                                           name='live-archive-supervisor', daemon=True)
        state['worker'].start()
    except Exception as error:                      # noqa: BLE001 - collector must still start
        print('live archive UI disabled:', error)
        app.live_archive = None


def _archive_busy():
    """Probe the prior session without taking over its lock or changing its files."""
    try:
        with STATUS.with_name('lock').open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        pass
    except BlockingIOError:
        return True
    return False


def _supervise(state):
    """Keep process launches, lock probes and waits off the Tk heartbeat thread."""
    closed = state['closed']
    while not closed.is_set():
        started = time.monotonic()
        try:
            if not ARCHIVER.exists():
                state['note'] = ('边录边传：未安装 ' + str(ARCHIVER), CAUTION)
                closed.wait(3600)
                continue
            if _archive_busy():
                # Keep displaying the previous archiver's progress while it drains.
                state['note'] = None
                closed.wait(LOCK_RETRY)
                continue
            if closed.is_set():
                return
            proc = subprocess.Popen(
                [str(ARCHIVER), '--settings', str(state['settings']), '--parent-pid', str(os.getpid())],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True)
            state['proc'] = proc
            state['note'] = None
            while proc.poll() is None:
                if closed.wait(.5):
                    return
            if proc.returncode == 3:
                # Another process won the race between the probe and the child's exclusive lock.
                closed.wait(LOCK_RETRY)
                continue
        except OSError as error:
            state['note'] = ('边录边传无法启动：%s' % error, ERROR)
        finally:
            state['proc'] = None
        closed.wait(max(0, started + RESTART_INTERVAL - time.monotonic()))


def tick(app):
    """Never raise and never block: App.tick feeds the 0.6 s control watchdog after this."""
    try:
        _tick(app)
    except Exception as error:                      # noqa: BLE001
        try:
            state = getattr(app, 'live_archive', None)
            _notice(state, '边录边传状态读取失败：%s' % error, CAUTION)
        except Exception:                           # noqa: BLE001 - never reach App.tick
            print('live archive UI error:', error)


def _tick(app):
    state = getattr(app, 'live_archive', None)
    if not state:
        return
    note = state['note']
    if note:
        _notice(state, *note)
        return
    status = state['cache'].value
    if not status:
        return
    now = time.time()
    if now - float(status.get('updated') or 0) > 30 and status.get('state') not in ('stopped', 'not_installed'):
        _notice(state, '状态超过 30 秒未更新', CAUTION)
        return
    _show(state, *archive_fields(status, now))


def archive_fields(status, now):
    name = LABELS.get(status.get('state'), status.get('state', '?'))
    if status.get('state') == 'verifying' and status.get('verifying_id'):
        name += ' #%s' % status['verifying_id']
    backlog = status.get('backlog_episodes')
    waiting = '待传 —' if backlog is None else '待传 %d 条 / %s' % (backlog, human(status.get('backlog_bytes')))
    age = now - (status.get('backlog_updated') or status.get('updated', now))
    if backlog and age > 10:
        waiting += '  %d秒前' % age
    moved = '本次已搬 %d 条 / %s' % (status.get('moved', 0), human(status.get('bytes')))
    checked = 'Cat 硬编 H.265 已验 %d 条' % status.get('cat_hevc_verified', 0)
    free = status.get('cat_free')
    stale = now - (status.get('free_updated') or status.get('updated', now)) > 10 or (
        'free_updated' not in status and status.get('current'))
    space = 'LubanCat 剩余 %s%s' % (human(free), '（待刷新）' if stale else '')

    filename, progress, speed = '当前文件 —', '—', '—'
    current = status.get('current')
    if isinstance(current, dict) and current.get('rel'):
        filename = Path(current['rel']).name
        progress = '%d%%' % (100 * current.get('done', 0) // max(current.get('size', 1), 1))
        if status.get('state') == 'transferring':
            speed = '%.0f MB/s' % (current.get('mb_s') or 0)

    pack = status.get('hevc') or {}
    alerts, notes = [], []
    if isinstance(free, (int, float)) and free < 5e9:
        alerts.append('空间不足 5 GB，请留出归档时间')
    if status.get('unconfirmed'):
        alerts.append('⚠ %d 条删除未确认（%s），ARM 副本已保留' % (
            len(status['unconfirmed']), '、'.join(str(i) for i in status['unconfirmed'][:5])))
    failures = status.get('video_verify_errors')
    if failures:
        alerts.append('视频校验失败 #%s，Cat 原件保留' % '、'.join(list(failures)[:5]))
    problem = status.get('worker_error') or status.get('compression_error') or pack.get('error')
    if problem:
        alerts.append('H.265 异常 · 原件保留：' + str(problem))
    if status.get('error'):
        alerts.append(str(status['error']))
    if status.get('unconfirmed'):
        alerts.append(status.get('warning') or '见 log.jsonl')
    if pack.get('queued') or pack.get('done'):
        notes.append('ARM H.265 CRF 21 · 已压 %d 条 · 待压 %d 条' % (pack.get('done', 0), pack.get('queued', 0)))
    diagnostics = status.get('diagnostic_ids')
    if diagnostics:
        ids = '、'.join(str(i) for i in diagnostics[:3])
        notes.append('中止录像 #%s%s 已存诊断副本，Cat 原件保留' %
                     (ids, ' 等 %d 条' % len(diagnostics) if len(diagnostics) > 3 else ''))
    message = '  |  '.join(alerts + notes)
    fields = ('边录边传 ' + name, waiting, moved, checked, space, filename, progress, speed, message)
    return fields, ERROR if alerts else CAUTION if stale else NORMAL


def close(app):
    """Leave the archiver running: it drains the backlog after the collector exits."""
    state = getattr(app, 'live_archive', None)
    if state:
        state['closed'].set()
        state['cache'].close()
        state['proc'] = None
