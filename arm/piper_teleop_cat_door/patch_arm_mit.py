"""Door copy: follower via JointMitCtrl + pull-back t_ref. Run on arm; touches only ~/piper_teleop_cat_door."""
import json
from pathlib import Path

D = Path('/home/arm/piper_teleop_cat_door')
assert D.resolve() != Path('/home/arm/piper_teleop_cat').resolve()


def sub(name, old, new):
    p = D / name
    text = p.read_text()
    assert text.count(old) == 1, (name, old[:70], text.count(old))
    p.write_text(text.replace(old, new))


sub('control.py', "from hardware import command_joint_pose, startup_joint_target, map_leader_gripper, joint_speed_limits\n",
    "from hardware import command_joint_pose, startup_joint_target, map_leader_gripper, joint_speed_limits\n"
    "from pathlib import Path\n"
    "from mit_assist import MitAssist, MitTelemetry, MIT_MODE_FRAME, read_efforts\n")

sub('control.py', """        joint_speed_limits(cfg)
        self.tracking = TrackingGuard(cfg)
        ctx = mp.get_context('spawn')
""", """        joint_speed_limits(cfg)
        self.tracking = TrackingGuard(cfg)
        mit_cfg = cfg.get('mit_assist') or {}
        self.mit = MitAssist(cfg) if mit_cfg.get('enabled') else None
        self.telemetry = (MitTelemetry(Path(__file__).resolve().parent / 'logs')
                          if mit_cfg.get('telemetry', True) else None)
        ctx = mp.get_context('spawn')
""")

sub('control.py', """                self.ready = True
                self.phase = '跟随已启动 · 回车记录，空格保存，Esc 停止'
                previous = time.monotonic()
                following_since = previous
                deadline = previous
                mode_at = previous
""", """                if (self.mit is not None and isinstance(bus, RemoteBus)
                        and not (get_link().metadata or {}).get('mit_follow')):
                    raise RuntimeError('LubanCat 端 wired_node 还没有 MIT 支持：请先升级 LubanCat，'
                                       '或把 config.json 里 mit_assist.enabled 改成 false')
                if self.mit is not None:
                    self.mit.reset()
                self.ready = True
                self.phase = ('跟随已启动（MIT 助力）· 回车记录，空格保存，Esc 停止' if self.mit is not None
                              else '跟随已启动 · 回车记录，空格保存，Esc 停止')
                previous = time.monotonic()
                following_since = previous
                deadline = previous
                mode_at = previous - 1 if self.mit is not None else previous   # MIT: send MOVE M at once
""")

sub('control.py', """                    if status[0] != 1 or status[2] != 1:
                        raise RuntimeError('can1 模式意外改变')
""", """                    if status[0] != 1 or status[2] not in ((1, 4) if self.mit is not None else (1,)):
                        raise RuntimeError('can1 模式意外改变')
""")

sub('control.py', """                    self.tracking.check(command, state, state_times, now)
                    cycle.mark('tracking_check')
""", """                    self.tracking.check(command, state, state_times, now)
                    cycle.mark('tracking_check')
                    if self.telemetry is not None:
                        self.telemetry.add(now, command, state, read_efforts(self.follower),
                                           self.mit.last['tau'] if self.mit is not None else np.zeros(6),
                                           self.mit is not None)
                        cycle.mark('mit_telemetry')
""")

sub('control.py', """                        mode = bytes([1, 1, 100, 0xAD, 0, 0, 0, 0])
""", """                        mode = MIT_MODE_FRAME[1] if self.mit is not None else bytes([1, 1, 100, 0xAD, 0, 0, 0, 0])
""")

sub('control.py', """                    applied = self.send(command_target, bus, target, self.cfg, follow=True,
                                        refresh_mode=refresh_mode)
""", """                    if self.mit is not None:
                        applied = self.send(self.mit.command, bus, target, state, now, self.cfg,
                                            follow=True, refresh_mode=refresh_mode)
                    else:
                        applied = self.send(command_target, bus, target, self.cfg, follow=True,
                                            refresh_mode=refresh_mode)
""")

sub('control.py', """            self.closed.set()
            self.guard.join(2)
            if timing is not None:
                timing.close(self.error)
""", """            self.closed.set()
            self.guard.join(2)
            if timing is not None:
                timing.close(self.error)
            if self.telemetry is not None:
                self.telemetry.flush(self.error, {'mit_assist': self.cfg.get('mit_assist')})
""")

sub('wired_client.py', "        fields = {'refresh_follow_mode': True} if refresh_mode else {}\n",
    "        fields = {'refresh_follow_mode': refresh_mode} if refresh_mode else {}  # True or 'mit'\n")

sub('teleop.py', "self.window.title('PiPER 遥操采集 · 开门宽松跟随版 · ARM → LubanCat')",
    "self.window.title('PiPER 遥操采集 · 开门 MIT 助力版 · ARM → LubanCat')")

cp = D / 'config.json'
cfg = json.loads(cp.read_text())
cfg['mit_assist'] = {
    "enabled": False,
    "telemetry": True,
    "space": "joint",
    "assist_joints": [1, 1, 1, 1, 1, 1],
    "kp": [100, 100, 100, 30, 30, 30],
    "kd": [3.0, 3.0, 3.0, 1.0, 1.0, 1.0],
    "deadband_deg": [1.5, 1.5, 1.5, 1.5, 1.5, 1.5],
    "gain_nm_per_deg": [0.4, 0.4, 0.4, 0.2, 0.2, 0.2],
    "max_torque_nm": [4.0, 4.0, 4.0, 2.0, 2.0, 2.0],
    "slew_nm_per_s": 15.0,
    "velocity_feedforward": True,
    "velocity_feedforward_max_rad_s": 4.0,
    "cartesian": {"stiffness_n_per_mm": 1.0, "deadband_mm": 5.0, "max_force_n": 20.0},
    "engage_window_s": 0.5,
    "engage_max_error_deg": 4.0,
    "_说明": ("开门 MIT 助力版：跟随时 6 个关节用 JointMitCtrl，pos_ref=原目标，t_ref=拉回力矩。"
             "space=joint：每个关节按自身角度误差拉回；space=cartesian：末端位置误差→力 F→tau=J(q)^T F。"
             "kp/kd 是起始值，须先用 telemetry 标定（analyze_mit_telemetry.py）。保护范围不变（15°/120ms/1s）。"),
}
cp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n')

desk = D / 'Piper-LubanCat-开门版.desktop'
text = desk.read_text()
text = text.replace('Name=Piper采集 → LubanCat（开门·宽松跟随版）', 'Name=Piper采集 → LubanCat（开门·MIT助力版）')
text = text.replace('Comment=与原版相同，只放宽从臂跟随保护：J1-3 25°、J4-6 30°、卡住 3 秒才停；与原版不能同时打开',
                    'Comment=从臂用 JointMitCtrl，偏离时按误差加力矩拉回；保护范围与原版相同；与原版不能同时打开')
desk.write_text(text)
print('arm door copy patched')
