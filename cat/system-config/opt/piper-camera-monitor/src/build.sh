#!/bin/sh
# 在 LubanCat 本机编译诊断监控用的三个小工具，产出放回上一级目录（/opt/piper-camera-monitor/）。
#
#   sudo sh /opt/piper-camera-monitor/src/build.sh
#
# 只用内核头和 libc，没有第三方依赖。Ubuntu 22.04 自带的 gcc 即可：
#   sudo apt install build-essential
#
# 产物（monitor.py / uvc_worker.py 按这些文件名调用，不要改名）：
#   usb_status        monitor.py 用：读 usbfs 的 URB 队列与端点状态
#   uvc-work          uvc_worker.py 用：直接从 usbfs 收 UVC 流，测 URB 回收延迟
#   bulk_queue_probe  手动排查用：探 bulk 端点排队深度
set -e
cd "$(dirname "$0")"
out=..
for name in usb_status uvc_work bulk_queue_probe; do
    case $name in
        uvc_work) target=uvc-work ;;   # 调用方用的是带连字符的名字
        *)        target=$name ;;
    esac
    echo "cc -O2 $name.c -> $out/$target"
    cc -O2 -Wall -o "$out/$target" "$name.c"
done
echo "done"
