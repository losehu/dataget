"""Shared desktop settings and single-writer background operations."""
import json
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


PRESETS = {'door': '硬 · 开门 MIT', 'standard': '软 · 原版位置'}


def selected_preset(cfg):
    name = cfg.get('follow_preset', 'door')
    if name not in PRESETS:
        raise ValueError('未知跟随档位，请检查 follow_preset')
    return name


def follow_settings(cfg, root):
    """Same position path as the original app, or the existing door settings."""
    if selected_preset(cfg) == 'standard':
        return None, {'enabled': False, 'telemetry': True}
    path = root / 'mit_assist_filtered.json'
    if not path.exists():
        path = root / 'mit_assist.json'
    settings = json.loads(path.read_text()) if path.exists() else dict(cfg.get('mit_assist') or {})
    if not settings.get('enabled'):
        raise ValueError('开门 MIT 配置未启用，请检查配置或选择原版位置档')
    return path, settings


def write_config(path, cfg):
    """Never truncate a working config if serialization or the write fails."""
    path = Path(path)
    payload = json.dumps(cfg, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '-')
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def describe(exc):
    return str(exc).strip() or type(exc).__name__


class SerialJobs:
    """Workers never call Tk. Poll completion from the Tk thread, including during dialogs."""
    def __init__(self, window):
        self.window = window
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='collector-io')
        self.closed = False

    def submit(self, work, complete):
        def run():
            start = time.monotonic()
            try:
                return work()
            finally:
                elapsed = time.monotonic() - start
                if elapsed >= .2:
                    print('采集后台任务 %s 耗时 %.0f ms' % (work.__name__, elapsed * 1000), flush=True)
        future = self.pool.submit(run)

        def poll():
            if self.closed:
                return
            if not future.done():
                self.window.after(15, poll)
                return
            error = future.exception()
            complete(None if error else future.result(), error)
        self.window.after(15, poll)
        return future

    def close(self):
        self.closed = True
        self.pool.shutdown(wait=True)


class StatusCache:
    """Single background reader. Never run open/stat/JSON parsing on Tk."""
    def __init__(self, path, prepare=None):
        self.path, self.prepare = Path(path), prepare
        self.value = {}
        self.closed = threading.Event()
        self.worker = threading.Thread(target=self.run, name='collector-status', daemon=True)
        self.worker.start()

    def run(self):
        while not self.closed.is_set():
            try:
                if self.prepare:
                    self.prepare()
                data = json.loads(self.path.read_text())
                self.value = data if isinstance(data, dict) else {}
            except (ValueError, OSError):
                self.value = {}
            self.closed.wait(.1)

    def close(self):
        self.closed.set()
