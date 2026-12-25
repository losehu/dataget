#!/usr/bin/env python3
"""Desktop leader/follower recorder. Startup/--check/--diagnostic never command arms."""
import argparse
import datetime
import gc
import json
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import can
import cv2
import numpy as np
from PIL import Image, ImageTk

from control import leader_first, Controller, PassiveSampler, LEADER_MOUNT_RIGHT
from hardware import Cameras, CanReader, FramesUnavailable, arm_locks, check_interfaces, emergency, transmit, query_firmware, restore_leader_drag, settle_leader_bus
from recorder import Episode
from library import Library, collected_today, swing_today
from arm_view import ArmView
from home_dialog import HomePlanDialog
from wired_client import open_bus, get_link
from collector_layout import build_collector_layout
from recording_lamp import episode_phase, lamp_state
from sounds import Sounds
from collector_support import PRESETS, selected_preset, write_config, describe, SerialJobs
from device_recovery import DeviceRecovery, idle as recovery_idle, unregistered
from operator_messages import device_names, explain, operator_choice
from camera_usb import require_usb3
from storage import require_storage
import action_state
import live_archive_ui
import base_feed_ui
import bag_sway
import wired_cameras
from transport_profiles import PROFILES, current_profile, label as transport_label
from transport_switch import switch_idle, ensure_startup_connection

ROOT = Path(__file__).resolve().parent


