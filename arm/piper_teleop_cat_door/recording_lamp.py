"""Large, steady readout for the unused cell below the first of three cameras."""
import time
import tkinter as tk
from tkinter import font as tkfont


RED = '#ff656d'
ORANGE = '#ffa545'
BLUE = '#58afff'
GREEN = '#42e493'
FAMILY = 'Noto Sans CJK SC'

# Each headline and its light always share one colour.
STATES = {
    '未跟随': (RED, '仅预览，未录制'),
    '已停止跟随': (RED, '处理办法见下方提示条'),
    '录制失败': (RED, '请查看下方提示'),
    '回位中': (ORANGE, '等待跟随就绪'),
    '准备录制': (ORANGE, '等待录制开始'),
    '保存中': (ORANGE, '正在保存本条数据'),
    '下一条已排队': (ORANGE, '尚未录制  ·  Backspace 取消'),
    '正在作废': (ORANGE, '本条不保留'),
    '等待审查': (ORANGE, '请核对质量报告'),
    '跟随中': (BLUE, '按 Enter 开始录制'),
    '录制中': (GREEN, ''),
}


def font_ratio(widget):
    """Real pixels per requested font pixel.

    Tk turns a pixel size into points with its own screen density, and Xft turns them back
    with Xft.dpi. A desktop scaled to 200 percent therefore draws the text twice as large.
    One CJK character is as wide as the font is high, so measuring it gives the factor.
    """
    try:
        ratio = tkfont.Font(root=widget, family=FAMILY, size=-100).measure('国') / 100
    except tk.TclError:
        return 1.
    return ratio if .5 <= ratio <= 4 else 1.


def episode_phase(ep):
    if ep.error:
        return '录制失败'
    if ep.discard_requested:
        return '正在作废'
    if ep.stop.is_set() or ep.done.is_set():
        return '保存中'
    # The remote worker can clear preparing just before publishing its frame count.
    if getattr(ep, 'preparing', False) or ep.frames < 1:
        return '准备录制'
    return '录制中'


def lamp_state(app):
    """Read only in-memory collector state. Archive activity has its own status bar."""
    ctrl = app.control
    if ctrl is None or app.diagnostic_seconds:
        return '未跟随'
    if ctrl.error or ctrl.stop.is_set() or not ctrl.thread.is_alive():
        return '已停止跟随'
    if not ctrl.ready:
        return '回位中'
    ep = app.episode
    if ep is not None and ep is not app.last_ep and ep is not app.pending_error:
        phase = episode_phase(ep)
        if phase == '录制中' and (ep.controller is not ctrl or ctrl.episode is not ep):
            return '录制失败'
    else:
        phase = app.record_phase
    if phase == '保存中' and app.start_after_save:
        return '下一条已排队'
    return phase or '跟随中'


