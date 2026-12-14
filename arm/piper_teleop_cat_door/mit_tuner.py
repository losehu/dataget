"""Edit the MIT preset. Display a matching receipt only after the ramp and send."""
import json
import math
import time
import tkinter as tk
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CFG = ROOT / 'mit_assist_filtered.json'   # used by the door app since the vel_ref filter
if not CFG.exists():
    CFG = ROOT / 'mit_assist.json'
ACK = ROOT / 'logs' / 'mit_live_ack.json'

# (key, label, (min, max, step) for J1-J3, (min, max, step) for J4-J6)
FIELDS = [
    ('kp', 'kp 刚度', (1, 30, .5), (2, 80, 1)),
    ('kd', 'kd 阻尼', (0, 3, .05), (0, 3, .05)),
    ('gain_nm_per_deg', '拉回增益 N·m/°', (0, 1, .02), (0, 1, .02)),
    ('max_torque_nm', '拉回上限 N·m', (0, 8, .25), (0, 8, .25)),
]


def six(v):
    return list(v) if isinstance(v, list) else [v] * 6


class Tuner:
    def __init__(self):
        self.cfg = json.loads(CFG.read_text())
        self.original = json.loads(json.dumps(self.cfg))
        self.win = tk.Tk()
        self.win.title('MIT 在线调参 · 开门版')
        self.win.geometry('1060x470')
        font = ('Noto Sans CJK SC', 12)
        tk.Label(self.win, text='仅调整开门 MIT 档。原版位置跟随不使用这些参数。'
                                '滑块自动保存，kp/kd 在跟随中平滑过渡 0.3 秒。',
                 font=font, fg='#444').grid(row=0, column=0, columnspan=6, sticky='w', padx=10, pady=6)
        for c, (key, label, _, _) in enumerate(FIELDS):
            tk.Label(self.win, text=label, font=font + ('bold',)).grid(row=1, column=c + 1, pady=4)
        self.vars = {}
        for j in range(6):
            tk.Label(self.win, text='J%d' % (j + 1), font=font + ('bold',)).grid(row=j + 2, column=0, padx=10)
            for c, (key, label, small, big) in enumerate(FIELDS):
                lo, hi, step = small if j < 3 else big
                var = tk.DoubleVar(value=min(max(float(six(self.cfg[key])[j]), lo), hi))
                tk.Scale(self.win, from_=lo, to=hi, resolution=step, orient='horizontal', length=220,
                         variable=var, font=font, command=lambda *_: self.changed()).grid(row=j + 2, column=c + 1, padx=6)
                self.vars[key, j] = var
        bar = tk.Frame(self.win)
        bar.grid(row=8, column=0, columnspan=6, sticky='w', padx=10, pady=10)
        for text, factor in (('kp、kd 全部 ×0.8', .8), ('kp、kd 全部 ×1.25', 1.25)):
            tk.Button(bar, text=text, font=font, command=lambda f=factor: self.scale(f)).pack(side='left', padx=4)
        tk.Button(bar, text='恢复到打开窗口时', font=font, command=self.restore).pack(side='left', padx=4)
        self.status = tk.StringVar(value='')
        tk.Label(self.win, textvariable=self.status, font=font, fg='#06c', anchor='w', justify='left',
                 wraplength=1020).grid(row=9, column=0, columnspan=6, sticky='w', padx=10)
        self.pending = None
        self.seen = CFG.stat().st_mtime_ns
        self.poll_ack()

    def changed(self):
        if self.pending is not None:
            self.win.after_cancel(self.pending)
        self.pending = self.win.after(150, self.write)

    def write(self):
        self.pending = None
        self.awaiting = None
        try:
            if CFG.stat().st_mtime_ns != self.seen:
                self.reload_if_changed()
                self.status.set('参数文件已变动，已取消本次写入。请核对后再调整。')
                return
            self._write()
        except OSError as error:
            self.status.set('MIT 参数保存失败：' + str(error))

    def _write(self):
        for key, *_ in FIELDS:
            self.cfg[key] = [round(self.vars[key, j].get(), 3) for j in range(6)]
        tmp = CFG.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(self.cfg, ensure_ascii=False, indent=2) + '\n')
        tmp.replace(CFG)
        self.seen = CFG.stat().st_mtime_ns
        self.awaiting = self.seen
        self.written = time.strftime('%H:%M:%S')
        self.status.set('%s 已保存，等待 MIT 跟随回执。kp=%s  kd=%s' % (self.written, self.cfg['kp'], self.cfg['kd']))

    def scale(self, factor):
        for key in ('kp', 'kd'):
            small, big = FIELDS[0 if key == 'kp' else 1][2:]
            for j in range(6):
                lo, hi, step = small if j < 3 else big
                v = round(self.vars[key, j].get() * factor / step) * step
                self.vars[key, j].set(min(max(v, lo), hi))
        self.changed()

    def restore(self):
        for key, *_ in FIELDS:
            for j in range(6):
                self.vars[key, j].set(float(six(self.original[key])[j]))
        self.changed()

    def reload_if_changed(self):
        """Someone else (e.g. a recommended preset) rewrote the file: show those values."""
        try:
            m = CFG.stat().st_mtime_ns
            if m == self.seen or self.pending is not None:
                return
            cfg = json.loads(CFG.read_text())
            values = {key: [float(v) for v in six(cfg[key])] for key, *_ in FIELDS}
            if any(len(v) != 6 or not all(map(math.isfinite, v)) for v in values.values()):
                raise ValueError('每项需要六个有效关节值')
        except (OSError, ValueError, TypeError, KeyError) as error:
            self.status.set('无法读取 MIT 参数文件：' + str(error))
            return
        self.seen, self.cfg = m, cfg
        for key, label, small, big in FIELDS:
            for j in range(6):
                lo, hi, _ = small if j < 3 else big
                self.vars[key, j].set(min(max(values[key][j], lo), hi))
        self.status.set('%s 文件被外部更新，滑块已同步：kp=%s kd=%s' % (time.strftime('%H:%M:%S'), cfg['kp'], cfg['kd']))

    def poll_ack(self):
        self.reload_if_changed()
        text = '当前版本暂无已发送回执'
        try:
            a = json.loads(ACK.read_text())
            if a.get('mtime_ns') == self.seen == CFG.stat().st_mtime_ns:
                text = ('最近一次过渡完成并发送于 %s' % a['time'] if a.get('ok')
                        else '%s 未应用：%s' % (a['time'], a.get('error')))
                if getattr(self, 'awaiting', None) == self.seen:
                    self.status.set(text)
                    self.awaiting = None
        except (OSError, ValueError, KeyError, AttributeError):
            pass
        self.win.title('MIT 在线调参 · 开门版 · ' + text[:60])
        self.win.after(300, self.poll_ack)


if __name__ == '__main__':
    Tuner().win.mainloop()
