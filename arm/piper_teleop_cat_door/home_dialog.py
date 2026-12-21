"""Operator confirmation of a planned follower homing trajectory (Tk, no CAN access)."""
import tkinter as tk

FONT = ('Noto Sans CJK SC', 12)


class HomePlanDialog:
    def __init__(self, app, control, request):
        self.app, self.control, self.request = app, control, request
        prims = request['prims']
        W, H = prims['size']
        sm = request['summary']
        self.top = tk.Toplevel(app.window)
        early = request.get('leader_first')
        self.top.title('主臂已启动 · 确认从臂回零轨迹' if early else '确认从臂回零轨迹')
        self.top.configure(bg='white')
        start = ' '.join('J%d %+.0f°' % (j + 1, v) for j, v in enumerate(request['start'] * 57.29578))
        text = ('从臂当前：%s\n方案：%s · 约 %.1f 秒 · 关节最高 %s°/s · 主臂 MOVE J %s%%\n'
                '离地最低点：起点 %.0f mm → 全程最低 %.0f mm（不会比起点更低）· 规划 %.1f 秒'
                % (start, sm['method'], sm['duration_s'], request['speed'], request['leader_speed_pct'],
                   sm['start_ground_clearance_mm'], sm['min_ground_clearance_mm'], sm['planning_s']))
        finish_limit = request.get('finish_movej_limit_deg')
        if finish_limit is not None:
            text += '\n从臂走完预览轨迹后，各关节距待机位不超过 %.2f° 且反馈连续时，切换 MOVE J 5%% 完成回位。' % finish_limit
        tk.Label(self.top, text=text, font=FONT, bg='white', justify='left', anchor='w').pack(fill='x', padx=10, pady=(8, 2))
        tk.Label(self.top, text='橙色＝当前位置　绿色＝回零位置　紫色＝动画　蓝线＝夹爪末端路径　灰色＝车体　棕色＝地面',
                 font=FONT, bg='white', fg='#555').pack(fill='x', padx=10)
        self.canvas = tk.Canvas(self.top, width=W, height=H, bg='white', highlightthickness=0)
        self.canvas.pack(padx=6, pady=4)
        for kind, pts, color, width in prims['static']:
            self._draw(kind, pts, color, width, ())
        for x, y, label in prims['labels']:
            self.canvas.create_text(x, y, text=label, anchor='w', font=FONT)
        bar = tk.Frame(self.top, bg='white')
        bar.pack(fill='x', padx=10, pady=8)
        tk.Button(bar, text='确认从臂回零', font=FONT + ('bold',), bg='#2b8a3e', fg='white',
                  activebackground='#237032', width=18, command=self.approve).pack(side='left', padx=4)
        tk.Button(bar, text='取消并停止双臂' if early else '取消（机械臂不动）', font=FONT, width=18, command=self.decline).pack(side='left', padx=4)
        tk.Label(bar, text='确认后：从臂使能并按此轨迹运动，Esc 随时阻尼急停。请托好从臂、清空路径。',
                 font=FONT, bg='white', fg='#c92a2a').pack(side='left', padx=12)
        self.top.bind('<Escape>', lambda e: self.app.stop_motion())
        self.top.protocol('WM_DELETE_WINDOW', self.decline)
        self.top.transient(app.window)
        self.top.lift()
        self.top.focus_force()
        self.closed = False
        self.frame = 0
        self.animate()

    def _draw(self, kind, pts, color, width, tags):
        if len(pts) < 4:
            return
        if kind == 'fill' and len(pts) >= 6:
            self.canvas.create_polygon(pts, fill=color, outline='', tags=tags)
        elif kind == 'poly' and len(pts) >= 6:
            self.canvas.create_polygon(pts, fill='', outline=color, width=width, tags=tags)
        else:
            self.canvas.create_line(pts, fill=color, width=width, tags=tags)

    def animate(self):
        if self.closed:
            return
        frames = self.request['prims']['frames']
        self.canvas.delete('anim')
        for kind, pts, color, width in frames[self.frame]:
            self._draw(kind, pts, color, width, ('anim',))
        last = self.frame == len(frames) - 1
        self.frame = 0 if last else self.frame + 1
        delay = 900 if last else max(40, int(1000 * self.request['prims']['frame_dt'] / 2))  # 2x speed preview
        self.top.after(delay, self.animate)

    def approve(self):
        self.control.approve_home(self.request, True)
        self.close()

    def decline(self):
        self.control.approve_home(self.request, False)
        self.close()

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                self.top.destroy()
            except tk.TclError:
                pass
