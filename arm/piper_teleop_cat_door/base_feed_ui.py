"""底盘手柄指令的状态条 + 后台 base_feed.py 的看护。

teleop.py 只调三个函数（和 live_archive_ui 同样的三个位置）：
  start(app)   布局建好之后 —— 按需拉起 base_feed.py
  tick(app)    App.tick 里 —— 刷新底部状态条
  close(app)   App.close 里 —— 结束 feed 进程
外加一个 record_block_reason(app)：回车开始录制时的唯一门槛。

这里的所有函数都不许抛异常、不许阻塞：它们后面就是 0.6 秒的控制看门狗。
feed 只读工控机上的手柄话题，不发任何运动指令。
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import tkinter as tk

import base_feed

FEED = Path(__file__).resolve().parent / 'base_feed.py'
BG = '#101827'


def settings(app):
    """采集程序目录下的 base_velocity.json；不能放 config.json（teleop.py 会重写它）。"""
    path = Path(app.config_path).resolve().parent / 'base_velocity.json'
    return path, base_feed.load_settings(path)


def start(app):
    """永不抛错：它跑在 App.__init__ 里，采集还没可用。"""
    app.base_feed = None
    try:
        path, cfg = settings(app)
        if not cfg.get('enabled'):
            return
        bar = tk.Label(app.window, bg=BG, fg='#8ad8ff', font=('Sans', 10), anchor='w')
        bar.pack(side='bottom', fill='x', padx=14, pady=(0, 4))
        app.base_feed = dict(bar=bar, proc=None, next_start=0, shown=None, settings=path,
                             cfg=cfg, note=None, reader=base_feed.Reader(cfg),
                             status=base_feed.expand(cfg.get('status_path') or base_feed.STATUS))
        _spawn(app)
    except Exception as error:                      # noqa: BLE001 - 采集必须照常启动
        print('base feed UI disabled:', error)
        app.base_feed = None


def _spawn(app):
    """放到别的线程里起：App.tick 要快，它后面是控制看门狗。"""
    state = app.base_feed
    state['next_start'] = time.monotonic() + 20
    state['proc'] = None
    if not FEED.exists():
        state['note'] = ('底盘手柄：未安装 ' + str(FEED), '#ffdc8c')
        state['next_start'] = time.monotonic() + 3600
        return
    threading.Thread(target=_spawn_worker, args=(state,), name='base-feed-spawn',
                     daemon=True).start()


def _spawn_worker(state):
    try:
        state['proc'] = subprocess.Popen(
            [sys.executable, str(FEED), '--settings', str(state['settings']),
             '--parent-pid', str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        state['note'] = None
    except OSError as error:
        state['note'] = ('底盘手柄数据无法启动：%s' % error, '#ff7777')


def status(app):
    """读 feed 写的状态文件；读不到返回 {}。"""
    state = getattr(app, 'base_feed', None)
    if not state:
        return {}
    try:
        data = json.loads(Path(state['status']).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def quality_settings(app):
    """录制时随 cfg 一起带给 recorder 的阈值（只进 cfg 的副本，不写 config.json）。

    control_stream 也从这里带过去：它同时决定 ARM 和 LubanCat 两侧要不要写
    control/base_cmd 这条 120 Hz 流（LubanCat 的 recorder 用的是录制请求里的 cfg）。
    """
    try:
        state = getattr(app, 'base_feed', None)
        if not state:
            return {}
        return {'base_command_max_age_s': float(state['cfg'].get('max_age_s') or .3),
                'base_command_control_stream': bool(state['cfg'].get('control_stream'))}
    except Exception:                               # noqa: BLE001
        return {}


def record_block_reason(app):
    """返回拒绝开始录制的原因；没有理由拒绝时返回 None。永不抛错。

    文案里必须带 collector_layout.py 认的关键词（超时 / 异常），状态行才会变红。
    """
    try:
        state = getattr(app, 'base_feed', None)
        if not state or not state['cfg'].get('require_for_record'):
            return None
        max_age = float(state['cfg'].get('max_age_s') or .3)
        fresh, age = state['reader'].fresh(max_age=max_age)
        if fresh:
            return None
        if age is None:
            return ('未开始录制：底盘手柄数据还没有就绪（链路异常：%s），开门任务要录底盘指令。'
                    '确认链路后再回车，或把 base_velocity.json 的 require_for_record 改成 false。'
                    % (status(app).get('error') or '没有收到任何数据'))
        if age < 0:
            return ('未开始录制：底盘手柄数据时间戳异常（比当前时间晚 %.1f 秒），'
                    '多半是 feed 刚重启或共享内存里是上一轮的记录；等几秒再回车。' % -age)
        return ('未开始录制：底盘手柄数据已超时 %.1f 秒（上限 %.2f 秒）。'
                '确认工控机链路后再回车。' % (age, max_age))
    except Exception as error:                      # noqa: BLE001
        print('base feed gate error:', error)
        return None


def tick(app):
    """永不抛错、永不阻塞：App.tick 之后就是 0.6 秒控制看门狗。"""
    try:
        _tick(app)
    except Exception as error:                      # noqa: BLE001
        try:
            state = getattr(app, 'base_feed', None)
            state['bar'].configure(text='底盘手柄状态读取失败：%s' % error, fg='#ffdc8c')
            state['shown'] = None
        except Exception:                           # noqa: BLE001 - 绝不传回 App.tick
            print('base feed UI error:', error)


def _tick(app):
    state = getattr(app, 'base_feed', None)
    if not state:
        return
    proc = state['proc']
    if time.monotonic() > state['next_start'] and (proc is None or proc.poll() is not None):
        if proc is not None and proc.returncode == 3:
            state['proc'] = None                    # 另一个窗口的 feed 占着锁
            state['next_start'] = time.monotonic() + 60
        else:
            _spawn(app)
    if state['note']:
        text, color = state['note']
        if text != state['shown']:
            state['shown'] = text
            state['bar'].configure(text=text, fg=color)
        return
    report = status(app)
    max_age = float(state['cfg'].get('max_age_s') or .3)
    fresh, age = state['reader'].fresh(max_age=max_age)
    if not report:
        text, color = '底盘手柄：等待数据源…', '#ffdc8c'
    elif not fresh:
        text = '底盘手柄链路中断：%s' % (report.get('error') or '无数据')
        if age is not None:
            text += ('（最后一条 %.1f 秒前）' % age if age >= 0
                     else '（时间戳异常：比当前时间晚 %.1f 秒）' % -age)
        color = '#ff7777'
    else:
        text = '底盘手柄指令 %.1f Hz · 延迟 %s ms · 年龄 %.0f ms · u=(%s)' % (
            report.get('hz') or 0,
            '%.0f' % report['latency_ms'] if report.get('latency_ms') is not None else '—',
            age * 1000, _values(state))
        color = '#8ad8ff' if (report.get('hz') or 0) >= .8 * float(report.get('expected_hz') or 50) \
            else '#ffdc8c'
    if text != state['shown']:
        state['shown'] = text
        state['bar'].configure(text=text, fg=color)


def _values(state):
    u, _ = state['reader'].sample()
    return ', '.join('%+.2f' % v for v in u)


def close(app):
    state = getattr(app, 'base_feed', None)
    if not state:
        return
    proc = state['proc']
    state['proc'] = None
    try:
        state['reader'].close()
    except Exception:                               # noqa: BLE001
        pass
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()                        # feed 没有待办工作，跟着采集程序一起退出
        except OSError:
            pass
