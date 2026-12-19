#!/usr/bin/env bash
# 安装「Piper-LubanCat 开门版（智能回零）」：从机器上在用的 ~/piper_teleop_cat_door 复制出一个新程序
# ~/piper_teleop_cat_standby，回零规划用 standby_planner（任意姿态无碰撞回待机）。
# 原程序目录、原桌面图标、正在运行的采集程序都不会被修改。
#
# 在仓库的 arm/piper_teleop_cat_door 目录（或拷到机器上的这个目录）里运行：
#   bash install_standby.sh --model DIR            # 首次安装；DIR = x1w_piper_l_delivery_20261217 模型目录
#   bash install_standby.sh --model DIR --update   # 已安装：只更新规划器/模型/路网/测试（保留副本的配置和日志）
#   加 --test 安装后跑离线模拟测试（不发 CAN、机械臂不动，约 2-4 分钟，占一个 CPU 核）
# 模型目录（公司 URDF + meshes + standby_roadmap.npz）不放仓库；不给 --model 时依次找
#   本目录/robot_model/<MODEL>、$SRC/robot_model/<MODEL>。
set -euo pipefail
KIT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
SRC=${SRC:-$HOME/piper_teleop_cat_door}
DST=${DST:-$HOME/piper_teleop_cat_standby}
MODEL=x1w_piper_l_delivery_20261217
UPDATE=0; TEST=0; MODEL_SRC=""
while (($#)); do
  case $1 in
    --update) UPDATE=1;;
    --test) TEST=1;;
    --model) shift; MODEL_SRC=${1:-};;
    *) echo "未知参数 $1"; exit 2;;
  esac
  shift
done
die() { echo "错误：$*" >&2; exit 1; }

[[ -f $SRC/control.py && -f $SRC/start.sh ]] || die "找不到原开门版 $SRC"
for f in standby_planner.py test_standby_offline.py home_plan.json; do
  [[ -f $KIT/$f ]] || die "$KIT 缺少 $f"
done
if [[ -z $MODEL_SRC ]]; then
  for d in "$KIT/robot_model/$MODEL" "$SRC/robot_model/$MODEL"; do
    [[ -f $d/delivery_robot.urdf ]] && { MODEL_SRC=$d; break; }
  done
fi
[[ -n $MODEL_SRC && -f $MODEL_SRC/delivery_robot.urdf ]] || die "找不到模型目录（用 --model 指定 $MODEL 目录）"
MODEL_SRC=$(cd -- "$MODEL_SRC" && pwd)
[[ -f $MODEL_SRC/standby_roadmap.npz ]] || echo "注意：$MODEL_SRC 里没有 standby_roadmap.npz，规划会慢很多；可用 python3 standby_planner.py --build-roadmap 生成（8 核约 12 分钟）"

if [[ $UPDATE == 0 ]]; then
  [[ -e $DST ]] && die "$DST 已存在。更新请用 --update；要重装请先手动改名备份它"
  mkdir -p "$DST"
  # 复制原程序（不含日志 / 备份 / 缓存 / 录制数据）
  tar -C "$SRC" --exclude=./logs --exclude='./*.bak*' --exclude='./backup*' --exclude='./backups' \
      --exclude='__pycache__' --exclude='./.venv*' -cf - . | tar -C "$DST" -xf -
  mkdir -p "$DST/logs"
  # 副本自己的 home_plan.json：沿用原程序的参数，只打开 enabled、选智能回零、放宽超时
  python3 - "$DST/home_plan.json" "$KIT/home_plan.json" <<'EOF'
import json, sys
dst, kit = sys.argv[1], sys.argv[2]
new = json.load(open(kit))
try:
    cur = json.load(open(dst))
except FileNotFoundError:
    cur = {}
cur.update(enabled=True, planner='standby',
           planning_timeout_s=max(float(cur.get('planning_timeout_s', 0)), float(new['planning_timeout_s'])),
           _说明=new['_说明'])
for k, v in new.items():
    cur.setdefault(k, v)
json.dump(cur, open(dst, 'w'), ensure_ascii=False, indent=2)
open(dst, 'a').write('\n')
EOF
fi
[[ -f $DST/control.py ]] || die "$DST 不存在，请先不带 --update 安装"