class RecordingLamp(tk.Canvas):
    def __init__(self, parent):
        super().__init__(parent, bg='#101827', width=1, height=1, highlightthickness=0,
                         borderwidth=0, takefocus=False)
        self.light = self.create_image(0, 0)
        self.icon_key = None
        self.title = self.create_text(0, 0, anchor='w')
        self.detail = self.create_text(0, 0, anchor='w', fill='#d5e2f1')
        self.metrics = self.create_text(0, 0, anchor='w', fill='#b6c9df')
        self.angle = self.create_text(0, 0, anchor='w')
        self.swing = [self.create_text(0, 0, anchor='w', fill='#d5e2f1') for _ in range(3)]
        self.last_swing = None
        self.ratio = font_ratio(self)
        self.phase = None
        self.last_metrics = None
        self.bind('<Configure>', self._layout)

    def _font(self, pixels, weight):
        return FAMILY, -max(1, round(pixels / self.ratio)), weight

    def _paint_light(self, diameter, colour):
        # Antialias the perimeter only when the colour or size changes.
        if self.icon_key == (diameter, colour):
            return
        from PIL import Image, ImageDraw, ImageTk
        size = diameter * 3
        image = Image.new('RGB', (size, size), '#101827')
        draw = ImageDraw.Draw(image)
        draw.ellipse((1, 1, size-2, size-2), outline=colour, width=max(3, size//60))
        inset = size // 12
        draw.ellipse((inset, inset, size-inset-1, size-inset-1), fill=colour)
        self.icon = ImageTk.PhotoImage(image.resize((diameter, diameter), Image.Resampling.LANCZOS),
                                       master=self)
        self.itemconfigure(self.light, image=self.icon)
        self.icon_key = diameter, colour

    def _layout(self, event=None):
        width, height = self.winfo_width(), self.winfo_height()
        if width < 2 or height < 2 or self.phase is None:
            return
        if self.last_swing is not None:
            return self._layout_swing(width, height)
        # Sizes are real pixels, so the longest label also fits at high DPI.
        scale = min(width / 480, height / 170, 1.25 * max(1, self.ratio))
        y = height // 2
        self.coords(self.light, round(76 * scale), y)
        self._paint_light(max(12, round(120 * scale)), STATES[self.phase][0])
        text_x = round(166 * scale)
        top = y - round((38 if self.phase == '录制中' else 18) * scale)
        for item, offset, size, weight in ((self.title, 0, 43, 'bold'),
                                           (self.detail, 49, 19, 'normal'),
                                           (self.metrics, 81, 19, 'normal')):
            self.coords(item, text_x, top + round(offset * scale))
            self.itemconfigure(item, font=self._font(size * scale, weight))

    def _layout_swing(self, width, height):
        """State on top, the last recording's swing angle in large type below it."""
        scale = min(width / 480, height / 176, 1.4 * max(1, self.ratio))
        top = (height - 176*scale) / 2

        def place(item, x, y, size, weight='normal'):
            self.coords(item, round(x*scale), round(top + y*scale))
            self.itemconfigure(item, font=self._font(size*scale, weight))
        self.coords(self.light, round(42*scale), round(top + 39*scale))
        self._paint_light(max(12, round(66*scale)), STATES[self.phase][0])
        place(self.title, 88, 25, 36, 'bold')
        place(self.detail, 88, 61, 18)
        place(self.metrics, 232, 61, 18)
        place(self.angle, 10, 130, 72, 'bold')
        for index, item in enumerate(self.swing):
            place(item, 228, 102 + 28*index, 18)

    def _refresh_swing(self, app):
        readout = getattr(app, 'sway_readout', None)
        # Without the detector there is nothing to show, and the lamp stays as large as before.
        shown = readout is not None and (getattr(app, 'sway', None) is not None or readout.last)
        lines = readout.lines() if shown else None
        if lines == self.last_swing:
            return
        layout = (lines is None) != (self.last_swing is None)
        self.last_swing = lines
        angle, over, small = lines or ('', False, ())
        self.itemconfigure(self.angle, text=angle, fill=RED if over else GREEN if angle != '—' else '#7d8fa6')
        for item, text in zip(self.swing, (*small, '', '', '')):
            self.itemconfigure(item, text=text)
        self.itemconfigure(self.swing[0], fill=RED if over else '#d5e2f1')
        if layout:
            self._layout()

    def refresh(self, app):
        self._refresh_swing(app)
        phase = lamp_state(app)
        if phase != self.phase:
            self.phase = phase
            colour, detail = STATES[phase]
            self.itemconfigure(self.title, fill=colour, text=phase)
            self.itemconfigure(self.detail, text=detail)
            self.itemconfigure(self.metrics, text='')
            self.last_metrics = None
            self._layout()
        if phase == '录制中':
            ep = app.episode
            elapsed = max(0, time.monotonic() - ep.started)
            metrics = (ep.episode_id, round(elapsed, 1), ep.frames)
            if metrics != self.last_metrics:
                self.itemconfigure(self.detail, text='第 %06d 条' % metrics[0])
                self.itemconfigure(self.metrics, text='%.1f 秒   ·   %d 帧' % metrics[1:])
                self.last_metrics = metrics
