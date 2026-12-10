X1W 工控机侧：只读手柄流（底盘三轴指令采集的上游）
====================================================

这一半跑在 Galileo 工控机 192.168.99.106（ROS 2 humble + galileo_robot_sdk）上。
它只订阅 /galileo/joystick_data（geometry_msgs/Twist），按 50 Hz 把
**操作员的手柄指令 u = (linear.x, linear.y, angular.z) ∈ [-1,1]** 原样打到 stdout，
由 ARM 的 ~/piper_teleop_cat_door/base_feed.py 通过一条受限 SSH 读走。

不发布任何话题、不调用任何控制接口、不让机器人动；
private 模式下临时拉起的 SDK 副本全程 enable_control=False、RPC 指向本机空端口。

记录的是指令，不是实测速度
--------------------------
u 是归一化摇杆量，不是 m/s，也不是里程计。本体收到的 velocity_commands = F(u)
（死区 → expo → scale → max_velocity → 限加速度/jerk），这一步在机器人本体上做。
工控机侧和 ARM 侧都保留原始手柄量。回放和运动控制不在本程序的功能范围内。
这条链路上没有任何实测底盘速度，数据集里也不会出现。

安装路径（都在工控机上，用户 galileo）
--------------------------------------
  ipc/x1w_joystick_feed/x1w_joystick_feed.py  →  /home/galileo/x1w_joystick_feed.py   (chmod 755)
  ipc/x1w_joystick_feed/x1w_joystick_feed.sh  →  /home/galileo/x1w_joystick_feed.sh   (chmod 755)

x1w_joystick_feed.sh 固定 50 Hz / domain 22，只 source 这台机器上确证可用的
/home/galileo/galileo_nav_stack/setup.bash（source 时临时关掉 nounset），然后 cd / 并
PYTHONNOUSERSITE=1；客户端送来的命令和环境变量一律不采纳。

domain：existing 模式读现场的 domain 22；22 上没有发布者时才回退到 private 模式，
自己拉一个只读 SDK，domain 在 80..99 里挑一个空的（ROS_LOCALHOST_ONLY=1，
启动前仍检查该 domain 上没有别的节点，有就换一个）。

链路（现场已跑通，2026-12-10）
------------------------------
  ARM  --USB RNDIS-->  LubanCat          --eth0-->      工控机
  piperusb0            usb0 192.168.56.1                192.168.99.106
  192.168.56.100       eth0 192.168.99.238

ARM 的 base_velocity.json 里 enabled=true，source_command 为
  /usr/bin/ssh -F /home/arm/.ssh/config-x1w-base -T x1w-ipc-feed
~/.ssh/config-x1w-base 里 x1w-ipc-feed 用显式 ProxyCommand 经 x1w-cat-jump 中转，
并带 -i ~/.ssh/id_x1w_base 和 IdentitiesOnly=yes —— 不要用 -J：ProxyJump 的子 ssh
不继承命令行 -i，会退回默认密钥。（-F 指定的配置文件本身是会传给跳板子进程的。）

两跳的受限 authorized_keys 条目
-------------------------------
LubanCat /home/cat/.ssh/authorized_keys（一行，ARM 的 id_x1w_base.pub）：

  from="192.168.56.100",restrict,command="/usr/bin/nc -4 -s 192.168.99.238 -w 20 192.168.99.106 22" ssh-ed25519 AAAA...

  这把钥匙在 Cat 上只能做一件事：把连接转给工控机的 22 端口。用 nc 而不是端口转发，
  因为 restrict 已经把转发关了。-s 绑定 eth0 的地址，-w 20 保证断流后不留进程。

工控机 /home/galileo/.ssh/authorized_keys（一行，同一把 ARM 公钥）：

  restrict,command="/home/galileo/x1w_joystick_feed.sh" ssh-ed25519 AAAA...

  restrict = 关掉端口转发、X11、agent、tty；command= = 这把钥匙只能跑这一个只读程序。

两条都禁用通用 shell 和端口转发：这把钥匙拿不到 Cat 或工控机的交互登录。

每一行包含 ipc_mono,x,y,yaw，只在收到新手柄消息时输出。ARM 会向数据源的标准输入
发送心跳（base_velocity.json 的 heartbeat_s，现为 2 秒）；本包的工控机脚本在心跳
超时或读到 EOF 时退出，不留孤儿进程。

验证
----
  # 工控机上（需要 ROS，不需要 ARM）：和 ~/remote_command.py 用的是同一个环境入口
  set +u; source /home/galileo/galileo_nav_stack/setup.bash; set -u
  python3 ~/x1w_joystick_feed.py --hz 50 --heartbeat-timeout 0 --seconds 5

  # 任意机器，不需要 ROS：输出格式与取样网格
  python3 ipc/x1w_joystick_feed/x1w_joystick_feed.py --selftest

  # 任意机器，不需要 ROS：工控机输出 ↔ ARM 读取器的格式契约（离线样本）
  python3 ipc/x1w_joystick_feed/test_joystick_feed_offline.py

  # 在现有网络上确认数据源之后，用临时配置在 ARM 上验证。为测试单独设置
  # enabled、source_command、shm_path 和 status_path，避免影响正在使用的采集目录。
  python3 ~/piper_teleop_cat_door/base_feed.py --settings /path/to/test-settings.json --duration 10

退出码（ARM 侧会把它写进 status.json 的 error 里）
  0   正常结束（--seconds 到了，或收到停止信号）
  4   一直没有数据 / 超过 --idle-timeout 没有新消息 —— 静默**不会**被当成"手柄回中"输出零
  42  domain 里没有发布者，且 --mode 不是 auto

本目录文件
----------
  x1w_joystick_feed.py            工控机上的只读手柄流（装到 /home/galileo/，755）
  x1w_joystick_feed.sh            受限 SSH 的强制命令包装（装到 /home/galileo/，755）
  arm-ssh-config-x1w-base.example 现场 ARM 上 ~/.ssh/config-x1w-base 的原样副本
                                  （只有主机名和路径，不含任何密钥；私钥 id_x1w_base 不入库）
  test_joystick_feed_offline.py   工控机输出 ↔ ARM 读取器的格式契约测试（不需要 ROS）
