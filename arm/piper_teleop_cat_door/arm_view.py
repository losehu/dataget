"""Live skeleton from the official PiPER SDK FK, no control or simulation engine."""
import math
import tkinter as tk
from tkinter import font as tkfont

import numpy as np
from piper_sdk.kinematics.piper_fk import C_PiperForwardKinematics


class ArmView(tk.Canvas):
    def __init__(self, parent, offset=1):
        super().__init__(parent, width=360, height=270, bg='#0c1422', highlightthickness=0)
        self.fk = C_PiperForwardKinematics(dh_is_offset=offset)
        self.yaw, self.pitch = -.65, .35
        self.last_mouse = None
        # Row height follows the desktop's font scaling.
        self.row = max(18, tkfont.Font(root=self, font=('Monospace', 9)).metrics('linespace'))
        self.vectors = {}
        self.bind('<ButtonPress-1>', self.down)
        self.bind('<B1-Motion>', self.drag)
        self.bind('<Configure>', lambda event: self.draw(self.vectors))

    def down(self, event):
        self.last_mouse = (event.x, event.y)

    def drag(self, event):
        if self.last_mouse:
            self.yaw += (event.x - self.last_mouse[0]) * .01
            self.pitch = np.clip(self.pitch + (event.y - self.last_mouse[1]) * .01, -.9, .9)
            self.last_mouse = (event.x, event.y)
            self.draw(self.vectors)

    def project(self, p):
        x, y, z = p
        a = math.cos(self.yaw) * x - math.sin(self.yaw) * y
        b = math.sin(self.yaw) * x + math.cos(self.yaw) * y
        width, height = max(1, self.winfo_width()), max(1, self.winfo_height())
        scale = min(width/360, height/270)
        return (width/2 + a*.36*scale,
                height*.83 - (z*math.cos(self.pitch)+b*math.sin(self.pitch))*.36*scale)

    def draw(self, vectors):
        self.vectors = vectors
        scale = max(.5, min(max(1,self.winfo_width())/360, max(1,self.winfo_height())/270))
        self.delete('all')
        for v in range(-600, 601, 200):
            self.create_line(*self.project((v, -600, 0)), *self.project((v, 600, 0)), fill='#233149')
            self.create_line(*self.project((-600, v, 0)), *self.project((600, v, 0)), fill='#233149')
        for point, color, text in [((250, 0, 0), '#ff6666', 'X'), ((0, 250, 0), '#68dd9c', 'Y'), ((0, 0, 250), '#609eff', 'Z')]:
            end = self.project(point)
            self.create_line(*self.project((0, 0, 0)), *end, fill=color, arrow='last')
            self.create_text(end[0]+8, end[1], text=text, fill=color)
        for n, (key, label, color) in enumerate((('can0', '主臂', '#ffb24a'), ('can1', '从臂', '#5dd9ff'))):
            if key not in vectors:
                self.create_text(8, 3+n*self.row, text=label + ' 无新数据', fill=color, anchor='nw')
                continue
            poses = np.array(self.fk.CalFK(vectors[key][:6].tolist()))
            points = np.vstack([np.zeros(3), poses[:, :3]])
            for a, b in zip(points, points[1:]):
                self.create_line(*self.project(a), *self.project(b), fill=color, width=(4 if n else 7)*scale)
            for i, p in enumerate(points[1:]):
                x, y = self.project(p)
                radius=4*scale
                self.create_oval(x-radius,y-radius,x+radius,y+radius,outline=color,fill='#102039',width=2*scale)
            self.create_text(8, 3+n*self.row, text='%s  XYZ: %6.1f %6.1f %6.1f mm' % (label, *poses[-1, :3]),
                             fill=color, anchor='nw', font=('Monospace', 9))
        self.create_text(max(1,self.winfo_width())/2,max(1,self.winfo_height())-3, anchor='s',
                         text='同基座坐标叠加 · 鼠标拖动旋转视角',fill='#9cacbf',font=('Sans',9))
