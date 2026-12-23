智能回零（planner="standby"）
==============================
进入跟随前，从臂不管在什么姿态（拖在地上、反着压在篮子里、贴着车体）都先规划一条无碰撞路径回待机
[-90,0,0,0,0,0]°，弹窗给操作员确认后再动；规划失败时从臂不启动。
启用 leader_first 后，点击回位并通过准备检查即启动主臂 MOVE J 5%，与从臂规划并行。
确认前请支撑从臂，主臂路径须预先清空。取消、超时或故障会触发双臂停止。
从臂走完轨迹，收到持续 120 ms 的新反馈且各关节误差均在 2.75° 内，才切至 MOVE J 5% 收尾。
切换后 1 秒内允许短暂偏到 3.5°，之后仍以 2.75° 为限；最终须在 0.5° 内稳定 0.5 秒。
收尾段由固件执行，不在预览轨迹内。

文件
  home_worker.py            独立规划和预览进程
  standby_planner.py        规划器（k-DOP 凸包碰撞模型 + 退出接触搜索 + 预计算路网 + RRT + 精细模型终检，最长约 55 秒）
  home_plan.json            "planner": "standby" 用智能回零，"home" 用原 home_planner；"enabled": false 仍是原双臂 MOVE J 5%
  test_standby_offline.py   离线测试（模拟双臂，不发 CAN）：篮子 / 倒地姿态 + 原有拒绝、堵转、Esc、限速检查
  install_standby.sh        在采集机上另装一份 ~/piper_teleop_cat_standby + 桌面图标，不改原开门版

模型（不放仓库，公司 URDF）
  robot_model/x1w_piper_l_delivery_20261217/
    delivery_robot.urdf  meshes/  cad_pose.yaml   ← X1W_地面抓取仿真_20261217.zip
    standby_roadmap.npz                           ← python3 standby_planner.py --build-roadmap（8 核约 12 分钟）

安装到采集机（原开门版、原图标、正在跑的程序都不动）
  bash install_standby.sh --model <x1w_piper_l_delivery_20261217 目录> --test
  以后更新：bash install_standby.sh --model <目录> --update

行为说明
  - 按确认轨迹执行期间，“离待机误差暂时变大”不算停滞（绕出篮子要先远离待机）；碰到东西仍由轨迹跟踪检查在
    120 ms 窗口内停机，轨迹走完后仍保留“5 秒无进展”保护。
  - 离线批量（Ginux，随机 120 个姿态）：贴地 40/40、篮子 36/40、贴障碍 39/40；失败的集中在头部 D435i 支架附近，
    会报“规划失败（机械臂未动）”，人手挪开一点再开始跟随即可。
