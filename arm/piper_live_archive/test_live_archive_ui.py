#!/usr/bin/python3
"""Offline checks for live_archive_ui: no Tk, no LubanCat, no archiver process.

Run from the app directory it was installed into, or from this one:
    python3 test_live_archive_ui.py
"""
import fcntl
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
from unittest.mock import patch

sys.modules.setdefault('tkinter', types.SimpleNamespace())
import live_archive_ui as ui                      # noqa: E402


class Done:
    """A finished Popen stand-in."""

    def __init__(self, code):
        self.returncode = code

    def poll(self):
        return self.returncode


class Bar:
    def __init__(self, window):
        self.text = self.fg = None

    def show(self, fields, colour):
        self.fields = fields
        self.text, self.fg = ' '.join(fields), colour


class App:
    def __init__(self, folder, enabled=True, **extra):
        self.config_path = Path(folder) / 'config.json'
        self.config_path.write_text('{}')
        if enabled is not None:
            (Path(folder) / 'live_archive.json').write_text(json.dumps(dict(enabled=enabled, **extra)))
        self.window = object()
        self.library = object()
        self.cfg = {}


def status(**fields):
    ui.STATUS.parent.mkdir(parents=True, exist_ok=True)
    ui.STATUS.write_text(json.dumps(dict(updated=time.time(), **fields)))


def check(name, condition, detail=''):
    print(('PASS ' if condition else 'FAIL ') + name + (' — ' + str(detail) if detail and not condition else ''))
    return bool(condition)


def eventually(test, timeout=2.5):
    deadline = time.monotonic() + timeout
    while not test():
        if time.monotonic() >= deadline:
            return False
        time.sleep(.01)
    return True


def handoff(tmp):
    ok = True
    app = App(tmp)
    probes = []
    busy = ui._archive_busy

    def probe():
        held = busy()
        probes.append((threading.current_thread(), held))
        return held

    with patch.object(ui, 'ARCHIVER', Path(sys.executable)), \
            patch.object(ui, '_archive_busy', side_effect=probe), \
            patch.object(ui.subprocess, 'Popen', return_value=Done(None)) as launch:
        status(state='transferring', moved=1)
        with ui.STATUS.with_name('lock').open('a') as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ui.start(app)
            ok &= check('worker sees prior session', eventually(lambda: len(probes) >= 2))
            ui.tick(app)
            ok &= check('held lock shows previous progress without spawning',
                        '传输中' in app.live_archive['bar'].text and not launch.called)
            ok &= check('lock checks stay off Tk thread',
                        all(t is app.live_archive['worker'] and held for t, held in probes))
        ok &= check('automatic takeover within 2.5 s of unlock',
                    eventually(lambda: app.live_archive['proc'] is launch.return_value))
        ui.close(app)
        app.live_archive['worker'].join(1)
        ok &= check('close leaves the running archiver alone', not app.live_archive['worker'].is_alive()
                    and launch.call_count == 1 and launch.return_value.poll() is None)

    # Simulate a second process acquiring the lock after the initial probe.
    app = App(tmp)
    with patch.object(ui, 'ARCHIVER', Path(sys.executable)), \
            patch.object(ui.subprocess, 'Popen', side_effect=[Done(3), Done(None)]) as launch:
        ui.start(app)
        ok &= check('exit code 3 retries promptly', eventually(lambda: launch.call_count == 2))
        ui.close(app)
        app.live_archive['worker'].join(1)

    app = App(tmp)
    with patch.object(ui, 'ARCHIVER', Path(sys.executable)), \
            patch.object(ui, 'RESTART_INTERVAL', .25), \
            patch.object(ui.subprocess, 'Popen', side_effect=[Done(1), Done(None)]) as launch:
        start = time.monotonic()
        ui.start(app)
        ok &= check('other failures keep restart backoff',
                    eventually(lambda: launch.call_count == 2) and time.monotonic() - start >= .25)
        ui.close(app)
        app.live_archive['worker'].join(1)

    app = App(tmp)
    with patch.object(ui, 'ARCHIVER', Path(sys.executable)), \
            patch.object(ui.subprocess, 'Popen') as launch, \
            patch.object(ui, '_archive_busy', wraps=busy) as probe_lock:
        with ui.STATUS.with_name('lock').open('a') as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            ui.start(app)
            ok &= check('new window begins waiting', eventually(lambda: probe_lock.called))
            ui.close(app)
            app.live_archive['worker'].join(1)
        ok &= check('closed waiting window never starts a replacement',
                    not app.live_archive['worker'].is_alive() and not launch.called)
    return ok


