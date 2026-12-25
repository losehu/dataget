"""Large stop reason with what to check and what to press next."""
import tkinter as tk

from operator_messages import stop_guide

RED, AMBER = '#b3202f', '#7a5410'


class StopBanner:
    def __init__(self, app):
        self.app = app
        self.frame = tk.Frame(app.window, bg=RED)
        self.title = tk.Label(self.frame, fg='white', anchor='w', justify='left', font=('Noto Sans CJK SC', -30, 'bold'))
        self.title.pack(fill='x', padx=16, pady=(8, 2))
        self.lines = []
        for size, colour in ((-20, 'white'), (-20, '#ffe9a8'), (-13, '#f3d3d6')):
            line = tk.Label(self.frame, fg=colour, anchor='w', justify='left', font=('Noto Sans CJK SC', size))
            line.pack(fill='x', padx=16, pady=(0, 3))
            self.lines.append(line)
        self.lines[-1].pack_configure(pady=(0, 8))
        self.frame.bind('<Configure>', self.resize)
        self.shown = None

    def resize(self, event):
        for label in (self.title, *self.lines):
            label.configure(wraplength=max(200, event.width - 40))

    def show(self, error, resting, blocker=None, restored=False):
        """Safe to call every tick; only a change touches the window."""
        if self.shown == (error, resting, blocker, restored):
            return
        self.shown = error, resting, blocker, restored
        guide = stop_guide(error, self.app.cfg, resting, blocker, restored)
        background = AMBER if guide['operator'] or guide['restored'] else RED
        for widget, text in ((self.frame, None), (self.title, guide['title']), (self.lines[0], guide['check']),
                             (self.lines[1], guide['next']), (self.lines[2], guide['detail'])):
            widget.configure(bg=background)
            if text is not None:
                widget.configure(text=text)
        if not self.frame.winfo_manager():
            self.frame.pack(fill='x', padx=14, pady=(2, 4), before=self.app.action_row)

    def hide(self):
        self.shown = None
        self.frame.pack_forget()
