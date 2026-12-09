开门 MIT 助力版（ARM ~/piper_teleop_cat_door）— 2026-12-08
==========================================================
目的：开门时门的阻尼大，原版位置模式下从臂跟不上主臂，触发偏离保护。
这一版把从臂改成 PiPER JointMitCtrl，偏离时在软件上加力矩把关节拉回目标。
原版 ~/piper_teleop_cat 不动；保护范围与原版完全相同（15° / 120 ms，持续落后 1 s）。

启动
  桌面「Piper采集 → LubanCat（开门·MIT助力版）」 = start.sh
    与原版共用 /home/arm/piper_teleop_cat/.app.lock，两版不能同时打开；
    共用原版的 venv、link.key、network.json（wired_common/transport_profiles 的 ROOT 指向原版目录）。
  桌面「MIT 在线调参（开门版）」 = mit_tuner.py
    拖滑块改各关节 kp / kd / 拉回增益 / 拉回上限；正在跟随时 0.2 s 内生效（kp/kd 0.3 s 平滑过渡），
    只改文件、不发 CAN。窗口标题显示控制程序的生效确认（logs/mit_live_ack.json）。

协议（从臂固件 Piper_L_MC30AHS-V1.9，= piper_sdk V3）
  模式帧 0x151 = [1, 6, 0, 0xAD, 0, 0, 0, 0]   CAN 控制、MOVE M(0x06)、MIT
  0x15A-0x15F JointMitCtrl：pos 16 bit ±12.5 rad，vel 12 bit ±45 rad/s，kp 12 bit 0-500，
               kd 12 bit ±5，t_ref 12 bit ±16 Nm，无 CRC（与 piper_sdk V3 逐字节一致，见 test_mit_offline.py）
  驱动器执行 τ = kp·(pos_ref − q) + kd·(vel_ref − dq) + t_ref
  反馈 0x251-0x256 电流(mA) → 力矩：J1-J3 ×1.18125/1000，J4-J6 ×0.95844/1000 N·m

控制律（mit_assist.py）
  pos_ref = 原程序本来要发的目标（采集数据里的 action 不变）
  vel_ref = 目标速度前馈，一阶低通 velocity_filter_s，限幅 velocity_feedforward_max_rad_s
  t_ref   = 拉回力矩，只在偏离超过 deadband 后出现，斜率限制 slew_nm_per_s：
    space=joint     : t_j = sign(e_j)·min(gain_j·(|e_j| − deadband_j), max_torque_j)    e = 目标 − 实际
    space=cartesian : F 指向目标末端位置，τ = Jv(q)ᵀ·F（FK 与 piper_sdk CalFK 一致）——不直接给 J4/J5 加固定值
  安全：MIT 接管后 0.5 s 内任一关节偏离增长 > 4° → 停止；
        力矩 0.3 s 峰峰值 > (8,8,8,3,3,3) N·m 且来回翻转 ≥ 4 次（嗡嗡振荡）→ 停止；
        LubanCat 端白名单再检查一次：kp ≤ 300，0 ≤ kd ≤ 5，|t_ref| ≤ 8 N·m，|pos| ≤ 2π，6 关节帧必须整批。

参数文件
  mit_assist_filtered.json  当前使用（存在时优先；每次开始跟随重新读取，跟随中改动 0.2 s 生效）
  mit_assist.json           旧版本，仅在上面的文件不存在时使用
  config.json 里的 mit_assist 不用：采集程序开始跟随时会重写 config.json。

当前参数（2026-12-08 15:41 用户确认“现在的很好”）
             J1    J2    J3    J4    J5    J6
  kp         4     4.5   5     16    16    12      J1-J3 驱动端约为标称值 30 倍刚，kp<3 会下沉；60 会 10 Hz 嗡嗡
  kd         0.35  0.35  0.35  0.4   0.4   0.25    太低 → 快速跟随晃；太高（配合噪声 vel_ref）→ 抖
  拉回增益   0.5   0.5   0.5   0.3   0.3   0.3     N·m/°，死区 1°
  拉回上限   6     6     6     4     4     4       N·m
  velocity_filter_s 0.02   位置平滑 position_filter_s 0（全关）

