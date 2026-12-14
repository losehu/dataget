#!/bin/bash -p
# 固定受限 SSH 入口。安装时只替换账户的家目录，不使用 SSH_ORIGINAL_COMMAND 或客户端参数。
set -euo pipefail
cd /
account=$(/usr/bin/id -un)
exec /usr/bin/env -i USER="$account" LOGNAME="$account" HOME=/home/galileo PATH=/usr/bin:/bin LANG=C.UTF-8 \
  PYTHONNOUSERSITE=1 /bin/bash --noprofile --norc -ec '
    set +u
    source "$HOME/galileo_nav_stack/setup.bash" >&2
    set -u
    cd /
    export ROS_DOMAIN_ID=22 PYTHONNOUSERSITE=1
    exec /usr/bin/python3 -B -s -u "$HOME/x1w_joystick_feed.py" \
      --hz 50 --domain 22 --idle-timeout 3 --heartbeat-timeout 20
  '
