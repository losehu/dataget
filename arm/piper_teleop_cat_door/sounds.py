"""Operator cues on the desktop's default speaker, at the system volume. Never delays or stops control.

Everything runs on one daemon thread; a missing player or speaker is only logged.
"""
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time
import wave

import numpy as np

RATE = 44100
FOLDER = Path.home() / '.cache' / 'piper-sounds'
# (Hz, seconds); 0 Hz is a gap. Rhythm differs as well as pitch, so the five
# cues stay distinguishable from across a noisy room.
CUES = {
    'start': ((784, .14), (1175, .14), (1568, .34)),                    # one rising call
    'saved': ((1568, .11), (0, .08), (1568, .11)),                      # two short beeps
    'sway': ((440, .30), (0, .12)) * 3,                                 # three long low hoots
    'battery': ((523, .16), (392, .16), (262, .40), (0, .15)) * 2,       # falling, twice
    'fault': ((1046, .22), (622, .22)) * 4,                             # alternating alarm
}


def render(notes):
    parts = [np.zeros(int(RATE * .06))]   # a suspended sound card swallows the first moments
    for hertz, seconds in notes:
        t = np.arange(int(RATE * seconds)) / RATE
        # Clipped sine: the added harmonics carry much further than a pure tone.
        tone = np.clip(3 * np.sin(2 * np.pi * hertz * t), -1, 1) if hertz else np.zeros(len(t))
        ramp = np.minimum(1, np.minimum(t, t[::-1]) / .004)
        parts.append(tone * ramp)
    return (np.concatenate(parts) * 32767).astype('<i2')


class Sounds:
    def __init__(self, folder=FOLDER):
        self.pending = queue.Queue()
        self.playing = None
        self.lock = threading.Lock()
        self.files = {}
        self.warned = False
        self.alarmed = -float('inf')
        self.player = shutil.which('paplay')
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for name, notes in CUES.items():
                path = folder / (name + '.wav')
                with wave.open(str(path), 'wb') as out:
                    out.setnchannels(1)
                    out.setsampwidth(2)
                    out.setframerate(RATE)
                    out.writeframes(render(notes).tobytes())
                self.files[name] = path
        except OSError as error:
            self.warn(error)
        threading.Thread(target=self.run, name='operator-sounds', daemon=True).start()

    def warn(self, error):
        if not self.warned:
            self.warned = True
            print('提示音不可用：%s' % error, flush=True)

    def play(self, name):
        if name == 'fault':
            now = time.monotonic()
            if now-self.alarmed < 3:   # one stop often reports itself twice
                return
            self.alarmed = now
            # An alarm replaces whatever is queued or playing.
            while True:
                try:
                    self.pending.get_nowait()
                except queue.Empty:
                    break
            with self.lock:
                if self.playing is not None:
                    self.playing.kill()
        self.pending.put(name)

    def run(self):
        while True:
            name = self.pending.get()
            try:
                if self.player is None or name not in self.files:
                    raise OSError('没有找到 paplay 或提示音文件')
                proc = subprocess.Popen((self.player, str(self.files[name])), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                with self.lock:
                    self.playing = proc
                try:
                    _, error = proc.communicate(timeout=6)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    _, error = proc.communicate()
                with self.lock:
                    self.playing = None
                if proc.returncode > 0:
                    raise OSError(error.decode(errors='replace').strip()[:200] or '播放失败')
            except (OSError, subprocess.SubprocessError) as error:
                self.warn(error)
