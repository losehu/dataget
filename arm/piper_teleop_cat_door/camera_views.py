"""Edit DCXIN views locally. The Cat applies each mapping to one video session."""
import time
import tkinter as tk
from tkinter import ttk
from PIL import ImageTk

from camera_preview import fitted_size, hold_preview, preview_image
from collector_support import describe, write_config


LABELS = {'cam0': '腕部', 'cam1': '左上', 'cam2': '右上'}


def make_views(rows):
    views = {}
    for name, port, rotation in rows:
        if name in views:
            raise ValueError('每个视角只能选择一次，请调整重复的视角。')
        views[name] = dict(usb_path=port, preview_rotation_cw=rotation)
    return views


def connect_checked(factory, cfg, timeout=12):
    stream = factory(cfg)
    try:
        deadline = time.monotonic() + timeout
        previous = {}
        while True:
            try:
                frames = stream.latest()
                if set(frames) != {c['name'] for c in cfg['cameras']}:
                    raise ValueError('相机数量或视角不匹配')
                for camera in cfg['cameras']:
                    frame = frames[camera['name']]
                    if (frame.get('usb_path') != camera['usb_path']
                            or frame.get('capture_pixel_format') != 'MJPG'):
                        raise ValueError('相机端口或 MJPEG 格式不匹配')
                numbers = {n: f['number'] for n, f in frames.items()}
                if previous and all(numbers[n] > previous[n] for n in numbers):
                    stream.require_capture_ready()
                    return stream
                if not previous:
                    previous = numbers
            except RuntimeError:
                if stream.errors or time.monotonic() >= deadline:
                    raise
            if time.monotonic() >= deadline:
                raise RuntimeError('等待各路相机连续出帧超时')
            time.sleep(.04)
    except Exception:
        stream.close()
        raise


def switch_views(old_stream, factory, old_cfg, new_cfg, path):
    """Persist only after the new Cat session has delivered all roles."""
    old_stream.close()
    candidate = None
    try:
        candidate = connect_checked(factory, new_cfg)
        write_config(path, new_cfg)
        return candidate, new_cfg, ''
    except Exception as exc:
        if candidate is not None:
            candidate.close()
        try:
            restored = connect_checked(factory, old_cfg)
        except Exception as recovery:
            raise RuntimeError('视角未保存，恢复预览失败。%s / %s' %
                               (describe(exc), describe(recovery))) from recovery
        return restored, old_cfg, '视角未保存，已恢复原设置。' + describe(exc)


