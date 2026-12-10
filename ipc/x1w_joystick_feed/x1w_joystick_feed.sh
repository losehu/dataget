#!/usr/bin/env bash
# 工控机 192.168.99.106 上受限 SSH 条目唯一允许执行的命令（只读手柄流）。
#
# ~/.ssh/authorized_keys 里对应的一行（ARM 的 id_x1w_base.pub）：
#   restrict,command="/home/galileo/x1w_joystick_feed.sh" ssh-ed25519 AAAA... arm-x1w-base
# restrict 关掉了转发、X11、agent 和 tty；command= 让这把钥匙只能跑本脚本。
#
# 客户端送来的命令和环境变量一律不信任：SSH_ORIGINAL_COMMAND 不读不执行，
# 频率和 domain 在这里写死（50 Hz / domain 22），不从环境里取。
#
# 本脚本不发布任何话题、不调用任何控制接口、不让机器人动。
set -euo pipefail

# galileo_nav_stack/setup.bash 是这台工控机上唯一确证可用的 ROS 环境入口
# （~/remote_command.py 用的就是它）。它内部引用未定义变量，source 时必须关掉 nounset。
set +u
# shellcheck disable=SC1091
source /home/galileo/galileo_nav_stack/setup.bash
set -u

cd /                       # 不在任何可写目录里跑，避免捡到同名模块
export PYTHONNOUSERSITE=1  # 不加载 ~/.local/lib 里的包
export ROS_DOMAIN_ID=22

exec /usr/bin/python3 -u /home/galileo/x1w_joystick_feed.py \
  --hz 50 --domain 22 --idle-timeout 3 --heartbeat-timeout 20
