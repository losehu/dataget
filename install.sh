#!/usr/bin/env bash
# Only the deployment helper and system package bootstrap need root.
set -euo pipefail
cd -- "$(dirname -- "$(readlink -f -- "$0")")"
unset PYTHONHOME PYTHONPATH
export PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
if [[ ${1:-} == --headless ]]; then
    shift
    # Validate all arguments before bootstrapping. The CLI uses the same
    # ARM sudo prompt for the first dnsmasq-base, ethtool, iputils-ping install.
    exec /usr/bin/python3 -B -m deploy.cli "$@"
fi
offline=()
gui=()
while (($#)); do
    case "$1" in
        --help|-h)
            printf '%s\n' 'PiPER 部署助手 · 在 ARM 主机的桌面终端运行' \
               './install.sh                         联网准备，由 ARM 向 Cat 传包' \
               './install.sh --headless --help         SSH 终端安装三路 DCXIN，无需图形桌面' \
               '  --ethernet enp2s0                    指定 ARM 直连 Cat 的千兆采集网口，支持初装和重装' \
               '  --direct 网口 或 --host 地址         仅设置 USB RNDIS 的管理连接，和 --ethernet 三选一' \
               '  未指定链路时使用 USB 3 RNDIS。网线采集时请用空闲专用网口，保留 Wi-Fi 上网。' \
               '  --direct 网口 --prepare-only         仅用于上述 SSH 初装，先装依赖、驱动和程序，暂不配对' \
               './install.sh --offline-dir /目录       使用已有的 arm/ 和 cat/ 离线包' \
               './install.sh --vendor /目录            额外提供与 Cat 系统匹配的厂商 deb' \
               './install.sh --supplement              仅补齐手柄、实时内核和对时' \
               './install.sh --rebind                  仅重新分配相机' \
               './install.sh --preempt-status          仅读取 ARM 内核抢占状态' \
               './install.sh --discover                仅读取本机以太网、USB 和 CAN 信息' \
               './install.sh --self-test               运行模拟测试，无需连接硬件'
            exit 0 ;;
        --rebind|--supplement) gui+=("$1"); shift ;;
        --preempt-status) exec /usr/bin/python3 -B -c 'import json; from deploy.preempt import verify; print(json.dumps(verify(),ensure_ascii=False,indent=2))' ;;
        --offline-dir)
            dir=$(realpath -e -- "$2")
            offline=(--offline-dir "$dir" --offline)
            gui+=(--offline-dir "$dir")
            shift 2 ;;
        --vendor) gui+=(--vendor "$(realpath -e -- "$2")"); shift 2 ;;
        --discover) exec /usr/bin/python3 -B -m deploy.devices scan ;;
        --self-test) exec python3 -B -m unittest discover -s deploy/tests ;;
        *) echo "未知选项 $1，请使用 --help" >&2; exit 2 ;;
    esac
done
if [[ $(uname -s) != Linux || $(uname -m) != x86_64 ]]; then
    echo '请在安装了 Ubuntu 的 x86_64 ARM 采集主机上运行。' >&2; exit 2
fi
if [[ $EUID == 0 ]]; then
    echo '请使用桌面普通账户运行 ./install.sh，不要在前面加 sudo。' >&2; exit 2
fi
if [[ -z "${DISPLAY:-}" && -z "${WAYLAND_DISPLAY:-}" ]]; then
    echo '请在 ARM 的图形桌面打开终端运行此程序。' >&2; exit 2
fi
python=/usr/bin/python3
if ! "$python" -B -c 'import tkinter, PIL.ImageTk' 2>/dev/null &&
   "$HOME/piper_teleop_cat/.venv-py310/bin/python" -B -c 'import tkinter, PIL.ImageTk' 2>/dev/null; then
    python="$HOME/piper_teleop_cat/.venv-py310/bin/python"
fi
if ! "$python" -B -c 'import tkinter, PIL.ImageTk' 2>/dev/null ||
   ! command -v ssh-keyscan >/dev/null || ! command -v nmcli >/dev/null ||
   [[ ! -x /usr/sbin/dnsmasq ]] || ! command -v ethtool >/dev/null || ! command -v ping >/dev/null; then
    printf '%s\n' '首次运行需安装窗口和网络工具，输入本机 sudo 密码后自动继续。'
    if (( ! ${#offline[@]} )); then
        offline=(--offline-dir /var/cache/piper-bootstrap)
    fi
    sudo /usr/bin/python3 -B -m deploy.deps bootstrap --role arm "${offline[@]}"
fi
exec "$python" -B -m deploy.gui "${gui[@]}"
