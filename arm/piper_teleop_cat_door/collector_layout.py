"""Compact desktop presentation. All actions call existing App handlers."""
from pathlib import Path
import re
import tkinter as tk
from tkinter import ttk

import action_state
from collector_support import PRESETS, selected_preset
from arm_view import ArmView
from camera_modes import modes_for, selected_mode
from camera_preview import build_media_layout
from recording_lamp import RecordingLamp, STATES
from stop_banner import StopBanner
from transport_profiles import PROFILES, current_profile

BG = '#101827'


def compact_counter(text):
    retained = re.search(r'(?:板上保留|累计已保留) (\d+) 条', text)
    if not retained:
        return '只读试录' if '只读试录' in text else text
    problem = re.search(r'带问题 (\d+)', text)
    pending = re.search(r'待审查 (\d+) 条', text)
    next_id = re.search(r'下次编号 (\d+)', text)
    today = re.search(r'今日采集 (\d+)', text)
    session = re.search(r'本次 (\d+)', text)
    return '今日采集 %s · 本次 %s   |   板上 %s · 问题 %s · 待审 %s · 下条 %s' % (
        today[1] if today else '0', session[1] if session else '0',
        retained[1], problem[1] if problem else '0',
        pending[1] if pending else '0', next_id[1] if next_id else '—')


def compact_network(text):
    rtt = re.search(r'往返\s*([\d.]+)\s*ms', text)
    mode = text.split(' ', 1)[0] if not text.startswith('USB RNDIS') else 'USB RNDIS'
    return '%s %s ms · LubanCat 本地保存' % (mode,rtt[1]) if rtt else text.split('；')[0]


def compact_state(follow, record, status, sway=''):
    if follow.startswith('跟随中'):
        follow = '跟随中' + ('（主臂静止）' if '主臂静止' in follow else '')
    elif follow.startswith('未启动'):
        follow = '未跟随'
    elif follow.startswith('已停止：'):
        if status == '跟随停止：' + follow.split('：', 1)[1]:
            status = ''
        follow = '已停止'   # the banner carries the reason in full
    else:
        follow = follow.split(' · ')[0]
    record = record.replace('未开始记录', '未录制')
    routine = (status.startswith(('预览中', '正在记录', '正在准备录制', '相机已切换'))
               or re.match(r'^\d+ 路相机在线', status))
    message = '' if routine else status.replace('\n', ' ').split('；')[0]
    return '  |  '.join(part for part in (follow, record, sway, message) if part)