# 机器上的开门版如果还是没有 planner 开关的旧 control.py，就在副本里补两处（新版已自带，不改）
python3 - "$DST/control.py" <<'EOF' || { [[ $UPDATE == 0 ]] && rm -rf "$DST"; die "副本 control.py 版本不符，已撤销"; }
import os, sys
p = sys.argv[1]
s = open(p, encoding='utf-8').read()
if "hc['planner'] == 'standby'" in s:
    sys.exit(0)                                   # 已是带 planner 开关的新版
imp_old = '                    from home_planner import HomePlanner, dialog_prims, render_png\n'
imp_new = '                    from standby_planner import HomePlanner, dialog_prims, render_png\n'
mark = '# standby: planned path in progress counts as progress'
prog_old = ("                if arm.error < arm.best_error-.1:\n"
            "                    arm.best_error, arm.last_progress = arm.error, now\n")
prog_new = prog_old + ("                if (arm.plan is not None and arm.motion_at is not None\n"
                       "                        and now-arm.motion_at <= arm.plan.duration+1.0):  " + mark + "\n"
                       "                    arm.last_progress = now\n")
if imp_new not in s:
    if s.count(imp_old) != 1:
        sys.exit('home_planner import 出现 %d 次' % s.count(imp_old))
    s = s.replace(imp_old, imp_new)
if mark not in s:
    if s.count(prog_old) != 1:
        sys.exit('回位进度判定出现 %d 次' % s.count(prog_old))
    s = s.replace(prog_old, prog_new)
open(p + '.new', 'w', encoding='utf-8').write(s)
os.replace(p + '.new', p)
print('旧版 control.py：已在副本里换成 standby_planner 并修正回位进度判定')
EOF

install -m 644 "$KIT/standby_planner.py" "$KIT/test_standby_offline.py" "$DST/"
mkdir -p "$DST/robot_model"
if [[ $MODEL_SRC != "$DST/robot_model/$MODEL" ]]; then
  rm -rf "$DST/robot_model/$MODEL.new"
  cp -a "$MODEL_SRC" "$DST/robot_model/$MODEL.new"
  rm -rf "$DST/robot_model/$MODEL"
  mv "$DST/robot_model/$MODEL.new" "$DST/robot_model/$MODEL"
fi
chmod +x "$DST/start.sh"

# 桌面图标：以原开门版的图标为模板，另存一个（原图标不动）
DESK=""
for d in "$HOME/桌面" "$HOME/Desktop"; do [[ -d $d ]] && { DESK=$d; break; }; done
if [[ -n $DESK && $UPDATE == 0 ]]; then
  tpl=$(grep -l "piper_teleop_cat_door/start.sh" "$DESK"/*.desktop 2>/dev/null | head -1 || true)
  [[ -n $tpl ]] || tpl=$(ls "$SRC"/Piper-LubanCat-*.desktop 2>/dev/null | head -1 || true)
  out="$DESK/Piper-LubanCat-开门版（智能回零）.desktop"
  if [[ -n $tpl && ! -e $out ]]; then
    sed -e "s#piper_teleop_cat_door#piper_teleop_cat_standby#g" \
        -e "s#^Name=.*#Name=Piper采集 → LubanCat（开门版·智能回零）#" \
        -e "s#^Comment=.*#Comment=进入跟随前从臂从任意姿态自动规划无碰撞路径回待机（弹窗确认）；与原版不能同时打开#" \
        "$tpl" > "$out"
    chmod +x "$out"
    command -v gio >/dev/null && gio set "$out" metadata::trusted true 2>/dev/null || true
    echo "桌面图标：$out"
  fi
fi

echo "已安装：$DST"
echo "  规划器 standby_planner.py  模型+路网 robot_model/$MODEL  配置 home_plan.json（$(python3 -c "import json;d=json.load(open('$DST/home_plan.json'));print('enabled=%s planner=%s' % (d['enabled'], d.get('planner')))")）"
echo "  原程序 $SRC 未修改"

if [[ $TEST == 1 ]]; then
  py=$(sed -n 's/^python="\(.*\)"$/\1/p' "$DST/start.sh" | head -1)
  [[ -x ${py:-} ]] || py=python3
  echo "离线模拟测试（$py，不发 CAN）…"
  cd "$DST" && OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 nice -n 10 "$py" -u test_standby_offline.py
fi
