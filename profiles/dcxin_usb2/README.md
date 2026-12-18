# DCXIN 三路 USB 2.0 配置

适用于所有使用 GL3523 四口集线器（05e3:0626 / 05e3:0610）和 DCXIN 相机（1bcf:2d50）的已配对设备，目标为三路 1280×720 MJPEG、30 fps。脚本运行在各自的 RK3588（Cat）上，不区分机器，也没有 profile：相机端口直接从本机 `/home/cat/piper_wired_node/config.json` 读取。

| 设备 | USB 3 集线器 | USB 2 集线器 | 相机端口 | USB-CAN | 配对方式 |
|---|---|---|---|---|---|
| arm | `8-1` | `7-1` | `7-1.1/2/4` | `7-1.3` | 内核端口 `peer` 链接 |
| duyidong | `8-1` | `7-1` | `7-1.2/3/4` | `7-1.1` | 内核端口 `peer` 链接 |
| Ghn | `6-1` | `1-1` | `1-1.2/3/4` | `1-1.1` | USB 2 在 EHCI 上无 `peer`，取板上唯一的 0626 集线器 |

表格只作参考，脚本不读取它。配置为 `"camera_usb_mbps": 480` 时，每路相机的 `usb_path`（如 `7-1.2`）给出 USB 2 集线器和端口号；USB 3 半边优先由 `/sys/.../7-1-portN/peer` 找到，没有 `peer` 时要求板上只有一个 05e3:0626 集线器，两半固件版本必须一致。配置不是 480 时脚本什么都不做。

服务只对配置列出的相机端口发送 SetPortFeature(PORT_LINK_STATE, SS.Disabled)，等待同一端口在 USB 2 总线上报告 480M。程序不切换供电，不复位集线器，不碰其他端口（如 USB-CAN），并要求其他端口的设备在每次切换前后不变。设备身份或拓扑不符、源相机正被某个进程打开时会停止切换。

## 断开重连后自动恢复

SS.Disabled 状态保存在集线器端口里：只拔插相机仍回到 USB 2；但集线器复位或掉电后，相机会重新以 5000M 出现在 USB 3 上，采集端按 USB 2 路径找不到相机。`75-piper-dcxin-usb2.rules` 在任何 DCXIN 相机以 5000M 枚举时启动 `piper-dcxin-usb2-recover.service`，它重新执行切换（最多三轮，以覆盖逐个回来的相机）；相机都在 480M 时它不打开任何设备。启动日志见 `journalctl -u piper-dcxin-usb2-recover`。

## 安装

先停稳设备。把本目录拷到 Cat 上运行：

```bash
sudo sh install.sh
```

脚本会：

1. 备份旧脚本、单元、规则到 `/home/cat/deploy_backup_<时间>_usb2`；
2. 停用并删除旧的按机单元（`piper-dcxin-usb2@<profile>`、`piper-ghn-usb2`、`piper-dcxin-usb2-recover@<profile>.timer`），它们没有 ExecStop，停用不会改动集线器；
3. 安装 `/usr/local/libexec/piper-camera-usb2.py`、`piper-dcxin-usb2.service`（开机）、`piper-dcxin-usb2-recover.service` 和 udev 规则，启用开机服务；
4. 运行一次（相机已在 480M 时为空操作）并 `--check` 只读核验。

脚本不改 `config.json`，也不重启 `piper-cat-video` / `piper-cat-node`。手动核验：`python3 -I -B /usr/local/libexec/piper-camera-usb2.py --check`。

## 相机配置

在主机开门版和板端 `piper_wired_node` 的本机 `config.json` 中，保留本机原视角顺序、标签、旋转、标定、手柄和机械臂参数。只将已登记的每个 `usb_path` 的集线器前缀改为表中 USB 2 前缀，保留末尾端口号，`serial` 和 `factory_serial` 随之更新为 `dcxin-` 加新端口。主机视角可能经过操作员重排，板端只登记实体端口，预览握手时按主机选择映射。

两端设置 `"require_usb3": false`、`"camera_usb_mbps": 480` 和原有 720p 30 fps MJPEG 模式。主机新版软件核对实际 480M 和相机身份。独立控制进程另由主机 `"use_motion_process": true` 启用，切换 USB 不会自行启动跟随。重新打开开门版检查各路图像、端口和速度。

## 验收与恢复

在任意机器上于本目录运行 `python3 -B -m unittest test_camera_usb2` 可执行模拟测试（两种拓扑）。退出采集后，按当前 `/dev/v4l/by-path/` 下的三个 index0 节点运行 `python3 -B usb_meter.py 60 /dev/video0 /dev/video2 /dev/video4`。程序复用已安装的 `v4l2_capture`，需要 C 编译器、libjpeg 开发文件和 v4l2-ctl。它只输出统计，不保存画面。核对每路 `identity.usb_mbps`、协商格式、序号、坏帧与帧率。总判定 `clean` 还要求 60 秒每路至少 1798 帧。

恢复原 USB 3 设置时，先退出采集，`sudo systemctl disable piper-dcxin-usb2.service` 并删除 `/etc/udev/rules.d/75-piper-dcxin-usb2.rules`，恢复两端备份的相机配置。停用服务不会改变已协商的速度。设备安全停放后重新上电，再核实三路均为 5000M。不要拔动共用的 USB-CAN 或在跟随中切换连接。