调参记录（都来自 logs/mit_telemetry_*.npz 与 logs/mit_gain_changes.jsonl）
  14:04  kp 60 / kd 2.5：J1-J3 10 Hz 振荡（嗡嗡），加振荡自动停。
  14:40  kp 4/16、kd 0.15-0.25：平稳但快速跟随晃（阻尼不够）。
  14:54  加 40 ms vel_ref 低通（120 Hz 差分噪声 0.17-0.45 rad/s），kd 回到 0.35/0.4/0.25 → 不晃。
  15:09  腕部目标加 30 ms 位置低通 + kd 0.5：腕部延迟 18-24 → 30 ms，用户觉得“滞后严重”，已撤回。
  15:31  “小超调”：历史对比显示超调从加 40 ms 低通后变大（低通让 vel_ref 在主臂停下后继续推约 40 ms）。
         低通改 0.02 s，kp/kd 不变。停住时超调均值 J1 1.54→0.67°，J3 1.73→1.27°，J5 0.86→0.55°，
         J4/J6 略降（0.91→0.80°，0.68→0.54°），延迟不变。用户确认“现在的很好”。

文件
  mit_assist.py              V3 编码/解码、拉回律、FK/雅可比、遥测、振荡保护、在线调参监视
  mit_tuner.py               在线调参窗口
  control.py                 原版控制循环 + MIT 接入（发送、在线调参、遥测、振荡保护）
  analyze_mit_telemetry.py   分析遥测：停止时力矩、固件等效刚度
  test_mit_offline.py        离线测试（不发 CAN）：与 piper_sdk V3 字节一致、桥接白名单、滤波
  patch_bridge_mit.py        LubanCat wired_node / wired_common 增量补丁（已部署，结果在 cat/piper_wired_node/）
  patch_arm_mit.py, fix_v3.py  当时从原版生成本目录、V2→V3 协议修正用的补丁脚本，留作记录

LubanCat 部署（已完成，cat/piper_wired_node/wired_node.py、wired_common.py 即当前运行版本）
  原程序发的帧行为不变；只是另外接受 MIT 模式帧/MIT 整批帧，转发 0x251-0x256，HELLO 带 mit_follow=True。
  更新：停止跟随 → 拷入两个文件 → sudo systemctl restart piper-cat-node。

回零规划（2026-12-08 加，home_plan.json；enabled=false 即恢复原来的双臂 MOVE J 5%）
  流程：点“回位并启动跟随” → 读从臂当前角度 → 按 robot_model/（X1W 楔形板 URDF）规划回零
        （J1=-90°，其余 0°）→ 弹窗显示三视图 + 动画 → 人工点“确认，执行回零”后才复位、使能、运动。
        确认前不发任何 CAN 指令；取消、超过 180 s 未确认、按 Esc 都不动。
  规则：碰撞检查覆盖地面、车体全部碰撞体、机械臂自碰（腕部/夹爪/腕部相机 vs 底座/大臂），
        与车体/自身安全距离 margin_m 2 cm，离地 ground_margin_m 3 cm；
        “不往下探”：整条轨迹上手臂最低点不低于 min(起点最低点, 地面 + 15 cm)，抬起后也不再下沉；
        先试关节直线，不行再试“先收臂 / 先转腕”等两段式，还不行用 RRT 自动搜索；结果再以 0.25° 步长复检。
  执行：从臂用跟随模式 (0x151 [1,1,100,0xAD]) 流式发送轨迹点，关节最高 20°/s，加速度 40°/s²；
        跟踪偏离 > 8°（max_tracking_error_deg）立即阻尼停止，碰到东西时会这样停。
        主臂仍用 MOVE J，速度 leader_speed_pct = 15%（原来 5%），不做碰撞检查。
        复位后从臂若比规划起点偏了 > 2°，重新规划并再次弹窗确认。
  效果：今天 13 次真实“趴地”停止姿态全部规划成功（关节直线，约 9 s；原来约 19 s），
        离地距离全程只增不减。随机姿态 98% 可规划；剩下的（从臂在侧面/后方贴着车体）会提示先手动抬起。
  记录：logs/home_plans.jsonl（起点、路径、是否确认）、logs/home_plans/plan_*.png。
  文件：home_planner.py   纯 numpy：URDF 解析、FK、碰撞、规划、绘图
        home_dialog.py    确认窗口
        test_home_offline.py  用模拟机械臂跑真实 home_arms：确认前不发帧、取消不动、卡住即停、速度 ≤ 20°/s
  注意：URDF 中腿的姿态取自 cad_pose.yaml；实际车高/腿姿态不同时地面位置会有偏差，“不低于起点”规则仍然兜底。