class CompactReadouts:
    def __init__(self, app, counter_label, network_label, state_label):
        self.app = app
        self.counter_label, self.network_label, self.state_label = counter_label, network_label, state_label
        self.cache = None
        self.details = None
        self.lamp = None
        # Other layouts use the entire lower row for the arm view.
        if len(app.camera_panes) == 3:
            self.lamp = RecordingLamp(app.media)
            self.lamp.grid(row=1, column=0, sticky='nsew', padx=6)
        self.traces = [variable.trace_add('write', self.refresh)
                       for variable in (app.counter, app.network_status, app.follow_status,
                                        app.record_status, app.status, *self.sway())]
        self.refresh()

    def sway(self):
        variable = getattr(self.app, 'sway_note', None)
        return () if variable is None else (variable,)

    def refresh(self, *unused):
        app = self.app
        if self.lamp is not None:
            self.lamp.refresh(app)
        values = tuple(variable.get() for variable in
                       (app.counter, app.network_status, app.follow_status, app.record_status, app.status))
        # The lamp shows the angle in large type. Only layouts without it need this line.
        sway = '' if self.lamp is not None else ''.join(variable.get() for variable in self.sway())
        phase = self.lamp.phase if self.lamp is not None else None
        if (values, phase, sway) == self.cache:
            return
        self.cache = values, phase, sway
        counter, network, follow, record, status = values
        self.counter_label.configure(text=compact_counter(counter))
        self.network_label.configure(text=compact_network(network),
                                     fg='#ff7777' if '异常' in network else '#8ad8ff')
        alert = any(word in status for word in ('错误', '失败', '异常', '禁止', '超时', '超出', '损坏', '中断'))
        colour = STATES[phase][0] if phase else '#ffdc8c'
        self.state_label.configure(text=compact_state(follow, record, status, sway),
                                   fg='#ff7777' if alert else colour)

    def show_details(self):
        if self.details is not None and self.details.winfo_exists():
            self.details.lift()
            return
        app = self.app
        detail = self.details = tk.Toplevel(app.window)
        detail.title('设备与采集详情')
        detail.configure(bg=BG)
        detail.geometry('1050x440')
        detail.transient(app.window)
        detail.bind('<Escape>', lambda event: app.stop_motion())
        variables = [app.counter, app.network_status, app.follow_status,
                     app.record_status, app.status, app.summary]
        if getattr(app, 'live_archive', None):
            variables.append(app.live_archive['bar'].details)
        for variable in variables:
            tk.Label(detail, textvariable=variable, bg=BG, fg='#dbe5ef', anchor='w',
                     justify='left', wraplength=1000, font=('Sans', 11)).pack(fill='x', padx=16, pady=5)
        folder = app.cfg.get('remote_data_root', str(Path(app.cfg['data_root']).absolute()))
        cameras = []
        for c in app.cfg['cameras']:
            identity = ('USB 端口 ' + c['usb_path'] if c.get('identity_method') == 'uvc_port'
                        else '序列号 ' + c.get('factory_serial', c['serial']))
            cameras.append('%s / %s · %s · 预览顺时针 %d°' %
                           (c['name'], c.get('label', c['name']), identity, c.get('preview_rotation_cw', 0)))
        tk.Label(detail, text='LubanCat 本地采集与保存；网络传预览、控制和记录指令，预览跳帧不影响原始录制。\n保存目录：'+folder+'\n'+'\n'.join(cameras), bg=BG, fg='#aab8ca',
                 anchor='w', justify='left', wraplength=1000, font=('Sans', 10)).pack(fill='x', padx=16, pady=8)