def main():
    ok = True
    ui.ArchiveBar = Bar
    with tempfile.TemporaryDirectory() as tmp:
        ui.STATUS = Path(tmp) / 'status.json'
        ui.ARCHIVER = Path(tmp) / 'missing_archiver.py'

        off = App(Path(tmp), enabled=False)
        ui.start(off)
        ok &= check('disabled in live_archive.json -> no bar', off.live_archive is None)

        (Path(tmp) / 'live_archive.json').unlink()
        nofile = App(tmp, enabled=None)
        ui.start(nofile)
        ok &= check('no live_archive.json -> no bar', nofile.live_archive is None)

        app = App(tmp, enabled=True)
        ui.start(app)
        ok &= check('enabled -> bar created', app.live_archive is not None)
        ok &= check('worker finds missing archiver', eventually(lambda: app.live_archive['note']))
        ui.tick(app)
        ok &= check('missing archiver reported', '未安装' in (app.live_archive['bar'].text or ''),
                    app.live_archive['bar'].text)
        app.live_archive['note'] = None          # the rest of the checks exercise status.json

        status(state='transferring', moved=2, bytes=3.2e9, cat_free=12e9, backlog_episodes=4,
               backlog_bytes=8e9, current=dict(rel='raw/episode_000931.hdf5', done=50, size=100, mb_s=19.4))
        ui.tick(app)
        text = app.live_archive['bar'].text
        ok &= check('transferring line', all(s in text for s in ('传输中', 'episode_000931.hdf5 50%', '19 MB/s',
                                                                 '待传 4 条', '本次已搬 2 条', 'LubanCat 剩余 12.0 GB')), text)

        status(state='paused_recording', recording=True, moved=2, bytes=3.2e9, cat_free=12e9)
        ui.tick(app)
        ok &= check('paused line', '录制中已暂停' in app.live_archive['bar'].text, app.live_archive['bar'].text)
        fields = app.live_archive['bar'].fields
        ok &= check('idle fields keep their columns', len(fields) == 9 and fields[1] == '待传 —'
                    and fields[2].startswith('本次已搬 2 条') and fields[4] == 'LubanCat 剩余 12.0 GB'
                    and fields[5:8] == ('当前文件 —', '—', '—'))

        status(state='waiting', hevc=dict(done=8, queued=2, error=None))
        ui.tick(app)
        text = app.live_archive['bar'].text
        ok &= check('H.265 status', all(x in text for x in ('H.265 CRF 21', '已压 8 条', '待压 2 条')), text)
        status(state='verifying', verifying_id=13, cat_hevc_verified=2, hevc=dict(done=0, queued=0))
        ui.tick(app)
        text = app.live_archive['bar'].text
        ok &= check('Cat HEVC check excludes idle ARM compressor', '校验视频 #13' in text
                    and 'Cat 硬编 H.265 已验 2 条' in text and 'CRF' not in text, text)
        status(state='waiting', video_verify_errors={'13': 'MP4 SHA-256 mismatch'})
        ui.tick(app)
        text = app.live_archive['bar'].text
        ok &= check('verification failure visible after moving on', app.live_archive['bar'].fg == '#ff7777'
                    and 'Cat 原件保留' in text and '#13' in text, text)
        status(state='waiting', diagnostic_ids=[1768], moved=0, cat_free=12e9)
        ui.tick(app)
        text = app.live_archive['bar'].text
        ok &= check('confirmed abort isolated from errors and moved count',
                    all(x in text for x in ('#1768', '诊断副本', 'Cat 原件保留', '本次已搬 0 条'))
                    and '校验失败' not in text and app.live_archive['bar'].fg != '#ff7777', text)
        status(state='waiting', hevc=dict(done=8, queued=0, error='episode_000012 SHA-256'))
        ui.tick(app)
        text = app.live_archive['bar'].text
        ok &= check('H.265 error shown', app.live_archive['bar'].fg == '#ff7777'
                    and '原件保留' in text and 'episode_000012' in text, text)

        status(state='waiting', moved=1, unconfirmed=[931, 932],
               warning='第 931 条已存到 ARM，但 LubanCat 删除结果未知')
        ui.tick(app)
        text = app.live_archive['bar'].text
        ok &= check('unconfirmed deletes warned in red',
                    '2 条删除未确认' in text and '931' in text and app.live_archive['bar'].fg == '#ff7777', text)

        status(state='error', error='LubanCat 归档连接断开', moved=0)
        ui.tick(app)
        ok &= check('error shown in red', app.live_archive['bar'].fg == '#ff7777'
                    and '连接断开' in app.live_archive['bar'].text, app.live_archive['bar'].text)

        ui.STATUS.write_text(json.dumps(dict(updated=time.time() - 120, state='transferring')))
        ui.tick(app)
        ok &= check('stale status flagged', '30 秒未更新' in app.live_archive['bar'].text,
                    app.live_archive['bar'].text)

        ui.STATUS.write_text('not json')
        before = app.live_archive['bar'].text
        ui.tick(app)
        ok &= check('unreadable status keeps last text', app.live_archive['bar'].text == before)

        # a status file that is valid JSON but not an object must not wedge the bar
        ui.STATUS.write_text('[1, 2]')
        ui.tick(app)
        ok &= check('non-object status ignored', app.live_archive['bar'].text == before)
        ui.close(app)
        ok &= handoff(tmp)

        broken = App(tmp, enabled=True)
        ui.start(broken)
        broken.live_archive['bar'] = None            # force an AttributeError inside _tick
        broken.live_archive['note'] = None
        status(state='transferring')
        try:
            ui.tick(broken)
            raised = False
        except Exception:
            raised = True
        ok &= check('tick never raises into App.tick', not raised)
        ui.close(broken)
    print('ALL PASS' if ok else 'FAILURES')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