class ViewDialog:
    def __init__(self, app, factory):
        self.app, self.factory = app, factory
        self.rows = []
        self.timer = None
        win = self.win = tk.Toplevel(app.window, bg='#101827')
        win.title('相机视角')
        win.transient(app.window)
        win.protocol('WM_DELETE_WINDOW', self.cancel)
        win.bind('<Escape>', lambda event: self.cancel())
        cameras = app.cfg['cameras']
        size = min(336, (win.winfo_screenwidth()-100)//len(cameras)-24)
        self.size = (size, int(size*.72))
        names = [LABELS[c['name']] for c in cameras]
        self.by_label = {LABELS[c['name']]: c['name'] for c in cameras}
        tk.Label(win, bg='#101827', fg='white', font=('Sans', 13, 'bold'),
                 text='按实时画面选择每个 USB 端口对应的视角').pack(anchor='w', padx=18, pady=(14, 8))
        body = tk.Frame(win, bg='#101827')
        body.pack(padx=10)
        for idx, cam in enumerate(cameras):
            card = tk.Frame(body, bg='#19263a')
            card.grid(row=0, column=idx, padx=6)
            tk.Label(card, text='USB  '+cam['usb_path'], fg='#83ecbd', bg='#19263a',
                     font=('Sans', 11, 'bold')).pack(pady=8)
            canvas = tk.Canvas(card, width=size, height=self.size[1], bg='#050b15', highlightthickness=0)
            canvas.shown_frame = None
            canvas.pack(padx=6)
            role = tk.StringVar(win, LABELS[cam['name']])
            rotation = tk.StringVar(win, str(cam.get('preview_rotation_cw', 0))+'°')
            for title, var, options in [('视角', role, names), ('顺时针旋转', rotation, ['0°','90°','180°','270°'])]:
                row = tk.Frame(card, bg='#19263a')
                row.pack(fill='x', padx=12, pady=7)
                tk.Label(row, text=title, fg='white', bg='#19263a').pack(side='left')
                ttk.Combobox(row, state='readonly', values=options, textvariable=var,
                             width=10).pack(side='right')
            self.rows.append((cam, canvas, role, rotation))
        self.note = tk.StringVar(win, '旋转仅用于预览，原始图像保持不变。保存后下次启动自动使用。')
        tk.Label(win, textvariable=self.note, wraplength=(size+10)*len(cameras), justify='left',
                 fg='#e5cb83', bg='#101827').pack(anchor='w', padx=16, pady=10)
        footer = tk.Frame(win, bg='#101827')
        footer.pack(fill='x', padx=16, pady=(0,14))
        tk.Button(footer, text='保存并应用', command=self.save, bg='#166347',
                  fg='white', padx=12, pady=5).pack(side='right')
        tk.Button(footer, text='取消', command=self.cancel, padx=12, pady=5).pack(side='right', padx=10)
        win.grab_set()
        win.focus_set()
        app.busy = True
        self.refresh()

    def refresh(self):
        cameras = self.app.cameras
        try:
            frames = getattr(cameras, 'previews', cameras.latest)()
            now = time.monotonic()
        except RuntimeError:
            frames = {}
            now = None
        for cam, canvas, _, rot in self.rows:
            frame = frames.get(cam['name'])
            if (frame is None and getattr(canvas, 'stream', None) is cameras
                    and hold_preview(canvas.shown_frame, now)):
                if not canvas.find_withtag('delay'):
                    canvas.create_text(8, 8, anchor='nw', text='预览有延迟', fill='#ffbf66', tags='delay')
                continue
            canvas.delete('all')
            canvas.shown_frame = None
            canvas.photo = None
            x, y = self.size[0]//2, self.size[1]//2
            if not frame or frame.get('usb_path') != cam['usb_path']:
                canvas.create_text(x, y, text='等待相机画面', fill='white')
                continue
            try:
                image = preview_image(frame['rgb'], int(rot.get()[:-1]))
                canvas.photo = ImageTk.PhotoImage(image.resize(fitted_size(image.size, self.size)), master=canvas)
                canvas.create_image(x, y, image=canvas.photo)
                canvas.stream, canvas.shown_frame = cameras, frame
            except Exception as exc:
                canvas.create_text(x, y, text='画面无法解码', fill='white')
                self.note.set(describe(exc))
        self.timer = self.win.after(150, self.refresh)

    def cancel(self):
        if self.timer is not None:
            self.win.after_cancel(self.timer)
        self.win.destroy()
        self.app.busy = False

    def save(self):
        from camera_modes import remap_views
        app = self.app
        try:
            views = make_views((self.by_label[role.get()], c['usb_path'], int(rot.get()[:-1]))
                               for c, _, role, rot in self.rows)
            cameras = remap_views(app.cfg['cameras'], views)
        except (KeyError, ValueError) as exc:
            self.note.set(describe(exc))
            return
        self.cancel()
        if cameras == app.cfg['cameras']:
            app.status.set('相机视角未变更')
            return
        if not app.idle_for_setup():
            return
        old_stream, old_cfg = app.cameras, app.cfg
        new_cfg = dict(old_cfg, cameras=cameras)
        app.busy = app.switching_views = True
        app.cameras_ready = False
        app.status.set('正在验证各路 MJPEG 相机画面并保存视角…')
        for button in (app.start_button, app.mode_selector, app.transport_selector,
                       app.views_button, app.preset_selector):
            button.configure(state='disabled')
        for pane in app.camera_panes.values():
            pane.bind_camera(pane.camera)
        details = app.display_readouts.details
        if details is not None and details.winfo_exists():
            details.destroy()

        def apply():
            return switch_views(old_stream, self.factory, old_cfg, new_cfg, app.config_path)

        def complete(result, error):
            app.busy = app.switching_views = False
            if error:
                app.status.set(describe(error))
                app.log('camera_views_failed', reason=describe(error))
            else:
                app.cameras, app.cfg, failure = result
                for camera in app.cfg['cameras']:
                    app.camera_panes[camera['name']].bind_camera(camera)
                app.cameras_ready = True
                app.status.set(failure or '相机视角已保存在本机，下次启动自动生效。')
                app.log('camera_views_failed' if failure else 'camera_views_saved', reason=failure, views=views)
            app.mode_selector.configure(state='readonly')
            app.transport_selector.configure(state='readonly')
            app.views_button.configure(state='normal')
            app.start_button.configure(state='normal' if result else 'disabled')
            if app.close_after_views:
                app.close()

        app.jobs.submit(apply, complete)