def build_collector_layout(app, cfg):
    window = app.window
    button_text = '#111827' if window.tk.call('tk', 'windowingsystem') == 'aqua' else 'white'
    header = tk.Frame(window, bg=BG)
    header.pack(fill='x', padx=14, pady=(8, 3))
    tk.Label(header, text='PiPER · ARM → LubanCat', bg=BG, fg='white',
             font=('Sans', 16, 'bold')).pack(side='left')
    counter = tk.Label(header, bg=BG, fg='#68edab', font=('Sans', 10))
    counter.pack(side='left', padx=18)
    network = tk.Label(header, bg=BG, font=('Sans', 10))
    network.pack(side='right', padx=12)
    app.battery_label = tk.Label(header, bg=BG, font=('Sans', 11, 'bold'))     # filled by base_feed_ui
    app.battery_label.pack(side='right', padx=6)

    inputs = tk.Frame(window, bg=BG)
    inputs.pack(fill='x', padx=14, pady=(2, 5))
    if not app.diagnostic_seconds:
        # First and on the right, so the task field gives way on a narrow window.
        app.sway_check = tk.Checkbutton(inputs, text='计算晃动角度', variable=app.sway_wanted, command=app.change_sway,
                                        bg=BG, fg='white', selectcolor='#22304a', activebackground=BG,
                                        activeforeground='white', disabledforeground='#8593a6',
                                        highlightthickness=0, borderwidth=0, takefocus=0)
        app.sway_check.pack(side='right', padx=(12, 0))
    tk.Label(inputs, text='连接', bg=BG, fg='white').pack(side='left', padx=(0, 6))
    app.transport_name = current_profile()
    app.transport_label = tk.StringVar(value=PROFILES[app.transport_name]['label'])
    app.transport_selector = ttk.Combobox(inputs, textvariable=app.transport_label, state='readonly',
                                         values=[p['label'] for p in PROFILES.values()], width=13)
    app.transport_selector.pack(side='left',padx=(0,14))
    app.transport_selector.bind('<<ComboboxSelected>>', app.change_transport)
    tk.Label(inputs, text='跟随档位', bg=BG, fg='white').pack(side='left', padx=(0, 5))
    app.preset_label = tk.StringVar(value=PRESETS[selected_preset(cfg)])
    app.preset_selector = ttk.Combobox(inputs, textvariable=app.preset_label, state='readonly',
                                       values=list(PRESETS.values()), width=16)
    app.preset_selector.pack(side='left', padx=(0, 12))
    app.preset_selector.bind('<<ComboboxSelected>>', app.change_preset)
    tk.Label(inputs, text='模式', bg=BG, fg='white').pack(side='left', padx=(0, 6))
    app.camera_modes = modes_for(cfg)
    app.mode_name = selected_mode(cfg)
    app.mode_label = tk.StringVar(value=app.camera_modes[app.mode_name]['label'])
    app.mode_selector = ttk.Combobox(inputs, textvariable=app.mode_label, state='readonly',
                                    values=[mode['label'] for mode in app.camera_modes.values()], width=30)
    app.mode_selector.pack(side='left')
    app.mode_selector.bind('<<ComboboxSelected>>', app.change_camera_mode)
    tk.Label(inputs, text='任务', bg=BG, fg='white').pack(side='left', padx=(16, 6))
    app.task_entry = ttk.Entry(inputs, textvariable=app.task, font=('Sans', 11))
    app.task_entry.pack(side='left', fill='x', expand=True)
    app.task_entry.bind('<Return>', lambda event: window.focus_set())
    app.task_entry.bind('<KP_Enter>', lambda event: window.focus_set())
    app.task_entry.bind('<Escape>', lambda event: app.stop_motion())

    app.media, app.camera_panes, app.arm_view = build_media_layout(window, cfg, ArmView)
    app.media.pack(fill='both', expand=True, padx=8, pady=4)

    actions = tk.Frame(window, bg=BG)
    actions.pack(fill='x', padx=14, pady=(3, 3))
    app.action_row = actions
    app.stop_banner = StopBanner(app)
    # takefocus=0: Space on a focused button would press it as well as save.
    for name, label, function, colour in [
            ('start_button', app.start_label, app.start_motion, '#186e55'),
            ('record_button', 'Enter 开始', app.start_episode, '#116546'),
            ('save_button', 'Space 保存', app.end_episode, '#185d87'),
            ('discard_button', 'Backspace 作废', app.discard_episode, '#5c4654'),
            ('stop_button', 'Esc 停止', app.stop_motion, '#b7293d')]:
        button = tk.Button(actions, text=label, command=function, bg=colour, fg=button_text,
                           disabledforeground=action_state.OFF[1], takefocus=0,
                           font=('Sans', 11, 'bold'), padx=12, pady=6)
        button.colour = colour
        if name == 'start_button':
            # Its text changes with the phase. The other buttons must not move under the pointer.
            button.configure(width=max(sum(2 if ord(c) > 127 else 1 for c in t) * 5 // 6 + 1
                                       for t in (label, '准备/回位中…')))
        button.pack(side='left', padx=(0, 6))
        setattr(app, name, button)
    app.review_button = tk.Button(actions, text='待审', command=app.review_pending, takefocus=0, padx=8, pady=6)
    app.review_button.pack(side='right', padx=(6, 0))
    if not app.diagnostic_seconds:
        port_views = all(c.get('identity_method') == 'uvc_port' for c in cfg['cameras'])
        app.views_button = tk.Button(actions, text='相机视角' if port_views else '配置视角',
                                     command=app.configure_views, takefocus=0, padx=8, pady=6)
        app.views_button.pack(side='right', padx=(6, 0))
    details_button = tk.Button(actions, text='详情', font=('Sans', 11), takefocus=0, padx=10, pady=6)
    details_button.pack(side='right')
    tk.Label(actions, text='清场、支撑双臂、闭合主夹爪；回位 J1=-90°，其余0°', bg=BG, fg='#aab8ca',
             font=('Sans', 10), anchor='e').pack(side='right', fill='x', expand=True)

    state = tk.Label(window, bg=BG, anchor='w', height=1, width=1, font=('Sans', 10))
    state.pack(fill='x', padx=14, pady=(1, 7))
    app.display_readouts = CompactReadouts(app, counter, network, state)
    details_button.configure(command=app.display_readouts.show_details)
    action_state.refresh(app)
