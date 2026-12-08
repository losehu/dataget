#!/usr/bin/env bash
set -euo pipefail
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
mkdir -p logs
exec 9>/home/arm/piper_teleop_cat/.app.lock  # shared with original app
if ! flock -n 9; then
  command -v zenity >/dev/null && zenity --info --text='数据采集程序（原版或开门版）已经打开，请先关闭。' || true
  exit 1
fi
python="/home/arm/piper_teleop_cat/.venv-py310/bin/python"
[[ -x $python ]] || python=/home/arm/piper_teleop/.venv-py310/bin/python
exec "$python" -u teleop.py "$@" >> logs/ui.log 2>&1
