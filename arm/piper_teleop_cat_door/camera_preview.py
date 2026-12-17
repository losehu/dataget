"""Responsive, aspect-preserving previews; saved frames are never transformed."""
import tkinter as tk
from PIL import Image, ImageTk

from camera_roles import display_cameras
from camera_usb import usb_title


def preview_image(rgb, rotation_cw):
    image = Image.fromarray(rgb)
    transform = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
                 270: Image.Transpose.ROTATE_90}.get(rotation_cw)
    return image.transpose(transform) if transform is not None else image


def fitted_size(image_size, viewport_size):
    width, height = image_size
    available_width, available_height = viewport_size
    scale = min(available_width/width, available_height/height)
    return (max(1, min(available_width, round(width*scale))),
            max(1, min(available_height, round(height*scale))))


class CameraPane(tk.Frame):
    def __init__(self, parent, camera):
        super().__init__(parent, bg='#172338')
        self.camera = camera
        self.image = None
        self.photo = None
        self.resize_job = None
        self.shown_frame = None
        self.shown_usb = None
        self.rowconfigure(1, weight=1)
        self.columnconfigure(0, weight=1)
        self.title = tk.Label(self, bg='#172338', font=('Sans', 12, 'bold'))
        self.title.grid(row=0, column=0, pady=(4, 1))
        self.canvas = tk.Canvas(self, bg='black', width=320, height=220,
                                highlightthickness=0)
        self.canvas.grid(row=1, column=0, sticky='nsew')
        self.image_id = self.canvas.create_image(0, 0, anchor='center')
        self.canvas.bind('<Configure>', self.on_resize)
        self.bind_camera(camera)

    def bind_camera(self, camera):
        if self.resize_job is not None:
            self.after_cancel(self.resize_job)
            self.resize_job = None
        self.canvas.itemconfigure(self.image_id, image='')
        self.image = self.photo = self.shown_frame = self.shown_usb = None
        self.camera = camera
        from operator_messages import camera_label
        self.title_text = camera_label(camera)
        if camera.get('identity_method') == 'uvc_port':
            self.title_text += '  ·  ' + camera['usb_path']
        self.update_usb(None)

    def update_usb(self, speed):
        text, colour = usb_title(speed)
        if self.shown_usb != (text, colour):
            self.title.configure(text=self.title_text+'  ·  '+text, fg=colour)
            self.shown_usb = (text, colour)

    def on_resize(self, unused):
        if self.resize_job is not None:
            self.after_cancel(self.resize_job)
        self.resize_job = self.after(60, self.paint)

    def update_preview(self, frame):
        if frame is None:
            if self.shown_usb is not None:
                self.canvas.itemconfigure(self.image_id, image='')
                self.image = self.photo = self.shown_frame = self.shown_usb = None
                self.title.configure(text=self.title_text+'  ·  等待预览', fg='#ffbf66')
            return
        self.update_usb(frame.get('usb_speed_mbps'))
        if frame is not self.shown_frame:
            self.update_frame(frame['rgb'])
            self.shown_frame = frame

    def update_frame(self, rgb):
        self.image = preview_image(rgb, int(self.camera.get('preview_rotation_cw', 0)))
        if self.resize_job is not None:
            self.after_cancel(self.resize_job)
            self.resize_job = None
        self.paint()

    def paint(self):
        self.resize_job = None
        if self.image is None:
            return
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        if width < 2 or height < 2:
            return
        # Fit the rotated image uniformly: full FOV, no stretch or crop.
        # Only this widget's image is resized; recorder buffers stay untouched.
        size = fitted_size(self.image.size, (width, height))
        fitted = self.image.resize(size, Image.Resampling.BILINEAR)
        self.photo = ImageTk.PhotoImage(fitted, master=self.canvas)
        self.canvas.coords(self.image_id, width/2, height/2)
        self.canvas.itemconfigure(self.image_id, image=self.photo)


def build_media_layout(parent, cfg, arm_view_class):
    media = tk.Frame(parent, bg='#101827')
    count = len(cfg['cameras'])
    media.columnconfigure(tuple(range(count)), weight=1, uniform='views')
    media.rowconfigure(0, weight=4, minsize=300)
    media.rowconfigure(1, weight=1, minsize=170)
    panes = {}
    for column, camera in enumerate(display_cameras(cfg)):
        pane = CameraPane(media, camera)
        pane.grid(row=0, column=column, sticky='nsew', padx=6, pady=(0, 8))
        panes[camera['name']] = pane
    arm_box = tk.Frame(media, bg='#172338')
    arm_box.grid(row=1, column=1 if count == 3 else 0, columnspan=1 if count == 3 else count,
                 sticky='nsew', padx=6)
    arm_box.columnconfigure(0, weight=1)
    arm_box.rowconfigure(1, weight=1)
    tk.Label(arm_box, text='机械臂姿态 · ARM 橙 / LubanCat 蓝',
             bg='#172338', fg='white', font=('Sans', 11)).grid(row=0, column=0, pady=3)
    arm_view = arm_view_class(arm_box, cfg.get('dh_is_offset', 1))
    arm_view.configure(width=320, height=160)
    arm_view.grid(row=1, column=0, sticky='nsew')
    return media, panes, arm_view