class App:
    def __init__(self, cfg, config_path, diagnostic_seconds=0):
        self.cfg, self.config_path = cfg, config_path
        self.early_home = self.read_early_home()
        self.start_label = '主臂先回 5% · 从臂确认后跟随' if self.early_home else '回位并启动跟随'
        self.control = None
        self.home_dialog = None
        self.episode = None
        self.last_ep = None
        self.busy = False
        self.setup_cancelled = threading.Event()
        self.setup_tx_lock = threading.Lock()
        self.closing = False
        self.switching_transport = False
        self.switching_views = False
        self.close_after_views = False
        self.transport_failed = False
        self.close_after_transport = False
        self.cfg['connection_profile'] = current_profile()
        self.session_saved = 0
        self.last_ctrl_error = None
        self.saved_control = None
        self.config_pending = False
        self.cameras_ready = False
        self.preview_held = False
        self.recovery = DeviceRecovery()
        self.start_gate = action_state.StartGate()
        self.diagnostic_seconds = diagnostic_seconds
        self.diagnostic_ready_at = None
        require_storage(cfg)
        # Avoid large OpenCV worker pools and long Python hand-off intervals
        # competing with the 8.33 ms CAN loop on the same host.
        cv2.setNumThreads(1)
        # 0.1 ms: with 1 ms, a 1 ms-CPU control step was stretched to 13-17 ms
        # waiting for the GIL behind UI/preview threads (GIL convoy).
        sys.setswitchinterval(.0001)
        from board_catalog import BoardCatalog
        self.cameras = Cameras(cfg)
        self.library = None if diagnostic_seconds else (
            BoardCatalog(cfg['data_root'], lambda: self.cameras) if cfg.get('record_on_nvidia')
            else Library(cfg['data_root'], write_behind=True))
        self.initial_catalog = True
        self.leader, self.follower = CanReader(cfg['leader']), CanReader(cfg['follower'])
        self.window = tk.Tk()
        self.jobs = SerialJobs(self.window)
        self.io_action = None
        self.cancel_start = False
        self.saving_episode = None
        self.start_after_save = False
        self.record_phase = None
        self.pending_error = None
        self.pending_count = 0
        self.review_queue = []
        self.cfg['follow_preset'] = selected_preset(cfg)
        self.gc_was_enabled = gc.isenabled()
        gc.disable()
        self.last_idle_gc = time.monotonic()
        self.window.title('PiPER 遥操采集 · 开门版 · ARM → LubanCat · 主臂固定右侧装')
        screen_width = self.window.winfo_screenwidth()
        screen_height = self.window.winfo_screenheight()
        preferred_width, preferred_height = (1500, 980) if len(cfg['cameras']) > 2 else (1220, 940)
        # Leave room for the desktop panel and window decorations.
        width = min(preferred_width, screen_width - 80)
        height = min(preferred_height, screen_height - 90)
        x = (screen_width - width) // 2
        y = (screen_height - height) // 2
        self.window.geometry(f'{width}x{height}+{x}+{y}')
        self.window.minsize(min(1100, width), min(720, height))
        self.window.configure(bg='#101827')
        self.status = tk.StringVar(value='预览中。打开窗口不会使能、移动或解除急停。')
        self.summary = tk.StringVar(value='等待设备')
        self.record_status = tk.StringVar(value='未开始记录')
        self.follow_status = tk.StringVar(value='未启动跟随')
        self.counter = tk.StringVar()
        self.network_status = tk.StringVar(value='正在检查所选连接…')
        self.task = tk.StringVar(value=cfg.get('default_task', 'Pick up all the objects on the table and place them in the box.'))
        self.start_hint = None
        self.sound_phase = None
        self.sounds = Sounds()
        self.sway_note = tk.StringVar()
        self.sway_readout = bag_sway.Readout()
        self.sway = None
        self.sway_wanted = tk.BooleanVar(value=self.sway_enabled())
        build_collector_layout(self, cfg)
        self.window.bind('<Return>', self.on_enter)
        self.window.bind('<KP_Enter>', self.on_enter)
        self.window.bind('<BackSpace>', self.on_backspace)
        self.window.bind('<space>', self.on_space)
        self.window.bind('<Escape>', lambda e: self.stop_motion())
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        signal.signal(signal.SIGINT, lambda *a: self.stop_motion())
        signal.signal(signal.SIGTERM, lambda *a: self.close())
        signal.signal(signal.SIGHUP, lambda *a: self.close())
        live_archive_ui.start(self)
        base_feed_ui.start(self)
        self.start_sway()
        self.window.after(100, self.tick)


    def _record_notice(self, phase, text):
        """UI state between recordings, including reservation, review and commit."""
        self.record_phase = phase
        self.record_status.set(text)
        if phase == '录制失败':
            self.sound('fault')
            self.sound_phase = phase

    def sound(self, name):
        sounds = getattr(self, 'sounds', None)
        if sounds is not None:
            sounds.play(name)

    def change_preset(self, unused=None):
        old = selected_preset(self.cfg)
        requested = next((k for k, v in PRESETS.items() if v == self.preset_label.get()), None)
        self.preset_label.set(PRESETS[old])
        if not requested or requested == old:
            return
        if (self.diagnostic_seconds or not self.idle_for_setup() or self.switching_transport or
                (self.episode and self.episode is not self.last_ep) or
                (self.control and getattr(self.control, 'guard', None) and self.control.guard.is_alive())):
            self.status.set('请先停止跟随，完成保存和审查，再切换档位。')
            return
        def saved():
            self.cfg['follow_preset'] = requested
            self.preset_label.set(PRESETS[requested])
            self.log('follow_preset_changed', preset=requested, previous=old)
            self.status.set('已选择%s，下一次手动启动跟随时生效。' % PRESETS[requested])
        self._save_settings(dict(self.cfg, follow_preset=requested), '档位未切换，保存失败', saved)

    def sway_enabled(self):
        return self.cfg.get('sway_enabled', True) is not False

    def change_sway(self):
        """Measure the bag's swing, or not, for tasks without a bag. Remembered on this host."""
        wanted, old = bool(self.sway_wanted.get()), self.sway_enabled()
        self.sway_wanted.set(old)               # the box shows what is in effect
        if wanted == old:
            return
        if not action_state.available(self)['swing']:
            self.status.set('请等本条录制并保存完成，再切换晃动角度计算。')
            return
        def saved():
            self.cfg['sway_enabled'] = wanted
            self.sway_wanted.set(wanted)
            self.log('sway_enabled_changed', enabled=wanted)
            if wanted:
                self.start_sway()
                self.status.set('已打开晃动角度计算，从下一条录制开始。')
            else:
                self.stop_sway()
                self.sway_readout.last = None   # the lamp returns to its large size
                self.sway_note.set('')
                self.status.set('已关闭晃动角度计算：不检测、不提醒，录制的数据里没有晃动结果。')
        self._save_settings(dict(self.cfg, sway_enabled=wanted), '晃动角度计算未切换，保存失败', saved)

    def _save_settings(self, cfg, failure, saved=None):
        snapshot = dict(cfg)
        self.config_pending = True
        def complete(_, error):
            self.config_pending = False
            if error:
                self.status.set(failure + '：' + describe(error))
                self.log('config_error', reason=describe(error))
            elif saved:
                saved()
        self.jobs.submit(lambda: write_config(self.config_path, snapshot), complete)

    def _submit_library(self, name, work, done):
        # Only one state transition can be in flight. No Tk calls on the writer.
        if self.io_action:
            raise RuntimeError('已有数据保存任务')
        self.busy = True
        def completed(result, error):
            self.io_action = None
            self.busy = False
            if error is not None:
                self._clear_next_recording()
                self.log('catalog_error', action=name, reason=describe(error))
                self.status.set(name + '失败：' + describe(error))
                if name == '登记':
                    self.pending_error = self.episode
                self._record_notice('录制失败', '保存失败，请检查数据目录并点“待审”重试' if name == '登记' else name + '失败')
                self.task_entry.configure(state='normal')
                self.review_queue.clear()
                return
            done(result)
        self.io_action = (name, self.jobs.submit(work, completed))

    def _cancel_reservation(self, idx, reason, failed=False):
        self._record_notice('录制失败' if failed else None, '未开始录制' if failed else '已取消本条')
        self.status.set(reason)
        self._submit_library('取消预留', lambda: self.library.cancel(idx, reason), lambda _: None)

    def configure_views(self):
        if self.diagnostic_seconds or not self.idle_for_setup() or self.switching_transport:
            return
        guard = getattr(self.control, 'guard', None)
        if guard and guard.is_alive():
            self.status.set('等待控制进程完全退出后再设置视角。')
            return
        if all(c.get('identity_method') == 'uvc_port' for c in self.cfg['cameras']):
            from camera_views import ViewDialog
            ViewDialog(self, Cameras)
            return
        installer = Path.home()/'.local/share/piper-installer/install.sh'
        if not messagebox.askokcancel('配置视角', '关闭采集窗口并打开视角设置？请等待归档结束后再连接。'):
            return
        import subprocess
        def launch():
            if not installer.is_file():
                raise FileNotFoundError('请从完整安装包运行 ./install.sh --rebind')
            subprocess.Popen(['/bin/bash',str(installer),'--rebind'],start_new_session=True)
        def launched(_, error):
            self.busy = False
            if error:
                self.status.set('部署助手启动失败：' + str(error))
            else:
                self.close()
        self.busy = True
        self.jobs.submit(launch, launched)

    def change_camera_mode(self, unused=None):
        requested=next(name for name,mode in self.camera_modes.items() if mode['label']==self.mode_label.get())
        if requested==self.mode_name:
            return
        if self.cfg.get('camera_usb_mbps') == 480 and requested != '1280x720_30':
            self.mode_label.set(self.camera_modes[self.mode_name]['label'])
            self.status.set('三路 USB 2.0 共用集线器，当前配置为 1280×720 MJPEG 30 帧。')
            return
        if self.diagnostic_seconds or not self.idle_for_setup():
            self.mode_label.set(self.camera_modes[self.mode_name]['label'])
            return
        self.busy=True
        self.mode_selector.configure(state='disabled')
        self.status.set('正在切换相机原生分辨率，未发送机械臂控制指令…')
        threading.Thread(target=self.switch_camera_worker,args=(requested,),daemon=True).start()

    def change_transport(self, unused=None):
        requested=next(n for n,p in PROFILES.items() if p['label']==self.transport_label.get())
        if requested==self.transport_name and not self.transport_failed:
            return
        pending_review=self.episode and self.last_ep is not self.episode
        guard=getattr(self.control,'guard',None) if self.control else None
        if (self.diagnostic_seconds or self.busy or self.config_pending or pending_review
                or (self.control and self.control.thread.is_alive())
                or (guard and guard.is_alive())
                or (self.episode and not self.episode.done.is_set())):
            self.transport_label.set(PROFILES[self.transport_name]['label'])
            self.status.set('请先 Esc 停止跟随，结束保存并完成数据审查，再切换连接。')
            return
        self.setup_cancelled.clear()
        self.busy=self.switching_transport=True
        self.transport_selector.configure(state='disabled')
        self.mode_selector.configure(state='disabled')
        self.start_button.configure(state='disabled')
        self.status.set('正在切换到%s：控制、相机和 LubanCat 保存目录…' % PROFILES[requested]['label'])
        threading.Thread(target=self.switch_transport_worker,args=(requested,),daemon=True).start()

    def switch_transport_worker(self, requested):
        result=None;error=None
        try:
            result=switch_idle(self,requested)
        except Exception as caught:
            error=str(caught)
        def complete():
            if result:
                for name,resource in result['resources'].items():setattr(self,name,resource)
                if hasattr(self.library,'catalog_camera'):
                    self.library.catalog_camera(lambda: self.cameras)
                self.transport_name=result['profile']
                self.cfg['connection_profile']=self.transport_name
                self.transport_failed=False
                error_text=result['error']
                self.status.set(('切换失败，已恢复%s：%s' % (PROFILES[self.transport_name]['label'],error_text))
                                if error_text else '已切换到%s；数据仍存 LubanCat，请手动启动跟随。' % PROFILES[self.transport_name]['label'])
                self._save_settings(self.cfg, '连接已切换，配置保存失败')
                self.log('connection_changed', profile=self.transport_name, requested=requested,
                         recovered=bool(error_text), motion_started=False)
            else:
                self.transport_failed=any(getattr(self,n,None) is None for n in ('cameras','follower','library'))
                self.status.set('连接切换失败：'+explain(error, self.cfg))
            self.control=None;self.saved_control=None;self.last_ctrl_error=None
            self.stop_banner.hide()
            self.episode=None;self.last_ep=None;self.cameras_ready=False
            self.follow_status.set('未启动跟随')
            self._record_notice(None, '未开始记录')
            self.transport_label.set(PROFILES[self.transport_name]['label'])
            self.busy=self.switching_transport=False
            self.transport_selector.configure(state='readonly');self.mode_selector.configure(state='readonly')
            self.start_button.configure(state='disabled' if self.transport_failed else 'normal',text=self.start_label)
            if self.close_after_transport:self.close()
        self.window.after(0,complete)

    def switch_camera_worker(self, requested):
        old_cfg=self.cfg
        new_cfg=dict(old_cfg)
        new_cfg.update({k:v for k,v in self.camera_modes[requested].items() if k!='label'})
        self.cameras.close()
        result=None
        error=None
        chosen=requested
        for candidate, name in ((new_cfg,requested),(old_cfg,self.mode_name)):
            candidate_cameras=None
            try:
                candidate_cameras=Cameras(candidate)
                deadline=time.monotonic()+12
                while not self.closing:
                    try:
                        candidate_cameras.latest()
                        break
                    except RuntimeError:
                        if candidate_cameras.errors or time.monotonic()>deadline:
                            raise
                        time.sleep(.05)
                if self.closing:
                    candidate_cameras.close()
                    return
                result=candidate_cameras
                new_cfg=candidate
                chosen=name
                break
            except Exception as caught:
                error=str(caught)
                if candidate_cameras:
                    candidate_cameras.close()
        def complete():
            self.busy=False
            self.mode_selector.configure(state='readonly')
            if self.closing:
                if result:result.close()
                return
            if result:
                self.cameras=result
                self.cfg=new_cfg
                self.mode_name=chosen
                self.cameras_ready=False
                self._save_settings(self.cfg, '预览已切换，配置保存失败')
                self.log('camera_mode_changed',mode=chosen,width=new_cfg['width'],height=new_cfg['height'],fps=new_cfg['fps'])
                self.status.set(('相机已切换：' if chosen==requested else '切换失败，已恢复原模式：')+self.camera_modes[chosen]['label'])
            else:
                self.status.set('相机切换失败：'+explain(error, self.cfg))
            self.mode_label.set(self.camera_modes[self.mode_name]['label'])
        if not self.closing:
            self.window.after(0,complete)

    def on_enter(self, event):
        if event.widget is not self.task_entry:
            self.start_episode()

    def on_space(self, event):
        if event.widget is not self.task_entry:
            self.end_episode()

    def on_backspace(self, event):
        if event.widget is not self.task_entry:
            self.discard_episode()
            return 'break'

    def idle_for_setup(self, starting=False):
        # Following does not need the last recording registered; the next recording does.
        if self.transport_failed:
            self.status.set('连接尚未恢复，请先重新选择连接方式。')
            return False
        if (self.busy or self.config_pending or (self.control and self.control.thread.is_alive()) or
                (self.episode and (not self.episode.done.is_set() or self.last_ep is not self.episode)
                 and not (starting and unregistered(self)))):
            self.status.set('请先结束记录并停止跟随，等待保存完成后再准备。')
            return False
        return True

    def log(self, event, **details):
        record = json.dumps({'time': datetime.datetime.now().astimezone().isoformat(),
                             'event': event, **details}, ensure_ascii=False)
        if not self.jobs.closed:
            self.jobs.pool.submit(self._append_log, event, record)
        else:
            self._append_log(event, record)  # shutdown, after the guard is disarmed

    @staticmethod
    def _append_log(event, record):
        try:
            with (ROOT / 'operations.jsonl').open('a') as f:
                f.write(record + '\n')
        except OSError as error:
            print('操作日志写入失败：', error, record, flush=True)
        if event in ('follow_stopped', 'catalog_error', 'config_error'):
            print(record, flush=True)

    def operation(self, fn):
        self.busy = True
        self.setup_cancelled.clear()
        def run():
            try:
                check_interfaces(self.cfg)
                with arm_locks(self.cfg):
                    text = fn()
                self.window.after(0, lambda: self.status.set(text))
            except Exception as e:
                error = explain(e, self.cfg)
                self.window.after(0, lambda: self.status.set(error))
            finally:
                self.busy = False
        threading.Thread(target=run, daemon=True).start()

    def setup_command(self, fn):
        # A stop request cancels pending setup work; the stop packet is sent
        # after any setup transmission already in progress.
        with self.setup_tx_lock:
            if self.setup_cancelled.is_set() or self.closing:
                raise RuntimeError('准备操作已取消，请保持支撑。')
            forget = getattr(getattr(self.control, 'link', None), 'forget_leader_rest', None)
            if forget is not None:
                forget()
            fn()

    def recover(self):
        if not self.idle_for_setup():
            return
        if not messagebox.askokcancel('支撑两只机械臂', '解除急停会使关节失能，机械臂可能下落。\n请用手/支架支撑两臂后再点确定。\n本操作不使能、不回零、不启动跟随。'):
            return
        def op():
            done = []
            unverified = []
            for reader in (self.leader, self.follower):
                try:
                    status = reader.get([0x2A1])[0][0]
                except RuntimeError:
                    if reader is self.leader:
                        unverified.append(reader.channel)
                        continue  # Leader may emit no status; never claim that it was reset.
                    raise
                if status[1] == 1:
                    self.log('operator_requested_reset', channel=reader.channel)
                    with open_bus(channel=reader.channel, interface='socketcan') as bus:
                        self.setup_command(lambda: transmit(bus, 0x150, [2, 0, 0, 0, 0, 0, 0, 0]))
                    done.append(reader)
                elif status[1] != 0:
                    raise RuntimeError(reader.channel + ' 不是单纯急停，先处理故障。')
            time.sleep(.6)
            for reader in done:
                _, enabled = reader.status()
                if any(enabled):
                    raise RuntimeError(reader.channel + ' 复位后未确认全部失能，请继续支撑。')
            if unverified:
                return '从臂复位检查完成；主臂没有状态反馈，未复位也未确认主臂恢复。已配置主从时可点“恢复主臂拖动”。'
            return '解除急停已核对。保持支撑；接着配置主从。'
        self.operation(op)

    def restore_leader(self):
        if not self.idle_for_setup():
            return
        if not messagebox.askokcancel('恢复 主臂拖动',
                '请先支撑主臂，并确认已点过“配置主从”。\n本操作使用厂家“恢复主臂零力拖动”指令，会改变主臂电机工作模式。\n只操作主臂，不回零，也不启动从臂跟随。'):
            return
        def op():
            firmware = query_firmware(self.cfg['leader'])
            self.log('operator_requested_leader_drag_restore', channel=self.cfg['leader'], firmware=firmware)
            with open_bus(channel=self.cfg['leader'], interface='socketcan') as bus:
                self.setup_command(lambda: restore_leader_drag(bus))
            end = time.monotonic() + 3
            while time.monotonic() < end:
                if self.setup_cancelled.is_set():
                    return '恢复主臂拖动已取消，请保持支撑。'
                try:
                    self.leader.vector(leader=True)
                    return '已确认 主臂关节和夹爪控制流恢复。先对齐两臂，再启动跟随。'
                except RuntimeError:
                    time.sleep(.05)
            return '主臂固件查询有回复，但恢复拖动后仍无主臂数据；本次未启动从臂，请保留此状态继续排查。'
        self.operation(op)

    def prepare(self):
        if not self.idle_for_setup():
            return
        if not messagebox.askokcancel('配置主从', '主臂须接 ARM，从臂须接 LubanCat，彼此不能再有 CAN 直连线。\n支撑两臂，确认从臂工作区无碰撞。\n将主臂设置为厂家示教输入臂，从臂为输出臂。\n此设置会改变控制模式；不会自动启动跟随。'):
            return
        def op():
            self.follower.status()
            try:
                status = self.leader.get([0x2A1])[0][0]
            except RuntimeError:
                try:
                    self.leader.vector(leader=True)
                except RuntimeError:
                    query_firmware(self.cfg['leader'])
            else:
                if status[1]:
                    raise RuntimeError('主臂仍在急停/故障，先支撑并解除急停。')
            self.log('operator_requested_roles', leader=self.cfg['leader'], follower=self.cfg['follower'])
            for channel, role in ((self.cfg['follower'], 0xFC), (self.cfg['leader'], 0xFA)):
                with open_bus(channel=channel, interface='socketcan') as bus:
                    self.setup_command(lambda: transmit(bus, 0x470, [role, 0, 0, 0, 0, 0, 0, 0]))
            time.sleep(1)
            try:
                self.leader.vector(leader=True)
                return '已收到 主臂控制帧。对齐两臂姿态（差≤5°），必要时设置夹爪闭合基准，再点“启动跟随”。'
            except RuntimeError:
                return '角色配置已发送，尚未确认主臂控制流。保持支撑，点“恢复主臂拖动”；未恢复前不能启动跟随。'
        self.operation(op)

    def gripper_zero(self):
        if not self.idle_for_setup():
            return
        if not messagebox.askokcancel('软件夹爪基准', '请先用手把 主臂夹爪完全闭合，再点确定。\n仅保存采集软件的闭合偏移，不写入机械臂硬件零点。'):
            return
        try:
            try:
                vector, _ = self.leader.vector(leader=True)
            except RuntimeError:
                vector, _ = self.leader.vector()
            baseline = int(round(vector[6] * 1e6))
            def saved():
                self.cfg['leader_gripper_closed_raw'] = baseline
                self.log('software_gripper_baseline', raw=baseline)
                self.status.set('已保存主夹爪闭合基准，请检查开合预览数值。')
            self._save_settings(dict(self.cfg, leader_gripper_closed_raw=baseline), '夹爪基准保存失败', saved)
        except Exception as e:
            self.status.set(explain(e, self.cfg))

    @staticmethod
    def read_early_home():
        path = ROOT / 'home_plan.json'
        return path.exists() and leader_first(json.loads(path.read_text()))

    def start_motion(self):
        if self.diagnostic_seconds:
            return
        if not self.idle_for_setup(starting=True) or not self.motion_connection_ready():
            self.log('start_refused', reason=self.status.get())
            return
        self.setup_cancelled.clear()
        if any(reader.error for reader in (self.leader, self.follower)):
            self.busy = True
            self.status.set('正在重新检查 CAN 通信；检查通过后按本次请求启动。Esc 可取消。')
            threading.Thread(target=self.recover_can_for_retry, daemon=True).start()
            return
        self.start_controller()

    def motion_connection_ready(self):
        """Never queue an operator's click for a future device generation."""
        from hardware import reader_needs_reopen
        if (not recovery_idle(self) or self.recovery.waiting or not self.cameras_ready
                or (getattr(self.cameras, 'split_preview', False) is True and
                    self.recovery.preview_generation != self.cameras.preview_generation)
                or self.cameras.errors or self.cameras.closed.is_set()
                or any(reader_needs_reopen(r) for r in (self.leader, self.follower))):
            self.status.set('等待设备重连和画面更新，请就绪后重新点击启动。')
            return False
        try:
            self.cameras.require_capture_ready()
            if not self.follower.error:
                self.follower.status_frames()
        except (OSError, RuntimeError) as error:
            self.status.set(explain(error, self.cfg) + ' 就绪后请重新点击启动。')
            return False
        return True

    def recover_can_for_retry(self):
        """An operator retry probes health; receipt of new frames never rearms."""
        error = None
        try:
            with arm_locks(self.cfg):
                settle_leader_bus(self.cfg, lambda: self.setup_cancelled.is_set() or self.closing)
                check_interfaces(self.cfg)
                for attribute in ('leader', 'follower'):
                    if self.setup_cancelled.is_set() or self.closing:
                        raise RuntimeError('已取消 CAN 恢复，未启动跟随')
                    reader = getattr(self, attribute)
                    if not reader.error:
                        continue
                    if not reader.thread.is_alive():
                        raise RuntimeError(reader.channel + ' 正在等待自动重连，请稍后重新点击启动。')
                    sequence = reader.fault_sequence
                    firmware = query_firmware(reader.channel)
                    check_interfaces(self.cfg)
                    if self.setup_cancelled.is_set() or self.closing:
                        raise RuntimeError('已取消 CAN 恢复，未启动跟随')
                    reader.clear_fault_after_probe(sequence)
                    self.log('can_reader_recovered_after_manual_retry', channel=reader.channel,
                             firmware=firmware, fault_sequence=sequence)
        except Exception as caught:
            error = str(caught)

        def complete():
            self.busy = False
            if self.closing or self.setup_cancelled.is_set():
                return
            if error:
                self.log('start_refused', reason=error)
                self.status.set('机械臂检查未通过，未启动：'+explain(error, self.cfg))
                self.show_stop(error)
            elif self.motion_connection_ready():
                self.start_controller()
        if not self.closing:
            try:
                self.window.after(0, complete)
            except RuntimeError:
                pass  # The operator may have closed the preview during a probe.

    def start_controller(self):
        if self.closing or self.setup_cancelled.is_set():
            return
        self.last_ctrl_error = None
        if self.record_phase == '录制失败' and not unregistered(self):
            self._record_notice(None, '未开始记录')
        if self.read_early_home() != self.early_home:
            self.status.set('主臂启动方式已更改，请重新打开程序后再回位。')
            return
        self.log('operator_requested_start_follow', preset=selected_preset(self.cfg))
        try:
            link = get_link()
            resting = self.leader_resting()
            if hasattr(link, 'start_controller'):
                self.control = link.start_controller(self.cfg)
            else:
                self.control = Controller(self.cfg, self.leader, self.follower, self.cameras)
        except Exception as error:
            self.log('follow_start_failed', reason=describe(error), preset=selected_preset(self.cfg))
            self.status.set('未启动：' + explain(error, self.cfg))
            self.show_stop(error)
            return
        self.status.set(('主臂不断电，从当前姿态以 5% 回位：接管时请扶住，动起来后勿拖动。' if resting else
                         '主臂会先复位失力，请托住；随后以 5% 回位，勿拖动。') +
                        '请支撑从臂，确认轨迹后从臂才运动。回位中 Esc 停止双臂。'
                        if self.early_home else '自动准备与双臂回位：先规划从臂回零轨迹并弹窗确认（确认前不使能、不动）。复位时支撑两臂，运动开始后勿拖动；Esc / 红色按钮可停止。'
                        if self.control.home_cfg.get('enabled') else
                        '自动准备与双臂同时回位中：J1=-90°，其余0°。复位时支撑两臂，运动开始后勿拖动；Esc / 红色按钮可停止。')

        self.start_hint = self.status.get()
        self.recovery.restored = False
        self.stop_banner.hide()

    def show_stop(self, error):
        self.stop_banner.show(error, self.leader_resting())
        if not operator_choice(error):
            self.sound('fault')

    def stop_sway(self):
        sway, self.sway = getattr(self, 'sway', None), None
        if sway is not None:
            wired_cameras.preview_listener = None
            sway.close()

    def start_sway(self):
        self.stop_sway()
        wrist = next((c['name'] for c in self.cfg['cameras'] if c.get('role') == 'wrist'), None)
        if (self.diagnostic_seconds or not self.sway_enabled() or wrist is None
                or not bag_sway.MODEL.is_file()):
            return
        try:
            self.sway = bag_sway.SwayMonitor(wrist, self.cfg.get('sway_alert_deg', bag_sway.LIMIT_DEG))
            wired_cameras.preview_listener = self.sway.frame
        except Exception as error:
            self.sway = None
            print('晃动检测未启动：' + describe(error), flush=True)

    def watch_sway(self, vectors):
        sway = getattr(self, 'sway', None)
        if sway is None:
            return
        try:
            control = self.control
            following = bool(control and control.ready and not control.stop.is_set())
            measured = vectors.get(self.cfg['follower'])
            if sway.update(following, None if measured is None else float(measured[6]), self.episode,
                           lamp_state(self) == '录制中'):
                self.sound('sway')
        except Exception as error:
            wired_cameras.preview_listener = self.sway = None
            sway.close()
            print('晃动检测已关闭：' + describe(error), flush=True)

    def annotate_sway(self, ep):
        if getattr(self, 'sway', None) is not None:
            self.sway.annotate(ep)

    def sound_recording(self):
        """Sound on what really happened, not on the key press."""
        phase = lamp_state(self)
        if phase != self.sound_phase:
            if phase == '录制中':
                self.sound('start')
            elif phase == '录制失败':
                self.sound('fault')
            self.sound_phase = phase

    def show_video_notice(self):
        """The board repaired a video: say so once, the recording goes on."""
        ep = self.episode
        notice = getattr(ep, 'video_notice', None)
        if isinstance(notice, str) and notice != getattr(ep, 'video_notice_shown', None):
            ep.video_notice_shown = notice
            self.status.set('录制继续 · ' + explain(notice, self.cfg))

    def _clear_next_recording(self):
        self.saving_episode = None
        self.start_after_save = False

    def start_episode(self):
        if self.closing or self.diagnostic_seconds:
            return
        # Space initiates an asynchronous finish, registration and review.
        # Only that explicit save can hold a single request for the next take.
        ep = self.saving_episode
        if ep is not None and ep is self.episode:
            if (self.control is not ep.controller or not self.control or not self.control.ready
                    or self.control.stop.is_set() or ep.error or ep.discard_requested
                    or self.task.get().strip() != ep.task):
                self._clear_next_recording()
                self.status.set('录制条件已变化，保存完成后请重新按回车。')
            elif not self.start_after_save:
                self.start_after_save = True
                self.status.set('下一条已排队，尚未录制。保存通过后开始，Backspace 取消排队。')
            return
        if self.busy:
            return
        if self.episode and (not self.episode.done.is_set() or self.last_ep is not self.episode):
            if unregistered(self):
                self.status.set('上一条还没有登记成功，请先点“待审”重试，再开始录制。')
            return
        if not self.control or not self.control.ready or self.control.stop.is_set():
            self.status.set('请先启动跟随。回车只负责记录，不启动机械臂。')
            return
        task = self.task.get().strip()
        if not task:
            self.status.set('先填本批任务描述，例如：把瓶子放入盒子。输入后回车离开输入框，再回车开始采集。')
            return
        try:
            require_storage(self.cfg)
            snapshot=self.cameras.capture_snapshot() if callable(getattr(type(self.cameras),'capture_snapshot',None)) else self.cameras.latest()
            require_usb3(snapshot, self.cfg)
        except RuntimeError as error:
            self._record_notice('录制失败', '未开始录制')
            self.status.set(explain(error, self.cfg))
            return
        blocked = base_feed_ui.record_block_reason(self)
        if blocked:
            # Same place and same behaviour as require_storage / require_usb3: this only
            # refuses to start a recording; following and the arms are untouched.
            self._record_notice('录制失败', '未开始录制')
            self.status.set(blocked)
            return
        self.cancel_start = False
        controller = self.control
        self._record_notice('准备录制', '正在分配录制编号…')
        def reserved(idx):
            if (self.cancel_start or controller is not self.control or not controller.ready
                    or controller.stop.is_set() or self.closing):
                self._cancel_reservation(idx, '启动已取消，未开始录制')
                return
            try:
                cfg = self.cfg.copy()
                cfg['mit_assist'] = controller.cfg['mit_assist']
                cfg.update(base_feed_ui.quality_settings(self))
                ep = Episode(cfg, task, self.cameras, controller, episode_id=idx)
            except Exception as error:
                self._cancel_reservation(idx, '未开始录制：' + describe(error), failed=True)
                return
            self.episode = ep
            controller.episode = ep
            if controller.stop.is_set():
                ep.finish('跟随停止，当前条不用于训练')
            self.task_entry.configure(state='disabled')
            self.window.focus_set()
            self.status.set('正在准备录制。Space 保存本条；Backspace 作废本条；Esc 停止保护。')
        self._submit_library('预留', self.library.reserve, reserved)

    def end_episode(self):
        self.cancel_start = True
        if self.episode and not self.episode.stop.is_set() and not self.episode.done.is_set():
            self.episode.finish()
            self.saving_episode = self.episode
            self.start_after_save = False
            if self.control:
                self.control.episode = None
            self._record_notice('保存中', '正在保存…')
            self.status.set('跟随继续。现在按回车可排队录制下一条。')

    def discard_episode(self):
        if self.start_after_save:
            self.start_after_save = False
            self.status.set('已取消下一条排队，当前条继续保存。')
            return
        if self.busy and not (self.io_action and self.io_action[0] == '预留'):
            return
        self.cancel_start = True
        if self.episode and not self.episode.stop.is_set() and not self.episode.done.is_set():
            self.episode.discard()
            if self.control:
                self.control.episode = None
            self._record_notice('正在作废', '正在作废本条…')
            self.status.set('已停止记录，本条不计入保留条数；机械臂继续跟随。')

    def stop_motion(self):
        self._clear_next_recording()
        self.cancel_start = True
        if self.diagnostic_seconds:
            return
        if getattr(self,'switching_transport',False):
            self.setup_cancelled.set()
            self.status.set('正在取消连接切换；机械臂保持未跟随。')
            return
        self.setup_cancelled.set()
        if self.episode and not self.episode.done.is_set():
            self.episode.finish('操作员停止保护')
        if self.control and self.control.thread.is_alive():
            self.control.request_stop()
        # Read after request_stop: only a leader in native drag mode, not being
        # driven, is left alone. While homing, Esc still stops both arms.
        resting = self.leader_resting()
        with self.setup_tx_lock:
            errors = emergency((self.cfg['follower'],) if resting else (self.cfg['leader'], self.cfg['follower']))
        self.status.set(('已请求从臂阻尼急停，主臂保持零重力拖动；重连后不会自动恢复。' if resting else
                         '已请求两臂阻尼急停；重连后不会自动恢复。') + ('发送异常: ' + str(errors) if errors else ''))

    def leader_resting(self):
        return getattr(getattr(self.control, 'link', None), 'leader_resting', False) is True

    def collect_while_idle(self):
        # Reference counting still frees frames and bounded buffers immediately.
        # Defer cyclic GC (observed 12+ ms pauses) until control and writing stop.
        if self.busy or (self.control and self.control.thread.is_alive()) or (self.episode and not self.episode.done.is_set()):
            return
        now = time.monotonic()
        if now-self.last_idle_gc >= 10:
            gc.collect()
            self.last_idle_gc = now

    def _measure_tick(self):
        # Observe Tk itself. Never refresh the control lease from a timer or worker.
        now = time.monotonic()
        if not hasattr(self, '_tick_last'):
            self._tick_start = self._tick_last = now
            self._tick_count = self._tick_peak = self._tick_ready = 0
            return
        gap = now - self._tick_last
        self._tick_last = now
        self._tick_count += 1
        self._tick_ready += int(bool(self.cameras_ready))
        self._tick_peak = max(gap, self._tick_peak)
        if gap < .3 and now - self._tick_start < 60:
            return
        # Only scalar snapshots cross into the existing I/O queue.
        line = ('UI tick mono=%.3f count=%d camera_ready=%d max_gap_ms=%.1f' %
                (now, self._tick_count, self._tick_ready, self._tick_peak * 1000))
        self._tick_start = now
        self._tick_count = self._tick_peak = self._tick_ready = 0
        if not self.jobs.closed:
            self.jobs.pool.submit(print, line, flush=True)

    def tick(self):
        if self.closing:
            return
        # Schedule before a possible review dialog, so nested Tk event loops keep
        # the GUI heartbeat alive while the operator chooses keep/discard.
        self.window.after(100, self.tick)
        self._measure_tick()
        live_archive_ui.tick(self)
        base_feed_ui.tick(self)
        if self.switching_transport or getattr(self, 'switching_views', False) or self.recovery.running:
            action_state.refresh(self)
            return
        self.collect_while_idle()
        link = None
        if hasattr(self, 'network_status'):
            try:
                link = get_link()
                if not link.healthy():raise RuntimeError(link.route_error or link.error or '连接尚未就绪')
                rtt = link.rtts[-1] if link.rtts else 0
                if link.cfg.get('connection_profile') == 'wifi':
                    recent = list(link.rtts)[-200:]
                    peak = max(recent, default=0)
                    hint = '无线抖动较大，建议停稳后切有线' if peak > link.timing['ack_wait'] * 1000 else '断连阻尼急停，重连须手动启动'
                    self.network_status.set('WiFi · 往返 %.1f ms · 近期峰值 %.1f ms · %s' % (rtt, peak, hint))
                else:
                    self.network_status.set('%s %s → %s · 往返 %.1f ms · 断连阻尼急停，重连须手动启动' %
                        (transport_label(link.cfg),link.cfg['local_ip'],link.cfg['peer_ip'],rtt))
            except (OSError,RuntimeError) as error:
                self.network_status.set('%s连接异常：禁止跟随；%s' % (transport_label(self.cfg),error))
        if self.control:
            self.control.ui_heartbeat.value = time.monotonic()
            request = getattr(self.control, 'home_request', None)
            if self.home_dialog is not None and (self.home_dialog.closed or self.home_dialog.request is not request
                                                 or not self.control.thread.is_alive()):
                self.home_dialog.close()
                self.home_dialog = None
            if request is not None and self.home_dialog is None and self.control.thread.is_alive():
                self.home_dialog = HomePlanDialog(self, self.control, request)
            if not self.diagnostic_seconds:
                active = self.control.thread.is_alive()
                self.start_button.configure(text='跟随中' if self.control.ready else ('准备/回位中…' if active else self.start_label))
                self.follow_status.set(('跟随中 · 主臂静止，追到最后位置后保持；在线检查正常'
                                        if self.control.leader_holding else '跟随中 · ARM → %s → LubanCat · 120 Hz' % transport_label(self.cfg))
                                       if self.control.ready else (device_names(self.control.phase, self.cfg) if active else
                                       '已停止：' + explain(self.control.error or '未取得停机原因，请检查日志', self.cfg)))
                if self.control.ready and self.start_hint is not None:
                    # Homing advice must not outlive homing. Keep any newer message.
                    if self.status.get() == self.start_hint:
                        self.status.set('')
                    self.start_hint = None
                if self.control.ready and self.saved_control is not self.control:
                    self.cfg['leader_gripper_closed_raw'] = self.control.initial_gripper_raw
                    self.saved_control = self.control
                    snapshot = self.cfg.copy()
                    self.config_pending = True
                    def saved(_, error):
                        self.config_pending = False
                        if error:
                            self.status.set('配置保存失败，仍使用本次设置：' + describe(error))
                            self.log('config_error', reason=describe(error))
                    self.jobs.submit(lambda: write_config(self.config_path, snapshot), saved)
                    self.log('follow_ready', preset=selected_preset(self.cfg), gripper_closed_raw=self.control.initial_gripper_raw,
                             leader_installation_requested=LEADER_MOUNT_RIGHT,
                             mount_check=getattr(self.control, 'mount_check', None),
                             leader_anchor_source=self.control.leader_anchor_source)
        texts = []
        vectors = {}
        for reader, leader in ((self.leader, True), (self.follower, False)):
            if reader is None:continue
            try:
                q, _, mode = reader.display_vector(prefer_leader=leader)
                grip = q[6] - (self.cfg['leader_gripper_closed_raw'] / 1e6 if leader else 0)
                vectors[reader.channel] = q
                row = '%s %s  J1..6 %s  爪 %.1f mm' % (reader.channel, mode,
                       ' '.join('%6.1f' % v for v in np.degrees(q[:6])), grip * 1000)
                try:
                    stat = reader.get([0x2A1])[0][0]
                    row += '  状态=%d' % stat[1]
                except RuntimeError:
                    pass
                texts.append(device_names(row, self.cfg))
            except Exception as e:
                texts.append(explain(e, self.cfg))
        self.summary.set('\n'.join(texts))
        self.watch_sway(vectors)
        self.arm_view.draw({name: vectors[channel]
                            for name, channel in (('can0', self.cfg['leader']),
                                                  ('can1', self.cfg['follower']))
                            if channel in vectors})
        if self.library:
            try:
                counts = self.library.counts()
                self.pending_count = counts['pending']
                self.sway_readout.today = swing_today(counts)
                if getattr(self,'initial_catalog',False):
                    self.initial_catalog = False
                    if counts['pending'] and not self.episode and not self.busy:
                        self._record_notice('等待审查', '有待审记录，点“待审”可继续核对')
                self.counter.set('今日采集 %d 条（含已归档） | 板上保留 %d 条（合格 %d · 带问题 %d） | 本次 %d 条 | 待审查 %d 条 | 下次编号 %06d' %
                                 (collected_today(counts), counts['accepted'] + counts['retained_issues'], counts['accepted'], counts['retained_issues'],
                                  self.session_saved, counts['pending'], self.library.data['next_id']))
            except OSError:
                self.counter.set('LubanCat 数据目录离线')
        else:
            self.counter.set('LubanCat 数据目录未就绪' if self.transport_failed else '只读试录 · 不计入正式数据集 · 不控制机械臂')
        frames = None
        holding = False
        try:
            frames = self.cameras.previews()
            now = time.monotonic()
            # Never carry an image across a socket replacement. A stream
            # error goes straight to the explicit clear in the handler below.
            same_stream = (self.recovery.stream is self.cameras or self.diagnostic_seconds) and (
                getattr(self.cameras, 'split_preview', False) is not True or
                self.recovery.preview_generation == self.cameras.preview_generation)
            for name, pane in self.camera_panes.items():
                pane.update_preview(frames.get(name), now=now if same_stream else None)
            if len(frames) != len(self.cfg['cameras']):
                missing = [c['name'] for c in self.cfg['cameras'] if c['name'] not in frames]
                holding = (self.cameras_ready or self.preview_held) and all(
                    self.camera_panes[name].shown_frame is not None for name in missing)
                if getattr(self.cameras, 'preview_error', '') and getattr(self.cameras, 'split_preview', False) is True:
                    raise RuntimeError('预览连接中断，正在单独重连画面。录制状态请看指示灯。')
                raise RuntimeError('等待相机预览 ' + '、'.join(missing))
            if not self.diagnostic_seconds and not self.recovery.observe(self.cameras, frames, now):
                raise RuntimeError('正在确认各路相机连续出帧…')
            if not self.cameras_ready and not self.preview_held:
                fmt = 'MJPEG' if self.cfg['cameras'][0].get('pixel_format') == 'MJPG' else 'RGB'
                usb = 'USB 2.0 · 480 Mbps' if self.cfg.get('camera_usb_mbps') == 480 else 'USB 3'
                self.status.set('%d 路相机在线，%d×%d %s / %d FPS。当前要求 %s，红色名称表示连接未达标。' %
                                (len(self.cfg['cameras']), self.cfg['width'], self.cfg['height'], fmt, self.cfg['fps'], usb))
            self.cameras_ready = True
            self.preview_held = False
            if self.diagnostic_seconds and self.episode is None:
                if self.control is None:
                    self.control = PassiveSampler(self.cfg, self.leader, self.follower)
                    self.diagnostic_ready_at = time.monotonic()+2
                    self.status.set('只读试录预热 2 秒；不控制机械臂。')
                elif time.monotonic() >= self.diagnostic_ready_at:
                    if self.control.error:
                        raise RuntimeError('只读试录预热失败: '+self.control.error)
                    self.episode = Episode(self.cfg, 'DIAGNOSTIC_ONLY_NOT_TRAINING', self.cameras, self.control,
                                           diagnostic=True, duration=self.diagnostic_seconds)
                    self.control.episode = self.episode
        except Exception as e:
            self.cameras_ready = False
            self.recovery.observe(self.cameras, None, time.monotonic())
            if frames is None:
                for pane in self.camera_panes.values():
                    pane.update_preview(None)
            self.preview_held = holding
            if not holding:
                self.status.set(explain(e, self.cfg))
        if self.control and self.control.error and self.control.error != self.last_ctrl_error:
            self._clear_next_recording()
            self.last_ctrl_error = self.control.error
            reason = explain(self.control.error, self.cfg)
            self.status.set('跟随停止：' + reason)
            self.follow_status.set('已停止：' + reason)
            self.start_hint = None
            if not self.diagnostic_seconds:
                self.show_stop(self.control.error)
                self.log('follow_stopped', reason=self.control.error, phase=self.control.phase,
                         preset=selected_preset(self.cfg), **getattr(self.control, 'stop_context', {}))
        ep = self.episode
        if ep:
            if not ep.done.is_set():
                phase = episode_phase(ep)
                self.record_status.set(('● 录制中' if phase == '录制中' else phase) +
                                       '  第 %s 条 · %d 帧 · %.1f 秒' %
                                       ('%06d' % ep.episode_id if ep.episode_id is not None else '试录', ep.frames, time.monotonic() - ep.started))
            elif self.last_ep is not ep and not self.io_action and self.pending_error is not ep:
                if self.library:
                    self.record_status.set('正在登记第 %06d 条…' % ep.episode_id)
                    self.annotate_sway(ep)
                    self._submit_library('登记', lambda: self.library.pending(ep),
                                         lambda entry: self._registered(ep, entry))
                else:
                    self.last_ep = ep
                    self.record_status.set('只读试录完成 %d 帧' % ep.frames)
                    self.status.set(ep.path or ep.error or '')
                    self._report_episode(ep)
                    if self.diagnostic_seconds:
                        self.window.after(300, self.close)
        if not self.diagnostic_seconds and self.library is not None:
            self.sound_recording()
            self.show_video_notice()
        if self.control and self.last_ctrl_error and not self.diagnostic_seconds:
            # A later power loss or manual command can change how to hold the leader.
            self.stop_banner.show(self.last_ctrl_error, self.leader_resting(),
                                  self.start_gate.update(self, time.monotonic()), self.recovery.restored)
        if recovery_idle(self):
            self.recovery.poll(self, link, time.monotonic())
        action_state.refresh(self)

    def _report_episode(self, ep):
        self.task_entry.configure(state='normal')
        report = dict(path=ep.path, frames=ep.frames, error=ep.error, quality=ep.quality)
        self.jobs.pool.submit(lambda: print(json.dumps(report, ensure_ascii=False), flush=True))

    def _registered(self, ep, entry):
        self.last_ep = ep
        self.pending_error = None
        if (ep is not self.saving_episode or ep.error or ep.discard_requested
                or entry['status'] != 'pending' or entry.get('quality', {}).get('issues')):
            if self.start_after_save:
                self.status.set('已取消下一条排队，请先核对上一条。')
            self._clear_next_recording()
        self._report_episode(ep)
        if entry['status'] == 'cancelled':
            self._record_notice('录制失败', '未开始录制')
            self.status.set(explain(ep.error, self.cfg))
        elif entry['status'] != 'pending':
            self._record_notice('录制失败', '第 %06d 条文件缺失或未封口，已隔离待核' % entry['id'])
            self.status.set(explain(ep.error, self.cfg) if ep.error else '待核数据不参与训练和自动搬运')
        elif ep.discard_requested:
            self._commit_review(entry, False)
        else:
            self.review(entry)

    def review(self, entry):
        self.busy = True
        try:
            issues = entry.get('quality', {}).get('issues', [])
            keep = True
            if issues:
                self._record_notice('等待审查', '第 %06d 条质量检查有问题，等待选择' % entry['id'])
                # No modal grab: the live window's emergency button stays usable.
                dialog = tk.Toplevel(self.window)
                dialog.title('本条质量报告：保留还是丢弃？')
                dialog.transient(self.window)
                chosen = {'keep': None}
                tk.Label(dialog, text='第 %06d 条，%d 帧\n\n%s\n\n保留：标记问题，默认不导出训练。\n丢弃：移入 discarded 目录。' %
                         (entry['id'], entry.get('frames', 0), '\n'.join(explain(issue, self.cfg) for issue in issues)),
                         wraplength=650, justify='left', font=('Sans', 12), padx=20, pady=20).pack()
                def decide(keep_value):
                    if chosen['keep'] is not None:
                        return 'break'
                    chosen['keep'] = keep_value
                    dialog.destroy()
                    return 'break'
                row = tk.Frame(dialog)
                row.pack(pady=12)
                tk.Button(row, text='Enter 保留并标记问题', command=lambda: decide(True), font=('Sans', 12)).pack(side='left', padx=10)
                tk.Button(row, text='Backspace 删除本条', command=lambda: decide(False), font=('Sans', 12)).pack(side='left', padx=10)
                tk.Button(row, text='停止保护 (Esc)', command=self.stop_motion, bg='#b7293d', fg='white',
                          font=('Sans', 12)).pack(side='left', padx=10)
                dialog.bind('<Return>', lambda e: decide(True))
                dialog.bind('<KP_Enter>', lambda e: decide(True))
                dialog.bind('<BackSpace>', lambda e: decide(False))
                dialog.bind('<Escape>', lambda e: self.stop_motion() or 'break')
                dialog.after_idle(dialog.focus_set)
                self.window.wait_window(dialog)
                self.window.focus_set()
                if self.closing or chosen['keep'] is None:
                    self._record_notice('等待审查', '本条已落盘，暂存待审查；点“待审”可继续')
                    return
                keep = chosen['keep']
            self._commit_review(entry, keep)
        except Exception as e:
            self._record_notice('录制失败', '审查失败')
            self.status.set('审查失败，数据保持待审查：' + describe(e))
        finally:
            if not self.io_action:
                self._clear_next_recording()
                self.busy = False
                self.review_queue.clear()

    def _commit_review(self, entry, keep):
        self._record_notice('保存中' if keep else '正在作废', '正在提交第 %06d 条…' % entry['id'])
        def committed(saved):
            ep = self.saving_episode if self.start_after_save else None
            self._clear_next_recording()
            if keep:
                self.session_saved += 1
                if hasattr(self, 'sway_note'):
                    self.sway_readout.saved(saved)
                    self.sway_note.set(bag_sway.note(saved))
                self.sound('saved')
            self._record_notice(None, ('✓ 已保留' if keep else '已丢弃') + '第 %06d 条 · 回车开始下一条' % saved['id'])
            quality = saved.get('quality', {})
            report = '已丢弃；' if not keep else ('已标记质量问题；' if quality.get('issues') else '质量通过；')
            if keep:
                # Names the camera and the pictures, before the timing figures.
                report += ''.join(explain(line, self.cfg) + '；' for line in quality.get('warnings', [])
                                  if '图像损坏' in line or '已自动恢复' in line)
            for key, label in [('camera_pair_skew_ms', '相机间'), ('image_feedback_skew_ms', '图像与从臂反馈'), ('image_action_skew_ms', '图像与动作')]:
                value = quality.get(key, {}).get('max')
                if value is not None:
                    report += '%s最大时间差 %.1f ms；' % (label, value)
            self.status.set(report + str(self.library.root / saved.get('file', '')))
            if self.review_queue:
                self.review(self.review_queue.pop(0))
            elif ep is not None:
                if (keep and saved['status'] == 'accepted' and not quality.get('issues')
                        and ep is self.episode and ep is self.last_ep and saved['id'] == ep.episode_id
                        and ep.controller is self.control and ep.task == self.task.get().strip()
                        and not self.closing):
                    # Use the normal start path, including all live readiness checks.
                    self.status.set('上一条已保存，正在准备下一条。')
                    self.start_episode()
                else:
                    self.status.set('排队已取消，请检查上一条和录制条件后重新按回车。')
        self._submit_library('审查提交', lambda: self.library.decide(entry, keep), committed)

    def review_pending(self):
        if self.busy or not self.library or (self.episode and not self.episode.done.is_set()):
            return
        self._clear_next_recording()
        if self.pending_error:
            self.pending_error = None   # tick will retry this exact registration
            return
        self.review_queue = list(self.library.pending_entries())
        if self.review_queue:
            self.review(self.review_queue.pop(0))
        else:
            self.status.set('没有待审查的数据')

    def close(self):
        self._clear_next_recording()
        if self.recovery.running:
            self.recovery.close_requested = True
            self.status.set('正在结束设备重连并关闭…')
            return
        if getattr(self, 'switching_views', False):
            self.close_after_views = True
            self.status.set('正在完成相机视角切换后关闭…')
            return
        if getattr(self,'switching_transport',False):
            self.close_after_transport=True;self.setup_cancelled.set()
            self.status.set('正在结束连接切换并关闭…')
            return
        if self.closing:
            return
        self.closing = True
        self.setup_cancelled.set()
        with self.setup_tx_lock:
            pass
        if self.control:
            self.control.close()
        if self.episode and not self.episode.done.is_set():
            self.episode.finish('窗口关闭，记录未正常结束')
            self.episode.thread.join(4)
        # No control thread is active now. Drain once before releasing the mount lock.
        self.jobs.close()
        if self.library:
            try:
                if self.io_action:
                    name, future = self.io_action
                    result = future.result()
                    if name == '预留':
                        self.library.cancel(result, '窗口关闭，取消预留')
                    elif name == '登记' and self.episode.discard_requested and result['status'] == 'pending':
                        self.library.decide(result, False)
                elif self.episode and self.episode.done.is_set() and self.last_ep is not self.episode:
                    self.annotate_sway(self.episode)
                    entry = self.library.pending(self.episode)
                    if self.episode.discard_requested and entry['status'] == 'pending':
                        self.library.decide(entry, False)
            except Exception as error:
                self.log('catalog_error', action='关闭', reason=describe(error))
            finally:
                self.library.close()
        self.stop_sway()
        live_archive_ui.close(self)
        base_feed_ui.close(self)
        if self.cameras:self.cameras.close()
        self.leader.close()
        if self.follower:self.follower.close()
        self.window.destroy()
        if getattr(self, 'gc_was_enabled', False):
            gc.enable()


