# DCXIN 三路 USB 2.0 配置

适用于已配对的 Ghn 和 duyidong 两套设备，目标为三路 1280×720 MJPEG、30 fps。脚本运行在各自的 RK3588 上。两套设备的 USB 总线编号和腕部视角不同。手动选用对应实例，通用安装助手仍按原有 USB 3 流程配对。

| 实例 | USB 3 集线器 | USB 2 集线器 | 腕部 | 左上 | 右上 |
|---|---|---|---|---|---|
| `ghn` | `6-1` | `1-1` | `1-1.2` | `1-1.3` | `1-1.4` |
| `duyidong` | `8-1` | `7-1` | `7-1.3` | `7-1.2` | `7-1.4` |

服务只检查已登记的 05e3:0626 和 05e3:0610 四口集线器、固件版本及 1bcf:2d50 摄像头。它逐个关闭第 2、3、4 口的 SuperSpeed 数据链路，等待同一端口在 USB 2 总线上报告 480M。第 1 口供 USB-CAN 使用。程序不切换供电，不复位集线器。设备身份或拓扑不符、源相机正被使用时会停止切换。

## 已配对设备的配置

先停稳设备并退出采集，保留两端配置备份。确认集线器、端口和相机与表中设备一致。在 RK3588 上从本目录安装，按设备设置 `profile`。旧版 Ghn 已有 `piper-ghn-usb2.service` 时只保留一套开机任务，避免同时启动两个实例。

```bash
profile=duyidong
sudo install -m 0755 camera_usb2.py /usr/local/libexec/piper-camera-usb2.py
sudo install -m 0644 piper-dcxin-usb2@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now "piper-dcxin-usb2@$profile.service"
python3 -I -B /usr/local/libexec/piper-camera-usb2.py --profile "$profile" --check
```

在主机开门版和板端 `piper_wired_node` 的本机 `config.json` 中，保留本机原视角顺序、标签、旋转、标定、手柄和机械臂参数。只将已登记的每个 `usb_path` 的集线器前缀改为表中 USB 2 前缀，保留末尾端口号，`serial` 和 `factory_serial` 随之更新为 `dcxin-` 加新端口。主机视角可能经过操作员重排，板端只登记实体端口，预览握手时按主机选择映射。

两端设置 `"require_usb3": false`、`"camera_usb_mbps": 480` 和原有 720p 30 fps MJPEG 模式。主机新版软件核对实际 480M 和相机身份。独立控制进程另由主机 `"use_motion_process": true` 启用，切换 USB 不会自行启动跟随。重新打开开门版检查各路图像、端口和速度。

## 验收与恢复

在板端运行 `python3 -B -m unittest test_camera_usb2` 可执行模拟测试。退出采集后，按当前 `/dev/v4l/by-path/` 下的三个 index0 节点运行 `python3 -B usb_meter.py 60 /dev/video0 /dev/video2 /dev/video4`。程序复用已安装的 `v4l2_capture`，需要 C 编译器、libjpeg 开发文件和 v4l2-ctl。它只输出统计，不保存画面。核对每路 `identity.usb_mbps`、协商格式、序号、坏帧与帧率。总判定 `clean` 还要求 60 秒每路至少 1798 帧。

恢复原 USB 3 设置时，先退出采集，停用对应服务，恢复两端备份的相机配置。停用服务不会改变已协商的速度。设备安全停放后重新上电，再核实三路均为 5000M。不要拔动共用的 USB-CAN 或在跟随中切换连接。
