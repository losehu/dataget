X1W 工控机侧：只读手柄流（底盘三轴指令采集的上游）
====================================================

这一半跑在 Galileo 工控机 192.168.99.106（ROS 2 Humble，原版 SDK 或 JLL Pro 驱动）上。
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

通过 ARM 部署助手配对
-----------------------
在 ARM 桌面上运行仓库根目录的 ./install.sh，按 deploy/README.md 配置 X1W。
工控机登录使用运行 Galileo 的普通账户，不需要 root 或 sudo。下文以 galileo 为例，
助手会使用系统登记的实际家目录。首次配对时要通过 Cat 的独立有线网口到达工控机，
并核对工控机 SSH 主机指纹。既有手柄源可保留原配置。

工控机前提
----------
  * SSH 可以用该普通账户登录。
  * JLL Pro 使用 /opt/ros/humble/setup.bash 和 ~/jll_pro/code/nav/install/setup.bash，
    需要 galileo_robot_driver、rmw_zenoh_cpp 和正在发布手柄话题的厂商服务。

原版环境另需以下依赖。两套环境同时存在时优先使用原版。
  * ~/galileo_nav_stack/setup.bash 可加载厂商 ROS 2 Humble 环境。
  * /usr/bin/python3 在上述环境下可导入 rclpy、geometry_msgs、ament_index_python、PyYAML。
  * ros2、rmw_zenoh_cpp、rmw_fastrtps_cpp 及 galileo_robot_sdk 均可用。
  * 厂商 SDK 启动文件和配置完整。配置位于
    ~/galileo_nav_stack/install/galileo_robot_sdk/share/galileo_robot_sdk/config/galileo_robot.yaml。
    当前只读备用源要求遥测端点 192.168.99.105:7450，且通道和 RPC 后端分别为 zenoh、zmq。

若环境检查失败，先核对是否使用了实际的 Galileo 账户。缺少 ROS 2 或 SDK 时，
请通过对应 X1W 版本的厂商镜像或工具恢复 Galileo 导航栈及工作空间，再重新检查。
安装器不会重装工控机系统、修改厂商配置、启动控制接口或更改原有服务。

安装文件与回退
--------------
deploy/joystick_ipc.py 在工控机用户目录内安装以下内容。

  ~/x1w_joystick_feed.py    只读订阅与 CSV 输出，权限 755
  ~/x1w_joystick_feed.sh    受限 SSH 强制命令，权限 755
  ~/.ssh/authorized_keys   仅添加或更新手柄专用授权，权限 600

助手在写入前检查依赖，将原文件和权限备份到 ~/.piper-joystick-deploy/<批次>.json。
写入中断时尝试自动恢复。主动回退需保留 Cat 到工控机的管理通道，并使用原工控机账户。
回退读取本机备份，独立于 ROS、SDK 和新装的手柄 SSH 密钥。如果文件已被其他程序更改，
回退会停下并报告冲突文件。请先核对最新内容，避免覆盖其他授权。

链路与访问范围
--------------
以下为原设备的地址示例，请以部署时选定的设备为准。

  ARM  --USB RNDIS-->  LubanCat          --eth0-->      工控机
  piperusb0            usb0 192.168.56.1                192.168.99.106
  192.168.56.100       eth0 192.168.99.238

新配对在 ARM 的 ~/.config/piper-x1w/ 生成两把独立专用密钥，私钥仅保存在 ARM。
采集程序的 base_velocity.json 使用下面的 SSH 命令。路径随实际登录账户变化。

  /usr/bin/ssh -F /home/arm/.config/piper-x1w/ssh_config -T x1w-ipc-feed

Cat 上的 relay 公钥只允许指定 ARM 地址通过固定 nc 命令连接工控机 SSH 端口。
工控机上的 feed 公钥只允许指定 Cat 有线地址调用手柄流，例如以下受限授权。

  from="192.168.99.238",restrict,command="/home/galileo/x1w_joystick_feed.sh" ssh-ed25519 AAAA... piper-x1w-joystick-192.168.99.238

两跳均禁用通用 shell、端口转发、X11、agent 和 tty。工控机脚本清空客户端环境，
忽略发送来的命令和参数，固定 50 Hz。首次检查和安装只核对环境及文件。
ARM 验证或采集时才建立只读流。JLL Pro 固定订阅 domain 0 的已有发布者，
断流时不启动 SDK。原版优先订阅 domain 22 的现有发布者。
若 22 上没有发布者，原有 auto 模式会选择一个未占用的 80..99 本机 domain，
使用临时配置启动只读 SDK。该副本只读遥测，控制相关选项均关闭，退出后清理。
SDK 1.0.17 的只读副本约 31 秒后才开始发布，脚本最多等 50 秒，Cat 最多等 65 秒，
期间显示「工控机手柄源未连接」属正常。副本使用临时家目录，但仍读取原账户的
~/.galileo_hardware.yaml 识别硬件型号。

每一行包含 ipc_mono,x,y,yaw，只在收到新手柄消息时输出。ARM 会向数据源的标准输入
发送心跳（base_velocity.json 的 heartbeat_s，现为 2 秒）；本包的工控机脚本在心跳
超时或读到 EOF 时退出，不留孤儿进程。

验证
----
  # 工控机上只检查依赖，成功时输出 x1w-joystick-env-ok，不启动 ROS 节点
  source ~/galileo_nav_stack/setup.bash
  /usr/bin/python3 -B -s ~/x1w_joystick_feed.py --check

  # 只读订阅现有发布者，收到第一条后运行五秒
  /usr/bin/python3 -B -s ~/x1w_joystick_feed.py --mode existing --hz 50 --heartbeat-timeout 0 --seconds 5

  # 完整仓库根目录中运行安装和回退的模拟测试
  python3 -B -m unittest deploy.tests.test_joystick_ipc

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
  arm-ssh-config-x1w-base.example 旧版共用一把密钥的示例，供维护既有配置时参考
                                  （只有主机名和路径，不含任何密钥；私钥 id_x1w_base 不入库）
  test_joystick_feed_offline.py   工控机输出 ↔ ARM 读取器的格式契约测试（不需要 ROS）