def configure_ui_subprocesses():
    # CPython 3.10 on the stations can hold the GIL for the entire vfork
    # until exec completes, even when Popen runs on a background thread.
    # Use ordinary fork/exec for reviews and supervisor restarts. Never
    # install a preexec_fn or change watchdog timing or the control worker.
    if sys.platform.startswith('linux') and sys.implementation.name == 'cpython':
        import subprocess
        for flag in ('_USE_VFORK', '_USE_POSIX_SPAWN'):
            if hasattr(subprocess, flag):
                setattr(subprocess, flag, False)


def main():
    if sys.argv[1:2] == ['--control-worker']:
        from motion_process import serve
        serve(*map(int, sys.argv[2:]))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT / 'config.json')
    parser.add_argument('--check', action='store_true', help='read-only CAN + camera check; firmware queries only, no motion')
    parser.add_argument('--diagnostic', type=float, default=0, help='read-only camera recording test, seconds; never training data')
    parser.add_argument('--connection-prepared', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    cfg = json.loads(args.config.read_text())
    if not args.check and not args.diagnostic:
        configure_ui_subprocesses()
        if cfg.get('use_motion_process') is True:
            from wired_client import use_motion_process
            use_motion_process()
        if args.connection_prepared:
            # The picker already selected and mounted this link. Never retry via
            # the legacy fallback chooser after a different link was selected.
            from wired_common import config, assert_wired
            network = config()
            cfg['connection_profile'] = current_profile(network)
            assert_wired(network)
            require_storage(cfg)
            Path(cfg['data_root']).stat()
            get_link().require_ready(4)
        else:
            ensure_startup_connection(cfg)
        from startup_clock import before_preview
        from wired_common import config
        try:
            before_preview(config())
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            print('采集前对时：' + str(error), flush=True)
    try:
        with arm_locks(cfg):
            settle_leader_bus(cfg)      # a past fault must not keep the window from opening
    except (OSError, RuntimeError, can.CanError) as error:
        print('主臂 CAN 恢复：' + str(error), flush=True)
    check_interfaces(cfg)
    if args.check:
        readers = [CanReader(cfg[c]) for c in ('leader', 'follower')]
        cameras = Cameras(cfg)
        try:
            time.sleep(3)
            for r in readers:
                try:
                    q, _ = r.vector(leader=r is readers[0])
                    mode = 'leader' if r is readers[0] else 'follower'
                except FramesUnavailable:
                    if r is not readers[0]:
                        raise
                    try:
                        q, _ = r.vector()
                        mode = 'feedback'
                    except FramesUnavailable:
                        # Native leader firmware is silent at rest. A fresh
                        # version reply proves connectivity without changing
                        # mode, enabling motors, or requesting any motion.
                        with arm_locks(cfg):
                            firmware = query_firmware(r.channel)
                        print(r.channel, '主臂静止；固件在线:', firmware)
                        continue
                print(r.channel, mode, 'rad,m=', q.tolist())
            frames = cameras.latest()
            print('cameras:', {c['name']: {'serial': c['serial'], 'frame': frames[c['name']]['number']}
                               for c in cfg['cameras']})
        finally:
            for r in readers:
                r.close()
            cameras.close()
        return
    App(cfg, args.config, args.diagnostic).window.mainloop()


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        import sys
        print(str(error), file=sys.stderr)
        if '--check' in sys.argv or '--control-worker' in sys.argv:
            sys.exit(1)
        try:
            window = tk.Tk()
            window.withdraw()
            messagebox.showerror('PiPER 采集无法启动', str(error))
            window.destroy()
        except Exception:
            pass
        sys.exit(1)
    finally:
        if '--control-worker' not in sys.argv:
            from wired_client import reset_link
            reset_link()
