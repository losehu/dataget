"""Bottom status bar for 边录边传 (live archive) + supervision of its background process.

teleop.py calls exactly three functions (inserted by patch_live_archive.py):
  start(app)   after the layout is built — launches arm/piper_live_archive/live_archive.py
  tick(app)    from App.tick — refreshes the bar from the archiver's status.json
  close(app)   from App.close — leaves the archiver running so it can finish the backlog
The archiver never touches the collector's data path; if it dies or is not installed the
collector is unaffected and the bar just says so.
"""
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import tkinter as tk

ARCHIVER = Path.home() / 'piper_live_archive' / 'live_archive.py'
STATUS = Path.home() / '.cache' / 'piper-live-archive' / 'status.json'
BG = '#101827'
LABELS = {'starting': '启动中', 'waiting': '空闲（无可传条目）', 'waiting_storage': '等待 LubanCat 挂载',
          'transferring': '传输中', 'paused_recording': '录制中已暂停', 'paused_quiet': '录制刚结束，等待中',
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


def start(app):
    """Never raise: this runs inside App.__init__, before the collector is usable."""
    app.live_archive = None
    try:
        path, cfg = settings(app)
        if not cfg.get('enabled') or app.library is None:
            return
        bar = tk.Label(app.window, bg=BG, fg='#8ad8ff', font=('Sans', 10), anchor='w')
        bar.pack(side='bottom', fill='x', padx=14, pady=(0, 4))
        app.live_archive = dict(bar=bar, proc=None, next_start=0, shown=None, settings=path, note=None)
        _spawn(app)
    except Exception as error:                      # noqa: BLE001 - collector must still start
        print('live archive UI disabled:', error)
        app.live_archive = None


def _spawn(app):
    """Fork off the UI thread: App.tick must stay quick, it feeds the control watchdog."""
    state = app.live_archive
    state['next_start'] = time.monotonic() + 20
    state['proc'] = None
    if not ARCHIVER.exists():
        state['note'] = ('边录边传：未安装 ' + str(ARCHIVER), '#ffdc8c')
        state['next_start'] = time.monotonic() + 3600
        return
    threading.Thread(target=_spawn_worker, args=(state,), name='live-archive-spawn',
                     daemon=True).start()


def _spawn_worker(state):
    try:
        state['proc'] = subprocess.Popen(
            [str(ARCHIVER), '--settings', str(state['settings']), '--parent-pid', str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        state['note'] = None
    except OSError as error:
        state['note'] = ('边录边传无法启动：%s' % error, '#ff7777')


def tick(app):
    """Never raise and never block: App.tick feeds the 0.6 s control watchdog after this."""
    try:
        _tick(app)
    except Exception as error:                      # noqa: BLE001
        try:
            state = getattr(app, 'live_archive', None)
            state['bar'].configure(text='边录边传状态读取失败：%s' % error, fg='#ffdc8c')
            state['shown'] = None
        except Exception:                           # noqa: BLE001 - never reach App.tick
            print('live archive UI error:', error)


def _tick(app):
    state = getattr(app, 'live_archive', None)
    if not state:
        return
    proc = state['proc']
    if time.monotonic() > state['next_start'] and (proc is None or proc.poll() is not None):
        if proc is not None and proc.returncode == 3:
            # Another archiver owns the lock - usually the previous collector session still
            # draining its backlog. Back off, but keep retrying: when that one finishes, this
            # window must take over, or nothing archives for the rest of the session.
            state['proc'] = None
            state['next_start'] = time.monotonic() + 60
        else:
            _spawn(app)                  # it exits by itself once the collector is gone
    if state['note']:
        text, color = state['note']
        if text != state['shown']:
            state['shown'] = text
            state['bar'].configure(text=text, fg=color)
        return
    try:
        status = json.loads(STATUS.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(status, dict):
        return
    if time.time() - float(status.get('updated') or 0) > 30 and status.get('state') not in ('stopped', 'not_installed'):
        text, color = '边录边传：状态超过 30 秒未更新', '#ffdc8c'
    else:
        name = LABELS.get(status.get('state'), status.get('state', '?'))
        if status.get('state') == 'verifying' and status.get('verifying_id'):
            name += ' #%s' % status['verifying_id']
        parts = ['边录边传 ' + name]
        diagnostics = status.get('diagnostic_ids')
        if diagnostics:
            ids = '、'.join(str(i) for i in diagnostics[:3])
            parts.append('中止录像 #%s%s 已存诊断副本，Cat 原件保留' %
                         (ids, ' 等 %d 条' % len(diagnostics) if len(diagnostics) > 3 else ''))
        current = status.get('current')
        if isinstance(current, dict) and current.get('rel'):
            parts.append('%s %d%% · %.0f MB/s' % (Path(current['rel']).name,
                         100 * current.get('done', 0) // max(current.get('size', 1), 1),
                         current.get('mb_s') or 0))
        backlog = status.get('backlog_episodes')
        if backlog:
            age = time.time() - (status.get('backlog_updated') or status.get('updated', 0))
            parts.append('待传 %d 条 / %s%s' % (backlog, human(status.get('backlog_bytes')),
                                             '（%d 秒前）' % age if age > 10 else ''))
        parts.append('本次已搬 %d 条 %s' % (status.get('moved', 0), human(status.get('bytes'))))
        if status.get('cat_hevc_verified'):
            parts.append('Cat 硬编 H.265 已验 %d 条' % status['cat_hevc_verified'])
        pack = status.get('hevc') or {}
        if pack.get('queued') or pack.get('done'):
            label = 'ARM H.265 CRF 21 · 已压 %d 条' % pack.get('done', 0)
            if pack.get('queued'):
                label += ' · 待压 %d 条' % pack['queued']
            parts.append(label)
        free = status.get('cat_free')
        age = time.time() - (status.get('free_updated') or status.get('updated', 0))
        stale = age > 10 or ('free_updated' not in status and status.get('current'))
        parts.append('LubanCat 剩余 %s%s' % (human(free), '（待刷新）' if stale else ''))
        text = '  |  '.join(parts)
        color = '#ffdc8c' if stale else '#8ad8ff'
        if isinstance(free, (int, float)) and free < 5e9:
            text += '  |  空间不足 5 GB，请留出归档时间'
            color = '#ff7777'
        if status.get('error'):
            color = '#ff7777'
            text += '  |  ' + str(status['error'])
        problem = status.get('worker_error') or status.get('compression_error') or pack.get('error')
        if problem:
            color = '#ff7777'
            text = 'H.265 异常 · 原件保留：' + str(problem)[:80] + '  |  ' + text
        failures = status.get('video_verify_errors')
        if failures:
            color = '#ff7777'
            text = '视频校验失败 #%s，Cat 原件保留  |  ' % '、'.join(list(failures)[:5]) + text
        if status.get('unconfirmed'):
            # The archiver clears an ID only after a fully verified retry and delete ACK.
            text += '  |  ⚠ %d 条删除未确认（%s），ARM 副本已保留：%s' % (
                len(status['unconfirmed']), '、'.join(str(i) for i in status['unconfirmed'][:5]),
                status.get('warning') or '见 log.jsonl')
            color = '#ff7777'
    if text != state['shown']:
        state['shown'] = text
        state['bar'].configure(text=text, fg=color)


def close(app):
    """Leave the archiver running: it drains the backlog after the collector exits."""
    state = getattr(app, 'live_archive', None)
    if state:
        state['proc'] = None
