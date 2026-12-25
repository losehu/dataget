# PiPER 遥操数据采集：ARM + LubanCat

## 一键部署开门版

**开门版固定使用主臂右侧装。** 安装或升级前，请核对主臂底座方向。软、硬两档和所有连接方式使用相同设置。旧版 `leader_mount.json` 不再生效。打开窗口只显示配置，手动启动跟随时，程序在两臂均确认失能后向主臂发送右侧装设置，等待反馈稳定后才开始回位。

**Esc、相机掉线与主臂。** 跟随中按 Esc 或相机掉线，只让从臂阻尼急停，主臂留在零重力拖动。启用 `leader_first` 时，下次回位不复位主臂，先保持它当前的姿态，再以 5% 回位，沿用本次运行已设过的右侧装。以下情况仍急停两臂，下次回位前主臂会复位并短暂失力，需托住：回位途中按 Esc 或相机掉线、其他故障停止、关闭窗口、重新打开程序、主臂断过电或状态异常。

**提示音。** 开始录制（第一帧已录到）、保存成功、故障停止各有一种声音，经电脑默认扬声器播放，大小跟随系统音量，系统静音时听不到。故障时窗口下方的红条写明原因、先做什么和下一步按哪里。

**机器狗电量。** 工控机的只读手柄通道同时带回 `/battery_state` 的电量，窗口右上显示百分比。低于 15% 持续 10 秒后用单独的声音提醒，每分钟一次，并禁止开始新的录制；正在录制的一条可以录完保存，跟随和机械臂不受影响。回到 18% 自动恢复。读不到电量时只显示「机器狗电量未知」，照常录制。阈值用主机 `base_velocity.json` 的 `battery_low_percent` 修改，0 为关闭。工控机的 `x1w_joystick_feed.py`、LubanCat 和主机都要更新到此版本；三端新旧混用时手柄数据不受影响。

**包裹晃动提醒。** 录制时，夹爪张开后闭合夹住袋子，过 1 秒开始用腕部预览（约 15 帧/秒）实时测量晃动角度，在主机的低优先级进程里运行，不影响跟随和录制。达到 9° 用单独的声音提醒，不弹窗。空爪不检测。保存后，窗口左下的状态灯下方用大字显示本条最大角度，旁边是「本次平均」（本次打开窗口后保留的条目）和「今天平均」（今天保留的条目，含已归档），均为每条最大角度的平均，测不出的不计入。结果写入 HDF5 的 `quality_json`、`.quality.json` 和 `manifest.json` 的 `quality.bag_sway`，达到 9° 的另有 `quality.bag_sway_alert: true`。不需要时（例如没有袋子的任务），取消窗口右上的「计算晃动角度」：不检测、不提醒，数据里不写晃动结果，也不计入平均；两条录制之间可随时切换，下次打开窗口沿用上次的选择。阈值可用主机 `config.json` 的 `sway_alert_deg` 修改。提手挡住袋身时可能测不出，会注明原因。「今天平均」需要主机和 LubanCat 都更新到此版本。

在接主臂的 **Ubuntu 22.04 / 24.04 x86_64 桌面主机（ARM）** 上，用普通账户在仓库根目录启动中文部署助手。

```bash
./install.sh
```

已有离线包时运行 `./install.sh --offline-dir /media/usb/piper-deps`，把示例路径换成离线包父目录的绝对路径。

Cat 可用 RK3588 LubanCat 厂商版 Ubuntu 22.04，或 Debian 11 搭配 DCXIN。两端需要有 sudo 权限的普通账户，Cat 需要开启 SSH。

- 使用**千兆网线**时，将 ARM 的空闲物理网口直连 Cat，在「初始有线连接」选择「千兆网线」，在「采集网口」确认所接网卡显示 1000 Mbps。初装自动配置 ARM `192.168.1.1/24`、Cat `192.168.1.3/24`，原网线重装复用已配对的网口。保留 Wi-Fi 默认路由。请勿选择承担上网路由或已有其他用途的网口，确保现有网络不占用该网段。
- 新机默认使用 **USB RNDIS**，用 USB 3 数据线连接 Cat 的 OTG 口，协商速率须达到 5000 Mbps。新板无 IP 时，可通过「临时管理网口」自动分配管理地址。

- 可在上述任一有线连接的基础上，点击「添加 WiFi / USB」配置无线。以网线为初始连接时，可额外配对 USB RNDIS。已有设备选「仅升级采集并添加链路」。详见[三种采集链路](deploy/README.md#paired-links)。
- 要脱离路由器采集，可选「主机开热点 · 5 GHz 独立网卡」。频宽默认 20 MHz，未跟随时归档上限为 3 MB/s。跟随期间和录制时默认暂停传输，可用 `rate_follow_mb_s` 开启跟随中的低速传输。普通 WiFi 仍限 3 MB/s。

助手按 USB-CAN 序列号和网卡身份配对，在实时预览中选择相机视角。安装过程不启动跟随。手动启动跟随时仍有原来的基础回位。远程终端部署三路 DCXIN 可运行 `./install.sh --headless --help`。网线采集用 `--ethernet enp2s0` 指定实际网口，与 USB 模式的管理选项 `--direct`、`--host` 互斥。见[无图形桌面安装](deploy/README.md#ssh-install)。

已配对的开门版可用 `./install.sh --supplement` 单独补齐 X1W 底盘手柄采集、ARM 的完全抢占配置和 ARM 到 Cat 的 UTC 对时。首次或更换工控机时打开「工控机设置」。新设备或更换采集链路选「完整安装」。请先退出采集，等归档完成。

开门版支持 DCXIN USB 3 摄像头的原生 MJPEG。默认 1280×720、30 fps，两种采集链路均支持 LubanCat 三路硬编 H.265。相机给出的 USB 序列号可能相同，首次部署按物理端口绑定。日常需要换视角时，停止跟随和录制，点击采集窗口中的「相机视角」，对照实时画面调整视角和旋转，点击「保存并应用」。设置保存在 ARM 本地，下一次连接自动使用。

**先读 [部署与回退说明](deploy/README.md) 和 [离线依赖说明](deploy/OFFLINE.md)。** 下文保留原设备的架构、手工部署资料与实测记录。USB RNDIS 和 CAN 序列号规则已改为模板，**不要把模板直接复制到系统目录**。全新硬件仍需现场验收。

## 系统结构

```
ARM 主机 (x86_64, Ubuntu 24.04/6.8)        LubanCat (RK3588, Ubuntu 22.04, 6.1.84)
├─ 采集界面 teleop.py (Tk)                 ├─ wired_node.py      控制端点：UDP→CAN，从臂反馈→UDP
├─ 120 Hz 控制循环 control.py              ├─ preview_service.py 三路相机采集 + 预览
├─ can0 主臂 (gs_usb)                      ├─ v4l2_capture       DCXIN 相机原生 MJPEG
├─ /mnt/piper_cat (sshfs) ← 审核索引       ├─ recorder.py        MPP 硬编 → HDF5 / eMMC
└─ piperusb0 192.168.56.100 ── USB ──→     └─ usb0 192.168.56.1 (dwc3 gadget, RNDIS)
   专用网口 192.168.1.1 ──── 或网线 ──→       专用网口 192.168.1.3
```

助手将选定的 `usb_rndis` 或 `ethernet` 写到两端。控制、预览、挂载、归档及对时使用同一条专用链路，不自动切换。

## 仓库目录

| 目录 | 部署位置 | 内容 |
|---|---|---|
| `install.sh`、`deploy/` | 在 ARM 桌面启动 | 中文部署助手、离线制包和回退工具 |
| `arm/piper_teleop_cat_door/` | ARM `~/piper_teleop_cat_door/` | 开门版采集程序，含两档跟随和边录边传状态条。助手部署时关闭从臂回零轨迹规划 |
| `arm/piper_teleop_cat/` | ARM `~/piper_teleop_cat/` | 共享网络配置和 udev 模板。安装后 `link.key` 和 venv 也放在这个目录 |
| `arm/piper_live_archive/` | ARM `~/piper_live_archive/` | 边录边传：采集时把已审核数据搬到 ARM 并腾出 LubanCat 空间（见六） |
| `arm/system-config/` | ARM `/` | systemd 单元、udev 规则、NetworkManager 配置、`/usr/local/sbin`、`/usr/local/libexec` |
| `arm/desktop/` | ARM `~/桌面/` | 桌面启动器（采集程序自己的 `.desktop` 在程序目录里） |
| `arm/local-bin/` | ARM `~/.local/bin/` | `open-lubancat-data`：在文件管理器里打开 LubanCat 数据目录 |
| `arm/requirements.txt` | — | ARM venv 的 Python 依赖 |
| `cat/piper_wired_node/` | LubanCat `/home/cat/piper_wired_node/` | 控制端点、相机采集、录制 |
| `cat/piper_archive/` | LubanCat `/home/cat/piper_archive/` | 边录边传的 LubanCat 端（SSH 强制命令，只读发/校验后删） |
| `cat/system-config/` | LubanCat `/` | systemd 单元与 drop-in、sysctl、NetworkManager、USB gadget、`/usr/local/sbin`、`/opt/piper-camera-monitor` |
| `cat/uvc-driver/` | LubanCat | `piper_uvc` 内核模块：补丁、构建脚本、绑定服务 |
| `cat/requirements-system.txt` | — | LubanCat 的系统包清单（不用 venv） |

---

# 一、手工部署资料

下表用于查阅各组件的关系。新机器请先用 [部署助手](deploy/README.md) 完成配对和安装。助手已生成本机配置、规则和密钥，部署后请勿再执行旧版整目录复制、密钥生成或历史补丁操作。下文路径以旧机账户 `arm`、`cat` 为例。

| # | 做什么 | 在哪 | 章节 |
|---|---|---|---|
| 1 | 生成 `link.key`，两端放同一份 | 两台 | 二-1 |
| 2 | 装系统包、配网络（RNDIS gadget / 网线） | LubanCat | 三-1、三-2 |
| 3 | 编译安装 `piper_uvc` 驱动 | LubanCat | 三-3 |
| 4 | 编译 `v4l2_capture` | LubanCat | 三-4 |
| 5 | 拷 `cat/piper_wired_node/` 到 `/home/cat/`，改 `network.json` | LubanCat | 三-5 |
| 6 | 部署 `cat/system-config/`，重启 | LubanCat | 三-6 |
| 7 | 建 Python 环境，拷 `arm/piper_teleop_cat*/` 到 `~/`（程序在 `_door`，配置在另一个），改 `config.json` | ARM | 四-1、四-3 |
| 8 | 配网络、CAN、`/etc/piper-cat/` | ARM | 四-2、四-4 |
| 9 | 部署 `arm/system-config/`；**开了 Secure Boot 要加 `preempt=full`** | ARM | 四-5、四-6 |
| 10 | 装桌面启动器 | ARM | 四-7 |
| 11 | 逐项核对 | 两台 | 五 |
| 12 | 装边录边传（可选，但强烈建议：eMMC 只有 58 G） | 两台 | 六-边录边传 |

**接线**：主臂（示教臂）的 USB-CAN 适配器接 ARM，从臂的接 LubanCat；三台 D435i 接 LubanCat；
ARM 与 LubanCat 之间接 USB（Type-C，走 gadget）或千兆网线。

---

# 二、由部署助手生成或构建的文件

## 1. `link.key`：ARM↔LubanCat 链路 HMAC 密钥（必需）

32 字节随机数，两端必须是同一份，分别放在各自的程序目录下：

```sh
head -c 32 /dev/urandom > link.key
chmod 600 link.key
# 拷到 ARM  ~/piper_teleop_cat/link.key（开门版共用这个目录）
# 拷到 Cat  /home/cat/piper_wired_node/link.key
```

长度不是 32 字节会直接报 `Invalid link key`（`wired_common.key_bytes`）。

## 2. ARM `/etc/piper-cat/`：数据盘挂载凭据（必需，权限 700）

`piper-cat-storage-launch` 读这三个文件，每套设备各自生成：

| 文件 | 内容 | 怎么来 |
|---|---|---|
| `storage_key` | 挂 LubanCat 数据目录用的 SSH 私钥 | `ssh-keygen -t ed25519 -f storage_key -N ""`，公钥追加到 Cat 的 `~cat/.ssh/authorized_keys` |
| `storage_known_hosts` | 对应的 LubanCat 主机公钥 | 通过 Cat 本机核对主机指纹后登记 |
| `storage_transport` | 当前链路（`ethernet` / `usb_rndis`） | 助手写入选定的采集链路，旧版缺少此文件时挂载工具默认读取 `ethernet` |

## 3. 构建产物（可重建，所以不入库）

| 产物 | 重建方式 |
|---|---|
| LubanCat `v4l2_capture` | `cat/piper_wired_node/build_v4l2_capture.sh` |
| LubanCat `/opt/piper-cat-rgb-uvc/piper_uvc.ko` | `cat/uvc-driver/build_piper_uvc.sh` |
| LubanCat `/opt/piper-camera-monitor/{usb_status,uvc-work}` | `cat/system-config/opt/piper-camera-monitor/src/build.sh` |
| Cat `piper_wired_node/tools/realsense_sdk/` | 按 Cat 的 `tools/realsense_sdk_wheel.json` 获取并校验 wheel，再运行同目录的 `unpack_realsense_sdk.py` |
| ARM venv `~/piper_teleop_cat/.venv-py310` | `arm/requirements.txt` |

助手使用 Cat 上的 RealSense SDK 查询 D435i 出厂序列号与内参，实际取流使用 V4L2。相机视角由操作员在预览中指定，助手将相同配置写到两端，再执行 `camera_bindings.py register`，生成本机的 `/opt/piper-cat-rgb-uvc/cameras.json`。这一步必须在启动驱动绑定服务前完成。

---

# 三、LubanCat 部署

## 1. 系统包

完整依赖见 [首装依赖与离线包](deploy/OFFLINE.md)。Cat 使用系统 Python 3.10，另需上面列出的本地 RealSense SDK。HDF5 可用 `native_hdf5.py` 直接调用系统库。下面只列部分系统包。

```sh
sudo apt install python3-numpy python3-pil python3-msgpack \
                 build-essential librockchip-mpp-dev linux-headers-$(uname -r)
```

不要用 pip 升级 numpy/pillow/msgpack：系统 python 的包被换掉会连带影响相机服务。

## 2. 网络：USB gadget 与网线

千兆网线模式由部署助手识别直连 Cat 网口，核对双方 MAC 地址和 SSH 指纹，再配置 NetworkManager。Cat 端可用 `ip route get 192.168.1.1` 检查实际网口与源地址 `192.168.1.3`。旧模板的 `eth1` 不适用于所有机器。

USB RNDIS 模式下，Rockchip 的 `usbdevice.service` 根据 `/etc/init.d/.usb_config` 中的 `usb_rndis_en` 创建 `usb0`。助手只为所选链路生成配置，NetworkManager 连接文件权限为 `600`。

## 3. D435i 专用的 `piper_uvc` 驱动

DCXIN 使用系统 `uvcvideo`，可跳过本节。

`piper-cat-video.service.d/80-require-patched-uvc.conf` 设了 `PIPER_RGB_DRIVER=piper_uvc`，
`wired_video_node.factory_identities()` 要等三台相机的 `:1.3`（RGB）接口都绑到这个驱动才继续，
否则报「等待 LubanCat 相机绑定修复驱动超时」。

**它改了什么**：从 LubanCat 内核自带的 `uvcvideo` 改名而来，只有两处实质修改——

- 720p30 的 USB 接收队列从默认 5 个 URB 加深到 17 个。三路 720p30 的 D435i RGB 流挂在同一个
  RK3588 xHCI 控制器上，URB 回收晚一点就丢帧；其余采集模式仍用默认深度。
- 只绑定 D435i 的 RGB 控制接口（`8086:0b3a`，接口 3），并且不注册模块别名，
  所以其他 UVC 设备照常由内核自带的 `uvcvideo` 接管。

```sh
cd cat/uvc-driver && ./build_piper_uvc.sh      # 产出 build/piper_uvc.ko，先登记相机再启用服务
```

补丁是针对 LubanCat 内核某个固定 commit 的 12 个上游文件，构建脚本先按 sha256 校验再打补丁。
Cat 无法联网时，可按 [离线制包](deploy/OFFLINE.md) 在 ARM 上下载上游源码，再在 Cat 上使用与当前内核匹配的头文件编译。

`piper-cat-rgb-uvc.service` 负责开机加载 `.ko` 并把三个 RGB 接口从 `uvcvideo` 解绑、重绑到它。

首次预览可使用系统 `uvcvideo`。正式采集保留驱动检查，三路 720p 同时采集需要加深接收队列。

## 4. `v4l2_capture`：取帧 + 硬件 JPEG

```sh
cd /home/cat/piper_wired_node && ./build_v4l2_capture.sh
```

编完要在 **ARM 界面关闭的状态下**重启 `piper-cat-video`，这样它的代码页才会被重新 mlock。
启动日志里出现 `output=jpeg95-rk3588-hardware` 表示走的是 RK3588 硬件编码器；
设 `PIPER_JPEG_ENCODER=software` 可强制回退到 libjpeg（CPU 从约 0.6 ms/帧涨到约 8 ms/帧）。

## 5. 程序目录

助手根据实际设备生成 `~/piper_wired_node/network.json`。重点核对以下两项。

- `can_serial`：从臂 USB-CAN 适配器的序列号（**换适配器必须改**）
- `connection_profile`：`usb_rndis` 或 `ethernet`，要和 ARM 侧一致

接口名在重启后可能变化。两台机器上的 `piper-wired-can-up.py` 读取各自的 `/etc/piper/can.json`，核对 USB 序列号和 udev 身份。助手为 Cat 配置 `piper_can`，速率为 1 Mbps。

**改完代码要重启哪个服务**：写 HDF5 的是 `piper-cat-video.service`
（`wired_video_node.py` → `preview_service.py` → `local_recorder.py` → `recorder.py`），
不是 `piper-cat-node.service`。所以动了 `recorder.py` / `local_recorder.py` /
`preview_service.py` / `camera_roles.py` 之后，只重启 `piper-cat-node` 是**没有效果**的 ——
旧代码还在那个开机起来的 video 进程内存里。2026-12-10 实测踩过：`recorder.py` 里的
`control/base_cmd` 门控换好了、配置也是 `false`、`piper-cat-node` 也重启了，录出来的文件里
那两列照旧在写，直到重启 `piper-cat-video` 才真的关掉。核对办法：
`ps -o lstart= -p $(pgrep -f wired_video_node.py)` 的启动时间必须晚于文件 mtime。
重启它要在 **ARM 采集界面关闭、且 `raw/` 里没有 `*.partial.hdf5`** 的时候做，
相机管线会断几秒，之后 ARM 采集程序要重新启动。
动了 `wired_node.py` / `wired_common.py` / `wired_route.py` 才是重启 `piper-cat-node`。

## 6. `cat/system-config/`：调度与中断配置

以下命令仅用于查阅旧机部署顺序。新装需要先生成本机 CAN 绑定、相机登记文件和对应账户的权限规则。

```sh
sudo cp -r cat/system-config/etc/* /etc/
sudo cp -r cat/system-config/opt/* /opt/
sudo cp cat/system-config/usr/local/sbin/* /usr/local/sbin/
sudo chmod 755 /usr/local/sbin/piper-cat-* /usr/local/sbin/piper-wired-can-up.py
sudo sh /opt/piper-camera-monitor/src/build.sh     # 诊断监控的两个小工具
sudo systemctl daemon-reload
sudo sysctl --system
sudo systemctl enable --now piper-cat-camera-irq piper-cat-net-irq
sudo systemctl enable --now piper-cat-node piper-cat-video piper-cat-rgb-uvc
sudo reboot        # system.conf.d 的 CPUAffinity 要重启后才对所有进程生效
```

装进去的东西（每条在解决什么，见第八章）：

| 文件 | 作用 |
|---|---|
| `piper-cat-node.service` + `90-control-cores.conf` | 控制端点；主进程独占 CPU2 并由 `piper-cat-node-rt` 设成 SCHED_FIFO 40，看门狗子进程放 CPU3 |
| `piper-cat-video.service` 和附加配置 | 相机服务固定在 A76 大核 `CPUAffinity=4 5 6 7`，`LimitMEMLOCK=infinity`。D435i 要求 `piper_uvc`，DCXIN 使用 `uvcvideo` |
| `piper-cat-camera-irq.service` | 相机 xHCI 中断固定到 CPU6 |
| `piper-cat-net-irq.service` | 所选千兆网口或 USB 控制器 dwc3 的中断移到 CPU3，mmc0 移到 CPU1，unbound workqueue cpumask 设为 `f3` |
| `system.conf.d/90-piper-control-cpu.conf` | systemd 默认 `CPUAffinity=0 1 3-7`，把其余进程挡在 CPU2 之外 |
| `sysctl.d/90-piper-capture.conf` | `vm.swappiness=10`、`vm.min_free_kbytes=65536`、`vm.watermark_scale_factor=100` |
| `piper-cat-rgb-uvc.service` | 加载 `piper_uvc.ko` 并重绑三个 RGB 接口 |

## 7. 诊断监控（可选，采集本身不依赖）

`/opt/piper-camera-monitor/` + `piper-cat-camera-monitor.service`、`piper-cat-control-phases.service`、
`piper-control-wire.service`。排查掉帧和控制延迟时用，被动采样，不参与采集。
两个 C 小工具（`usb_status`、`uvc-work`）用 `src/build.sh` 编。

**采集期间最好把它停掉**：它调用的 `ss -Htin` 会在内核里遍历 TCP 表，正是历史上压住实时
控制线程的原因之一（ARM 侧靠 `preempt=full` 解决，见第八章）。

每条录制的质检 `*.quality.json` 由 `recorder.inspect_quality()` 生成，与这些工具无关。

---

# 四、ARM 部署

## 1. Python 环境

下例适用于系统源提供 Python 3.10 的旧主机。Ubuntu 24.04 可通过助手构建独立的 3.10 环境，详见 [离线依赖说明](deploy/OFFLINE.md)。

```sh
sudo apt install python3.10 python3.10-venv python3-tk sshfs
python3.10 -m venv ~/piper_teleop_cat/.venv-py310
~/piper_teleop_cat/.venv-py310/bin/pip install -r arm/requirements.txt
```

`python3-tk` 必须用系统包（pip 装不了）。开门版共用主程序的 venv。

## 2. 网络

千兆网线模式下，ARM 的共享 `network.json` 记录直连网口名和双方 MAC 地址，用 `ip route get 192.168.1.3` 检查源地址是否为 `192.168.1.1`。

USB RNDIS 模式下，部署助手根据 LubanCat USB gadget 序列号填入 `70-piper-cat-rndis.rules` 中的 `__RNDIS_SERIAL__`。生成的规则将对应网口命名为 `piperusb0`，共享 `network.json` 同时记录 `rndis_serial`。换板后重新配对，不要沿用旧机规则。

可在 ARM 上只读核对检测到的设备和实际生效的规则。

```sh
python3 -m deploy.devices scan
cat /etc/udev/rules.d/70-piper-cat-rndis.rules
ip -4 addr show piperusb0
```

仅在部署助手中明确选择「千兆网线」时才会配置网线采集。

## 3. 程序目录

两个目录都要保留。程序在 `~/piper_teleop_cat_door/`，共享网络配置、`link.key`、Python 环境和窗口锁在 `~/piper_teleop_cat/`。助手根据实际账户和设备生成配置。手工更新时请保留已生成的 `config.json`、`network.json` 及密钥。

MIT 参数来自 `mit_assist.json` 和 `mit_assist_filtered.json`，边录边传设置来自 `live_archive.json`。助手关闭 `home_plan.json` 中的轨迹规划，省略规划器和模型。手动点击「回位并启动跟随」仍会执行双臂基础回位。

### 开门版断线恢复

采集窗口打开期间，若相机采集进程退出，窗口会清除停住的预览并在控制、录制和保存结束后自动重试。相机插回原来的 USB 口后，程序核对视角和设备，等各路连续出新帧再恢复预览。更换端口时需要重新核对视角。界面显示相机位置或主臂、从臂名称，底层错误保存在操作日志和 Cat 系统日志中。

重新插入配对的 USB-CAN 适配器后，主机检查设备身份和接口编号。Cat 的接口消失或重新枚举时，控制服务退出，由 systemd 重新核对序列号和速率并以未跟随状态启动。只断开机械臂侧通信线时，接收器继续等待新的反馈。已锁存的故障仍需由操作员确认处理。

重连只恢复通信和预览，程序不会自行解除急停、回位、跟随或续录。确认现场安全和设备状态后再手动点击「回位并启动跟随」。断线时中止的记录按原流程处理，恢复后从新的一条开始录制。

录制中掉线时，这一条可能来不及登记。登记失败不影响重连和回位；设备恢复后窗口自动重试登记，最多三次，仍失败时点「待审」重试。登记成功之前不能录下一条。

停机横幅会写明现在能否回位、还缺哪个设备，恢复后改为「设备已重新连上，可以回位」。原因变化时，操作日志记录 `start_blocked`、`start_available` 或 `start_refused`。

主臂转接器在故障后可能一直报告「告警」或「被动错误」，即使总线已经正常。启动检查改看实时错误计数；计数偏高时先发只读的固件查询，等计数降到 96 以下再继续。旧固件的转接器不提供计数，程序改为要求主臂连续完整应答固件查询（告警 34 次，约 1 秒；被动错误 162 次，约 4 秒），期间不能有新的错误帧。之后再出错或重新插拔，需重新确认。主臂不应答或接口处于 BUS-OFF 时仍拒绝启动。

### 开门版的两档跟随与计数

在跟随已停止、保存和审查已结束时，使用窗口上方的「跟随档位」。切换只保存选择，下一次手动启动跟随时才生效。

| 档位 | 配置项 `follow_preset` | 从臂控制 |
|---|---|---|
| 硬 · 开门 MIT | `door`（默认） | 加载原开门版的 `mit_assist_filtered.json`，支持在线调参 |
| 软 · 原版位置 | `standard` | 沿用原版采集程序的固件位置模式，关闭 MIT 助力和在线调参 |

两档共用当前连接、夹爪标定、基础回位流程和运动限制。「软」是原版模式的名称，实际手感需在现场确认。

两端各自的 `config.json` 中，`gripper_effort` 在 ARM 开门版指定夹爪扭矩指令，在 LubanCat 指定独立接收上限。
单位为 0.001 N·m，允许整数 0–5000。两档默认均使用 5000（5 N·m）。首次启动跟随前请确认夹具适用，保持夹爪区域无人。
完整安装会将两端原默认值 500 升级至 5000，保留其他自定义值。仅重配相机或增补系统功能时，夹爪配置不变。
修改时需先退出采集、确保两臂断电或有可靠支撑且夹爪区域无人，再重启 Cat 控制服务。
若 Cat 未上报上限，ARM 按 500 校验。指令超过上限时会在启动控制前报错。指令值不能用来推算实际夹持力。

左上角的「今日采集」按主机本地日期统计当前数据集中今天开始采集且已通过或带问题保留的条目。已归档的仍计入，待审和丢弃的不计入。午夜自动清零，历史数据和编号不变。
「本次」统计本窗口审查保留数，「板上」只统计 LubanCat 仍有文件的保留数。丢弃、待审、预留和缺失均不计入累计。
历史待审可用「待审」按钮继续处理。未登记的文件不自动分配新编号。

录制队列溢出、样本缺失和配对超时会写入质检报告。纯录制质量问题不主动停跟随，真实控制断链和硬件故障仍触发保护。
三种采集链路均按图像与动作发送时刻之差测量样本年龄，记录在 `timing/control_sample_age`，控制周期开始到发送的间隔另记在 `timing/control_command_ack_lag`。
默认超过 20 ms 的数据不能用于训练导出，超过 50 ms 中止当前有线录制。开始录制最多等 2 秒匹配实时样本。

### RK3588 本地采集从臂目标和反馈

开门版在千兆网线、USB RNDIS 和 WiFi 三种连接下都使用本地 CAN 数据。主机仍负责读取主臂和手柄、计算跟随目标并监控跟随。Cat 控制服务把成功写入 SocketCAN 的整批目标和收到的从臂反馈发给同板录像进程。这个单向通道不接受运动指令。队列拥塞时断开录制订阅，控制服务不等待录像进程。

| HDF5 路径 | 内容 |
| --- | --- |
| `action`、`timing/action_sent_monotonic` | 同一组三路图像最早的拍摄时间之前或同一时刻，最近一次完整下发的位置或 MIT 目标。时间指 Cat 完成整批入队的时刻，电机实际运动另看反馈。 |
| `observations/qpos`、`timing/state_source_monotonic` | 依次选取关节 1–2、3–4、5–6、夹爪在本组三路最早与最晚拍摄时间的中点（`timing/anchor_monotonic`）或之前最新收到的真实反馈，每组保留自己的时间戳。旧录像以第一路相机的拍摄时间为准，未写入根属性 `anchor_semantics`。 |
| `local_can/feedback`、`local_can/commands` | Cat 原始数据流。两个分组均有 `monotonic`、`first_id`、`payload`。每个反馈包 8 字节。位置目标取前 32 字节，MIT 目标取 56 字节，均含夹爪。 |
| `control/cat_sent`、`control/*` | 主机侧控制流。标记为 `control/target_backfilled=true` 的行是丢包后恢复的历史目标，只有主机意图，不能当成 CAN 下发或训练动作。 |
| `leader/qpos`、`base/command` | 保存时按原始下发时间精确匹配主机辅助数据。手柄按原有设置启用，禁止借用相邻周期。 |

`repair_feedback_anchor.py <归档根目录> --output-dir <新目录>` 为因此被判超过 20 ms 的已归档旧录像生成修正副本，从原始 CAN 反馈重新选取关节状态。原件只读，已有副本不覆盖，可重复运行。

同组图像共用一个动作。`timing/action_cutoff_monotonic` 记录三路最早的拍摄时间，迟到的 CAN 记录也按这个上限重配。质检报告 `view_action_skew_ms` 逐路统计拍摄时间减去整批 CAN 入队完成时间，给出最小值、最大值、P95 和首个异常帧下标（从 0 开始）。任何一路为负或超过 20 ms 都禁止训练导出，更严格的现场设置继续有效。这里用的是相机驱动时间戳，无法据此确认三路物理曝光同步。

三路相机各自自由运行，最坏情况下最紧凑的一组也相差 22.2 ms（周期的 2/3），时间戳还会按约 4 ms 跳动，所以同组上限 `max_camera_skew_ms` 默认为 31，且必须小于一个周期（33.3 ms）。开录时参考此前最多 15 帧选定搭配。某路真的漏帧时，另外两路跳过同一时刻的帧，后续仍按原搭配对齐，漏帧照常写入质检报告。

导出时会重新核验每一路及板端动作来源。原件不会被修改。已审查的旧录像若选中了回填行、缺少必要时间列或缺少 WiFi 回填标记，也可能被跳过。

写入主训练列时，图像、下发动作和实际反馈都使用 Cat 单调时钟，不等主机回传。主机数据可以晚于画面抵达，保存时必须完整匹配。缺失、错配、录制通道断开或无有效目标时，当前记录不能用于训练。动作、反馈和手柄默认质检上限分别为 20、25、300 ms。控制链路异常仍按原有保护处理。网络延迟依然可能推迟真实下发，无法用本地记录消除。

在新录制的 HDF5 中检查 `local_can_version=1` 和质检报告的 `local_can`，其中 `host_metadata_matched_frames` 应等于保存帧数。无动作的诊断试录不启用本地订阅。升级和回退都要同步主机、Cat 控制服务和视频服务。停止跟随、退出采集并确认两臂已断电或可靠支撑后才能重启控制服务。旧数据保持原有语义。

### 独立控制进程

开门版主机可在本机的 `piper_teleop_cat_door/config.json` 设置 `"use_motion_process": true`，重新打开采集窗口生效。适用于已配对、在 Cat 本地录制的双机系统。未设置时保留原启动流程。独立进程接管机械臂控制、CAN 反馈与 UDP 收发，界面保留预览和录像操作。按钮和真实界面心跳仍来自 Tk。退出、断链或超时仍会停止跟随，恢复连接后需手动启动。

三路 USB 2.0 是单独的相机配置。Ghn 与 duyidong 的开机服务、端口映射、验收方法和恢复说明见 [DCXIN 相机配置](profiles/dcxin_usb2/README.md)。通用安装不会自动切换相机端口。

主机后台读取归档和手柄状态，排队保存配置及操作日志。界面心跳仍由 Tk 自己更新。板端用独立线程生成录像报告，采集健康线程只读取最近的状态快照。报告写入成功前不发布保存完成，真实写盘失败仍保留原有故障处理。

### 录像审查与预览断流

审查时，主机在单独的 Python 进程中打开、更新并关闭 HDF5。目录锁和文件身份检查贯穿整个操作。原索引写入方收到成功结果并复核文件后才提交审查状态。若审查进程意外退出或丢失回执，条目留在待审列表，需核对后再处理。耗时较长的审查会在 `logs/ui.log` 分别打印打开、读写及关闭时间。

两端更新且使用板端录像时，录像命令与预览分别使用同一视频端口上的两条 TCP 连接。每次预览握手都绑定当前录像会话和已配对的主机。缩略图超时、传输中断或校验失败时只重连预览，板端保留相机和录制会话。主连接仍每 250 ms 发送录制心跳，板端保留 2 秒超时与真实相机故障处理。界面在画面恢复后重新确认三路连续出帧，重连不会自动启动跟随。旧端点继续使用原单连接协议。

WiFi 上三路缩略图合计限制为 320 KiB/s，按 3 KiB 分块发送，目标每秒 8 组，图像宽 384 像素。WiFi 主机控制包使用 0xC0。两端协商 wifi_order_v1 后，板端确认使用 0xC0，常规反馈使用 0xB8，缩略图 TCP 使用 0x20。实际排队取决于网卡与驱动。网线和 USB RNDIS 保持每秒 10 组、宽 480 像素与原流量上限。以上设置仅影响预览，板端录像仍按相机采集模式处理，归档限速和看门狗阈值不变。

### WiFi 异步跟随

两端升级后，开门版通过 WiFi 握手中的 `async_follow_v1` 自动启用。认领、回位和使能仍需逐条确认。正常跟随按配置频率（默认 120 Hz）发送新目标，主机不等待上一拍回执。千兆网线、USB RNDIS 及未声明该能力的旧板端继续走原同步流程。

板端按操作会话和序号筛选目标，每次只把接收队列中最新的有效目标交给 CAN。已覆盖、过期或被拒绝的目标不补发。只有完整写入 CAN 的命令才进入本地动作记录。关节反馈仍来自独立的从臂 CAN 实测。主机按回执中的实际下发时间匹配主臂和手柄数据，最近 32 条回执可用于核对短时丢包。缺失匹配仍按原标准判为不合格。

主机保留 250 ms 确认时限，板端在异步跟随期间独立检查 250 ms 目标更新时限。心跳不能代替新目标。主机原有 120 ms 链路看门狗、控制循环、界面、两端时效和机械臂反馈保护仍可提前停止跟随。停止后需要操作员重新启动。

WiFi 协商 `wifi_order_v1` 后，板端回包附带签名覆盖的 RAW 发送时间。主机按双端时钟偏移核对年龄，同步确认还要匹配会话、请求号和主机原始请求的 75 ms 时限。状态、校时、不同 CAN 编号各自检查顺序。板端所有运动指令仍共用递增序号，校时包和心跳不能取代运动目标。有效乱序回包单独计数，不刷新主机链路看门狗。网线、USB 和旧版配对保留全局排序。

板端协商 `wifi_order_v1` 后，按普通心跳、校时请求、运动指令三类分别检查序号。同类重复包和旧包仍会被拒绝。认领、同步指令和跟随目标共用运动序号。有效的停止心跳优先于尚未执行的目标。普通心跳按发送时刻保守扣除传输时间与校时不确定度，不能延长目标更新时限或恢复已经锁停的跟随。

主机只接收能匹配当前 WiFi 会话中已发探测的校时回复。单次完整往返超过 100 ms、已被更新回复取代、重复或不匹配的回复，均不能刷新看门狗或改变校时估计。校时不确定度上限仍为 8 ms。WiFi 校时样本最多保留 10 秒，两端 RAW 时钟的相对漂移按 200 ppm 计入不确定度（实测约 20 ppm），短时拥塞期间沿用最近的低延迟样本。板端重启或链路超时仍会清空样本重新校时。往返延迟持续高于约 16 ms 时，不确定度仍会超限并停止跟随。网线与 USB 仍为 1 秒、1500 ppm。USB RNDIS 和千兆网线沿用原有规则。

独立热点默认 149 信道 20 MHz。现场可在 `piper-host-ap.service` 的 systemd 覆盖文件中设置 `Environment=PIPER_AP_CHANNEL=157` 或 `165`，改变默认信道。确实需要 80 MHz 时设置 `PIPER_AP_WIDTH=80`。变更须先停跟随、退出采集并确认归档空闲。重启热点会断开数据盘，须检查两端实际信道、重连及挂载。对照使用 `tools/wifi_link_probe.py --split-priority --preview` 并按工具说明提供角色、时长及独立测试令牌。分别比较最长收包间隔、同类乱序和往返延迟。

各台机器都使用 20 MHz，duyidong 另有[写明信道和频宽的站点配置](profiles/duyidong/piper-host-ap-20mhz.conf)。将配置安装到 `/etc/systemd/system/piper-host-ap.service.d/95-duyidong-20mhz.conf` 后重新加载并重启服务。使用旧版热点服务的机器需先用 `python3 deploy/build_boot_channel.py` 从原备份生成并安装新版 `/usr/local/libexec/piper-ap80`。装有 `piper-app-channel` 的机器每次打开采集窗口都会扫描 36–48 和 149–161 共 8 个信道，选干扰最小的一个，频宽保持 20 MHz。扫描失败、新信道启动失败或板子连不上时，使用 `PIPER_AP_CHANNEL`。设置 `PIPER_AP_AUTO=0` 则始终使用固定信道。

选信道前会在约 4 秒内交替做 10 次主动和被动扫描，合并结果，并参考主机其他无线网卡已看到的热点。这块网卡每次在一个信道只停约 50 ms，而路由器约每 102 ms 广播一次，只扫一两次会漏掉附近的路由器。


若 WiFi 握手同时声明 `target_ack_tail_v1`，主机在下一条目标中带上本次认领已核对的下发序号 `ack_through`。板端每次下发仍立即回执，只省略对方已经确认的历史时间戳。回包丢失时，下个回包会带上尚未确认的记录。板端保留最近 32 条回执，其中恢复的历史目标带有单独标记。旧主机、异常序号或找不到对应记录时返回完整窗口。

在 `arm/piper_teleop_cat_door` 运行 `python3 -m unittest test_async_follow_offline test_async_follow_integration`，在 `cat/piper_wired_node` 运行 `python3 -m unittest test_async_target_offline`。测试使用模拟总线，不驱动机械臂。

### 控制链路与看门狗排查

WiFi、千兆网线和 USB RNDIS 共用诊断模块。主机和 Cat 各自在运行账户的 `~/.cache/piper-stop-traces/` 下保留最近 8 份本端停机快照。通知采用非阻塞方式，写盘失败或队列已满可能缺少快照，不改变看门狗和停机动作。独立进程先保存停机前 10 秒，再等 10 秒补齐后段。相近事件会合并，若进程提前关闭，快照中 `final=false`。各端单调时钟独立，按会话摘要和序号关联。

将对应的两份快照交给 `python3 tools/wifi_trace_report.py --host host-示例.json.gz --cat cat-示例.json.gz`，也可以使用以下原始环形记录。

主机和板端在 Linux 的 `/dev/shm/piper-wifi-<进程用户的 UID>/` 分别保存 `host.bin` 和 `cat.bin`，各自保留一份 `.previous.bin`。每份约 18 MiB，可容纳最近 262144 条事件，写满覆盖最旧记录，重启后清空。遇到停跟随请尽快复制两端文件，若已重开程序，可查找上一份。文件只含时间、报文种类、序号、长度、队列统计、会话摘要和事件码，不含密钥、原始指令、关节角或图像。分配失败时禁用诊断，原有控制与保护继续工作。

在仓库根目录分析两份副本，可加 `--json` 查看详细数值。

```sh
python3 tools/wifi_trace_report.py --host host.bin --cat cat.bin
```

- 先核对两端会话是否重叠、日志是否有缺口、系统时间有无跳变。只比较同一端的时间差。
- 对照发送端成功提交的时刻、对端内核收包时刻和程序验签时刻。发送连续但对端内核集中收到，说明延迟发生在应用收包之前。内核已收到而程序迟迟未处理，查本机队列、线程调度和解码。
- 本地发送失败、UDP 套接字发送内存和收包队列溢出计数可帮助定位本机拥堵。驱动可能提前释放套接字内存。窗口内未见的包也可能丢在驱动或系统队列，单凭端点日志无法确认无线空口丢包。
- `LINK_STOP` 是链路触发停止，`CONTROL_END` 记录检测到控制结束，`TRIP` 记录板端锁停，`REJECT_TIME` 表示时效拒绝。以控制日志核对具体原因。

维护时可用 `tools/wifi_link_probe.py` 做无动作测试。先退出采集，确认没有跟随、回位、录像或归档。两端使用同一随机令牌（`openssl rand -hex 16`），先在板端启动，再在主机启动。探针仅用独立热点上的 UDP 46430 和 46431 发送模拟报文，既不接触机械臂，也不修改驱动。可选的 `--preview` 是 192 kB/s 的低优先级 UDP 模拟负载，现场真实预览使用 TCP。缩短驱动重排等待需要按设备对照验证，不随安装包更改默认值。

```sh
python3 tools/wifi_link_probe.py --role cat  --seconds 45 --token "$TOKEN" --preview
python3 tools/wifi_link_probe.py --role host --seconds 45 --token "$TOKEN" --preview
```

### RK3588 通过网线直采 X1W 手柄

已配对的 Ghn 使用板端直采。工控机仍提供只读的 50 Hz 归一化手柄指令。板端按本地 CAN 实际下发时刻，选择当时已收到、且来源时间不晚于该动作的手柄样本。主机只接收用于界面显示的低频状态。预览重连不会切换手柄源。启动时手柄服务需要等待工控机开始发布，冷启动实测约 37 秒。

- 主机开门版的 `base_velocity.json` 设置 `source_mode=cat_local`，同时保留 `enabled=true` 和 `require_for_record=true`。板端 `piper_wired_node/config.json` 设置 `base_command_source=cat_local` 和 `base_command_required=true`。未启用时沿用主机转发模式。
- 两端代码需同时升级。板端需为当前工控机单独配对只读 SSH 密钥，限制来源为板端专用网线地址并绑定原 `x1w_joystick_feed.sh`。核对工控机主机公钥，`~/.config/piper-x1w/ssh_config` 的 `x1w-ipc-feed` 应直接连接工控机，绑定板端有线地址。不要复制主机私钥。仅为已完成直连配对的机组启用 `piper-x1w-local.service`，其运行用户应与视频服务一致。现有一键安装的首次配对仍默认使用主机转发。
- 文件保留 `base/command` 和 `timing/base_command_monotonic`。新文件根属性 `base_command_reference=timing/action_sent_monotonic`，旧文件沿用 `timing/control_monotonic`。指令缺失、晚于动作或年龄超过 300 ms 均禁止训练导出。过期超过 1 秒或断连时使用 NaN。检查单条文件可运行 `python3 inspect_base_command.py 路径`。
- 在板端采集目录运行 `python3 -B -c 'from base_local import Reader; print(Reader().status())'` 可查看实时速率、最近两秒的最大到达间隔及延迟。该延迟按滑动窗口内最佳时钟偏移估计。状态只作诊断，不驱动机械臂或底盘。

### 主机转发模式手柄传输诊断

手柄传输异常默认记入主机的 `~/.cache/piper-base-feed/base-timing.jsonl`，单文件上限 2 MiB，保留一份轮转备份。每半秒按异常类型记录次数和最严重的一次。50 Hz 下，间隔或额外延迟达到 60 ms 触发诊断，手柄质检阈值仍默认 300 ms。按异常发生时间对照采集记录，查看以下字段。

- `source_gap_ms` 是工控机相邻回调的时间差，`arrival_gap_ms` 是主机收到相邻样本的时间差。前者正常而后者变长时优先检查传输和主机读取。
- `latency_ms` 是相对滑动窗口内最佳时钟偏移的额外延迟，包含进程调度时间，不能直接当作网络单程延迟。
- `stale` 表示上一次有效指令已超龄，`reconnect` 和 `reconnected` 记录断线重试与恢复。`diagnostic_overflow` 表示诊断队列有遗漏，不代表手柄丢包。

MIT 在线调参重新检查接管误差，反馈过期触发保护。遥测记录本周期实际发送的量化力矩和发送时间。

索引和审查由后台串行写入。请先退出采集程序再手工修改索引或整理文件，避免跨 SSHFS 与当前窗口同时写入。
更新时一并部署 ARM 采集目录、边录边传程序及 Cat 端服务。控制服务需在机械臂安全停放、无需依靠阻尼保持时重启。
启动只读试录前请等待底盘手柄数据稳定。离线测试在完整仓库目录下运行。

本分支每次提交后原子更新 `manifest.json`，归档可以直接读取。启动时遇到兼容的 `manifest.jsonl` 会先合并再保留带时间戳的日志备份。发现快照和日志冲突时拒绝覆盖。

USB RNDIS 和千兆网线的共享挂载上，ARM 后台按 32 KiB 分块提交大索引，块间按 12 MB/s 留出间隔，避免大块连续写入与控制报文争用链路。2.43 MB 索引每次提交会增加约 0.20 秒等待，实际准备时间还取决于 SSHFS 与存储。等界面显示正在录制再开始动作。相机数据和质检文件不走这项限速。

Cat 看门狗仍每 5 ms 检查。健康轮询先只读检查，临近截止、读状态耗时过长或疑似异常时加锁复核，锁停和指令发送仍互斥。控制指令获取锁后按原 25 ms 时限检查。查看 Cat 的 `control_time_rejected` 日志时，`receive_to_lock_ms` 为接收函数返回至请求锁的耗时，`lock_wait_ms` 为请求锁至取到锁后读时钟的耗时，两段都可能包含调度等待。离线回归测试在 `cat/piper_wired_node` 目录运行 `python3 -m unittest test_control_wait_offline`。

### 从臂 MIT 参数：2026-12-09 定版

开门版硬档的**从臂**用 `JointMitCtrl` 做阻抗控制（原版是固件位置模式）。
**主臂参数与原版一致**（2026-12-09 逐帧核对过：主臂帧 `0x150 [2,…]`、
`0x470 FA/FC`、`restore_leader_drag` 全同，`hardware.py` / `piper_policy.py` 字节相同）。

`mit_assist_filtered.json` 定版值：

| | J1 | J2 | J3 | J4 | J5 | J6 |
|---|---|---|---|---|---|---|
| `kp` | 4.0 | 4.5 | 5.0 | 6.0 | 6.0 | 5.0 |
| `kd` | 0.35 | 0.35 | 0.35 | 0.65 | 0.65 | 0.40 |
| `gain_nm_per_deg` | 0.5 | 0.5 | 0.5 | 0.5 | 0.5 | 0.5 |
| `max_torque_nm` | 6 | 6 | 6 | 5 | 5 | 5 |

调参过程中学到的三件事，再调之前先读：

1. **抖动来自腕部高频放大，不是力不够。** 频段分析（74 条真实 episode，从臂/主臂指令幅度比）：
   原版位置模式在 3-15 Hz 衰减到 0.33-0.80，而 `kp` 16/16/12 的 MIT 在 6-15 Hz 放大到 1.5-2.5（J6 最重）。
   `kp`/`kd` 在电机内 1 kHz 执行，既给力也原样把操作员手抖传过去。
   对策是**腕部 `kp` 16/16/12 → 6/6/5**（高频传递降 2.7 倍），力改由 ARM 侧的 `t_ref` 慢通道补
   （`gain` 0.3 → 0.5 Nm/deg、cap 4 → 5）——它有 1° 死区和 20 Nm/s 爬升限制，天然低通。
   低频总刚度 33 → 35 Nm/rad，稳态下垂 4.0° → 4.1°，**力没有减**。
2. **`kp` 降下来之后，加 `kd` 才有用。** 12-08 曾测到「加 `kd` 反而更抖」，那是在 `kp`=16 下
   ——`kd` 乘的是 `vel_ref`（120 Hz 差分）的噪声。`kp` 降到 6 以后噪声注入小得多，
   腕部 `kd` 0.4 → 0.55 → 0.65 逐档都更稳。反向验证过：把 `kd` 降到 0.22/0.12 明显更晃，
   说明是**欠阻尼共振**而不是噪声注入。
3. **不要给目标位置加低通。** 试过腕部 30 ms 位置低通，仿真上粗糙度从 0.36 降到 0.15，
   但实机滞后明显，当场回退。速度前馈低通同理：40 ms 会让主臂停下后还推 40 ms，超调翻倍
   （J3 1.1° → 2.0°），现在用的是 `velocity_filter_s` = 0.02。

改参数用桌面上的「MIT调参」，或直接改 `mit_assist_filtered.json`——`GainWatcher` 每 0.2 s 轮询，
`kp`/`kd` 用 0.3 s 斜坡过渡，**改完不用重启采集程序**。每次改前先备份到 `logs/`。

## 4. CAN

`91-piper-leader-can.rules` 的 `__CAN_SERIAL__` 由部署助手填入。主臂的 `piper-leader-can-up` 与 Cat 端共用一份接口初始化脚本，各自读取本机的 `/etc/piper/can.json`。助手会同步应用层绑定。本版不安装 `90-piper-follower-can.rules`，遥操的从臂连接 Cat。

```sh
cat /etc/udev/rules.d/91-piper-leader-can.rules
sudo cat /etc/piper/can.json
systemctl show -p Result piper-leader-can-up
```

## 5. `arm/system-config/`：实时调度

```sh
sudo install -m 755 arm/system-config/usr/local/sbin/* /usr/local/sbin/
sudo install -m 644 arm/system-config/etc/systemd/system/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now piper-arm-rt
# 内核抢占交给部署助手按当前内核和 Secure Boot 状态处理，见下一节
sudo systemctl enable --now piper-cat-storage      # 需要先准备好 /etc/piper-cat/（二-2）
```

- `piper-arm-rt`：读 `/dev/shm/piper-rt-threads/` 里程序自己登记的线程号，把控制线程和 ACK 线程
  设成 SCHED_FIFO 20 / 19（带 reset-on-fork），并清理失效登记。**只处理 arm 用户 `teleop.py`
  进程里登记过的线程。**
- `piper-arm-preempt`：开机把内核抢占模式切到 `full`。
- `piper-cat-storage`：按当前链路把 Cat 的数据目录 sshfs 挂到 `/mnt/piper_cat`。
- `piper-camera-monitor-arm` / `piper-control-wire` / `piper-arm-control-phases`：可选的诊断监控，
  和 Cat 侧那套对应，采集本身不依赖。

## 6. ARM 内核与 Secure Boot

用 `./install.sh --preempt-status` 或助手首页「实时内核状态」只读检查当前启动结果。在支持动态抢占的 Ubuntu 上，助手会检查当前模式和启动参数。Secure Boot 或 lockdown 启用时按需准备 GRUB 配置片段 `/etc/default/grub.d/99-piper-preempt.cfg` 并检查菜单。已经以 `preempt=full` 生效的机器会跳过配置。未锁定的机器使用动态切换服务。

显示等待重启时，请先停好设备、退出采集，再手动重启 ARM，并重新核对。遇到启动参数冲突请检查当前配置和日志。完整步骤见 [部署说明](deploy/README.md)。

**只装 `piper-arm-rt` 不切 full 是不够的**：实时控制线程若被唤醒在正跑长内核路径的 CPU 上，
voluntary 模式下仍要排队（实测唤醒延迟 voluntary p99 1.8 ms / max 2.6 ms，
full p99 16 µs / max 43 µs），表现为偶尔一条 16 ms 左右的 `控制样本间隔异常`。

## 7. 桌面启动器

```sh
cp arm/desktop/*.desktop ~/桌面/
cp arm/piper_teleop_cat_door/*.desktop ~/桌面/   # 采集程序本体 +「MIT调参」
install -m 755 arm/local-bin/open-lubancat-data ~/.local/bin/
chmod +x ~/桌面/*.desktop
```

启动器走 `start.sh`，它对 `/home/arm/piper_teleop_cat/.app.lock` 上 flock，
**同一台机器上只能开一个采集窗口**（这把锁故意放在共享目录，以后再加别的变体也互斥）。

---

# 五、装完必须逐项核对

按实际采集链路和相机型号检查对应单元。网线模式下核对直连路由，USB 模式下核对 RNDIS 地址。

## LubanCat

```sh
systemctl is-active piper-cat-camera-irq piper-cat-net-irq piper-cat-node piper-cat-video
journalctl -u piper-cat-net-irq -b -n 12 --no-pager
chrt -p $(systemctl show -p MainPID --value piper-cat-node)    # SCHED_FIFO 40
journalctl -u piper-cat-video -b | grep "memory locked"
ip -4 route get 192.168.1.1                                  # 千兆网线应显示 src 192.168.1.3
ip -4 addr show usb0                                          # 仅 USB RNDIS，192.168.56.1/24

# 仅 D435i
systemctl is-active piper-cat-rgb-uvc
journalctl -u piper-cat-video -b | grep -o 'output=jpeg95-rk3588-hardware' | head -1  # 必须有
lsusb -t | grep -c piper_uvc                                   # 三路 RGB 都绑上了，应 ≥ 3
```

`V4L2 capture started` 后面跟着 8 条 `Rejected frame ... bytes=0` 是**正常的**：那是启动时
队列里的 8 个空缓冲，之后就正常出帧，不要当成相机坏了。

## ARM

```sh
systemctl is-active piper-arm-rt piper-cat-storage
systemctl show -p Result piper-leader-can-up    # 一次性服务，完成后检查 Result=success
grep -o 'preempt=full' /proc/cmdline    # Secure Boot 机器必须有；否则 sudo cat /sys/kernel/debug/sched/preempt 应显示 (full)
mountpoint /mnt/piper_cat               # 数据盘已挂上
ip -4 route get 192.168.1.3             # 千兆网线应显示 src 192.168.1.1
ip -4 addr show piperusb0               # 仅 USB RNDIS，192.168.56.100/24
ip -d link show type can              # 核对 /etc/piper/can.json 中绑定的接口及速率
ls /dev/shm/piper-rt-threads/ | wc -l   # 平时应接近 0；堆了一堆就是 piper-arm-rt 没在跑
```

**启动跟随后**再核对一次，这才真正证明 RT 生效：

```sh
journalctl -u piper-arm-rt -n 2 --no-pager   # 应出现 "control thread <tid> ... -> SCHED_FIFO 20"
chrt -p <上面那个 tid>                        # SCHED_FIFO|SCHED_RESET_ON_FORK，优先级 20
```

> **漏装 `piper-arm-rt` 长什么样**：程序照常跑、没有任何报错，`control.py` 每次启动跟随都老实
> 把线程登记到 `/dev/shm/piper-rt-threads/`，但没人消费，登记文件越堆越多（陈旧 tid 一直留着）；
> 唯一症状是几十条 episode 里偶尔一条 `控制样本间隔异常 1 次（最大 17.84 ms，阈值 15.00 ms）`，
> 相机数据完全正常。`piper-arm-rt` 正常工作时会自己清理失效登记，所以那个目录堆文件 = 漏装了。

## 质检怎么算正常

录几条 60 秒的，看 `*.quality.json`（或采集界面日志）：

| 字段 | 正常值 |
|---|---|
| `control_interval_ms.max` | < 15 ms（阈值）；装好 RT + `preempt=full` 后实测 8.8–10.5 ms |
| `control_timing_gaps` | 0 |
| 三路 `capture_gaps` / `arrival_gaps` / `device_frames_skipped` | 全 0 |
| `measured_fps` | ≈ 29.9–30.0 |
| `frame_to_write_ms.p95` | ≈ 0.2 s |
| 帧延迟（拍摄→写完）最大 | 41–47 ms |
| ACK 往返最大 | 2.5–5 ms |

帧延迟下限约 41 ms 是物理的：UVC 时间戳取一帧的第一个包，含整帧 USB 传输约 32 ms，
再加硬件 JPEG 编码约 7 ms。

---

# 六、日常运行注意事项

## 开门版连续录制

三相机界面左下角的指示灯与大字同色，始终常亮。红色表示未跟随、已停止跟随或录制失败，
橙色表示回位、准备、保存、排队、作废或等待审查，蓝色表示已跟随、未录制。
当前录制收到第一帧后才会亮绿灯，并显示编号、时长和帧数。

按空格保存当前条目，紧接着按回车可以排队录制下一条。重复按回车只排一条。
看到「下一条已排队」时仍在保存上一条，等出现绿色「录制中」再开始下一次操作。
排队期间按 Backspace 只取消下一条，上一条继续保存。只按空格不会自动续录。

上一条保存并通过质检后，程序会重新检查跟随状态、存储、相机和底盘数据。
遇到质检弹窗、保存失败、停止跟随或任务变化时会取消排队。质检弹窗里的回车只确认保留当前条目。

LubanCat 写完质检结果并关闭 HDF5 后，才把临时文件改名为待审文件。
如果 ARM 通过 SSHFS 读到的文件长度小于 HDF5 记录的长度，后台会重新打开文件，最多重试 5 次，累计等待 2.5 秒。
如果文件长度仍然不足，程序会保留原件和待审状态，暂停该条的归档。请检查文件完整性后再审查。

## 一边采集一边往 ARM 传（边录边传）

`arm/piper_live_archive/` + `cat/piper_archive/`。采集程序启动时会自动拉起后台搬运进程，
把**已审核**的 episode 从 LubanCat 搬到 ARM `~/采集数据归档/LubanCat_live_<时间>/`，
搬完删 LubanCat 上的源文件。窗口底部固定两行，第一行显示归档状态、待传、已搬、校验数和剩余空间，
第二行显示文件名、进度、速度和提示，长提示可点「详情」查看。连续录制时仍需关注 eMMC 剩余空间，传输只在录制间隙推进。

**为什么这样写**（2026-12-08 的事故：边录边用 `migrate.py` 迁数据，763–778 条写盘 p95 从
0.22 s 涨到 1.1–1.9 s，763 三路相机同时各丢 1 帧）：

| 事故脚本的做法 | 现在的做法 |
|---|---|
| 经 `/mnt/piper_cat` 读 = 和录制抢同一条 sftp 通道 | 另开一条 ssh 会话，强制命令只能跑 `archive_serve.py` |
| 每个文件在 eMMC 上读两遍（传一遍 + 校验再读一遍） | 只读一遍：Cat 边读边算 SHA-256，ARM 对收到的字节再算一次 |
| 读进 page cache，把相机进程的代码页挤出去 | `O_DIRECT`（退化时 `POSIX_FADV_DONTNEED`），不污染 page cache |
| 普通优先级，可能落在相机核 6/7 | 服务端自己和它的 sshd 都降到 `SCHED_IDLE` + nice 19 + ionice idle，并绑到 CPU 0-1 |
| 不限速、录制中照跑 | 默认 12 MB/s，跟随中默认暂停；只要 `raw/` 里有 `*.partial.hdf5`（正在录）就停，录完再等 `quiet_s` 秒 |

**实测**（LubanCat 上另有一个 25 MB/s 的写盘负载模拟录制）：传输 20 MB/s 和 40 MB/s 两档，
三路相机 `drops=0`，取帧间隔 max 33.5 ms（名义 33.3），dq−cap p99 32.1–32.4 ms、
cap→写出 p99 39.8–40.9 ms，与不传数据时的基线一致；控制链路 ping 往返 avg 0.25 ms、max 1.0 ms。
`*.partial.hdf5` 一出现，传输 3 秒内停住，删掉后 5 秒恢复。搬 1 GB 两端 SHA-256 全部一致。

另外两处是为了不把这份安全性赌在"不会出意外"上：服务端的限速会**封顶欠账**
（ARM 卡住几秒后不许用满速补回来，否则就是 12-08 那种 eMMC 猛读），客户端每次读都有超时
（Cat 卡死时 sshd 照样回 keepalive，只有自己的超时能发现），ssh 的 stderr 写文件而不是没人读的管道。

**搬运规则**（和 `migrate.py` 一致）：只搬 `accepted` / `retained_issues` / `discarded`；
`pending` 且文件名带 `.aborted.` 的只拷不删；其它 `pending`、`writing`、任何有 `.partial.` 的条目都不动。

**删源前** LubanCat 会复核三件事：manifest 条目没变且是终态、文件 stat 签名没变、
ARM 报的 SHA-256 等于**本次会话读这个文件时**算出来的那个（两边都必须是真的摘要，
缺字段一律拒绝——不然一条只发了 `op=delete` 的请求就能删掉从没传过的文件）。
读取索引时遇到并发更新，LubanCat 会重读一次。若索引仍在变化，删除前检查会明确拒绝，
ARM 只回滚本次新增的文件，先搬其他条目，30 秒后再试。已有的已校验副本始终保留。

**删除结果未知时宁可留重复**：拒绝（`phase=precheck`，保证一个文件都没删）之外的任何情况——
删到一半失败、链路断在回复之前——ARM 这份副本都**保留不删**，状态条上出现红色
「⚠ N 条删除未确认」，`log.jsonl` 记录 `delete_unconfirmed` 及已知的删除结果。
5 分钟后，若原件仍完整可传，归档程序会在当前连接重新获取各文件摘要，逐个比对 ARM 文件、
原校验表和本次传输内容，再复核视频并写入归档清单。只有收到整条删除成功的确认，才清除该条告警并记录
`delete_recovered`。在同一采集窗口内重启归档进程时，可接手有未确认记录的原批次。
文件缺失、内容冲突或审核信息变化时保留两端文件，其他条目继续传输。若原件已不完整或已全部消失，
请保留 ARM 副本并按日志核对。

### 归档连接与授权

助手把归档密钥和已核对的 Cat 主机公钥保存在 ARM 的 `~/.config/piper-live-archive/`。Cat 的挂载和归档授权分别限于 `internal-sftp` 和 `archive_serve.py`，只接受所配对的 ARM 源地址。千兆网线使用 `192.168.1.1`，USB RNDIS 使用 `192.168.56.100`，WiFi 使用 `192.168.57.1`。已配对的连接可以直接在采集窗口切换。

### 调
设置在**采集程序目录下的 `live_archive.json`**（即 `~/piper_teleop_cat_door/live_archive.json`），不在 `config.json` 里——`teleop.py` 每次启动跟随都会重写 `config.json`。

| 键 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 设为 `false` 后重启采集程序即可关闭 |
| `wifi_rate_mb_s` | 可选 | 可单独调低 WiFi 归档上限，最小值为 0.1 MB/s。80 MHz 独立热点最高 5 MB/s，普通 WiFi 最高 3 MB/s。各项限速取较低值。网线、USB 和录制暂停策略不受影响。 |
| `rate_mb_s` | `12` | 不录制时的上限。18 GB 约 25 分钟。**不要调回 20**：2026-12-09 实测带积压全速跑时，即使录制期间已完全暂停，相邻 episode 的 `frame_to_write` p50 仍从 89 ms 抬到 120 ms、p95 从 195 ms 抬到 644-892 ms（相机仍 0 丢帧，但 12-08 出现三路同时丢帧时 p95 是 1.1-1.9 s，余量已经不多） |
| `rate_recording_mb_s` | `0` | 正在录制时的上限，`0` = 完全停。**必须保持 0**：2026-12-09 实测开到 10 MB/s 后 `frame_to_write` p95 中位数从 0.24 s 涨到 0.80-0.90 s（max 2.06 s），虽然相机 0 丢帧，但这正是 12-08 掉帧前的特征 |
| `quiet_s` | `5` | 录制结束后再等几秒才恢复。开启跟随中传输时，跟随期间最多等 1 秒 |
| `rate_follow_mb_s` | `0` | 跟随但没有录制时的上限，`0` = 跟随期间完全停。建议 `3`，WiFi 最高 3 MB/s。需要两端都是支持此功能的版本，否则保持暂停。见下方「跟随中低速传输」 |
| `archive_root` | `~/采集数据归档` | 归档根目录 |
| `compress_hevc` | 开门版 `true` | 仅控制 ARM 对旧格式 MJPEG 的补压。Cat 硬编 H.265 始终原样搬运、完整校验。 |

**跟随中低速传输**（`rate_follow_mb_s` 大于 0 时）：

- 跟随锁持续 60 秒后才开始，给回位留出时间。跟随中不新建归档连接。
- ARM 每 50 ms 用控制包的优先级测一次往返延迟。1 秒内出现丢包、单次超过 25 ms，或有 3 次超过 10 ms，立即停传至少 2 秒，恢复时速度减半，再逐步升回上限。
- Cat 只在收到 0.3 秒内的新速度许可时才传。ARM 程序退出、卡住或链路中断时，Cat 会自行暂停。
- 一开始录制就停传，也不删除 Cat 上的源文件。停止跟随后等待 `quiet_s` 秒，再恢复全速。
- 每次因延迟停传，`~/.cache/piper-live-archive/log.jsonl` 会记录 `follow_backoff` 及当时的最大延迟和丢包数。
- 连续录制时，两条之间通常只有 2 秒左右，积压主要在较长的停顿和停止跟随后传完。

`enabled` / 限速改完**要重启采集程序**（文件只在启动时读一次）。

归档进程由后台线程管理。快速重开采集窗口时，旧进程会先搬完剩余数据，新窗口每秒检查一次锁，释放后接手。即使两个进程同时尝试启动，也只有取得独占锁的进程可以搬运。其他启动故障保留 20 秒重试间隔。

每个新归档进程首次搬运时会建立一个 `LubanCat_live_时间戳` 目录。查看刚通过审查的录像时，请按修改时间查找最新目录下的 `raw/`。

### 看
- 采集窗口底部那行：状态、当前文件进度与速度、待传条数、已搬条数、LubanCat 剩余空间；
- `~/.cache/piper-live-archive/status.json`（实时状态）、`log.jsonl`（每条搬了什么、跳过了什么）;
- 归档目录里 `manifest.json`（已搬条目）、`SHA256.json`（每个文件的校验和）。

关掉采集窗口后，搬运进程会把剩下的队列传完再自己退出（`--parent-pid`）。
手工跑一趟（采集程序没开时）：`~/piper_live_archive/live_archive.py --settings ~/piper_teleop_cat_door/live_archive.json --once`。
停采后一次性全量迁移仍可以用 skill `piper-cat-data-transfer` 里的 `migrate.py`，两者不要同时跑。

### 控制时钟与升级

开门版和 Cat 在握手时协商 `raw_v1`。跨机校时、控制指令和心跳时效使用 `CLOCK_MONOTONIC_RAW`，避免联网校时引起的系统调频影响指令年龄。看门狗、租期和恢复冷却继续用各自的本地单调时钟，原有保护门限保持不变。相机、反馈和录制仍用单调时间，ARM 为每条历史样本保留当时的时间偏移。

首次升级要同时更新两端。退出采集，等待旧归档进程结束，确认两臂断电或可靠支撑且无人操作后，再重启 Cat 的 `piper-cat-node` 和 `piper-cat-video`。新开门版遇到未升级的 Cat 会拒绝进入跟随。旧普通版仍可按原协议单独连接新版 Cat。

### LubanCat 直接硬编 H.265

开门版通过 USB RNDIS、千兆网线或已配对 WiFi 使用三路 DCXIN、1280×720、30 fps 时，Cat 默认按已配对的三路帧顺序编码。相机仍输出原生 MJPEG，预览和相机角色不变。GStreamer 的 `mppjpegdec` 硬解 JPEG，`mpph265enc` 硬编 HEVC，固定 QP 26、GOP 15。FFmpeg 用 `-c:v copy` 写入 MP4 并标注全范围色彩。硬件固定 QP 与软件 x265 的 CRF 是两种不同的质量控制方式。体积会随场景及运动变化。

HDF5 的 `archive_encoder=rk3588_mpp` 标识硬编，每路 `video_rate_control=fixqp`、`video_qp=26`。Cat 逐块写入视频，收尾时确认视频头、帧数、尺寸和时长。此模式的 `timing/write_monotonic` 及 `frame_to_write_ms` 对应动作和时间戳批写，视频异步封装完成后才发布文件。硬编器出错会中止该条并报告错误，不能混写 JPEG。

ARM 归档会在本机逐路解码并核对 SHA-256、帧数、顺序、时间戳及动作长度，正常录像全部通过后才请求 Cat 删除这一条。校验失败时保留 Cat 源文件。窗口底栏显示“Cat 硬编 H.265 已验”，搬运日志带 `cat_hevc=true`。ARM 原样保存硬编文件，LeRobot 原样提取 H.265 视频。录制期间暂停大文件传输的策略保持不变。

**编码中断与坏图。** 某一路硬件编码中途退出或无响应时，Cat 立即换一个编码进程，从尚未写入的第一帧接着编，画面不缺失，录制不停。硬件解码器自己并不报告坏图，所以每一帧在编码前先核对 JPEG 的分段标记（每 8 行一个，`jpeg_check.py`，约 0.4 ms），数据缺失的坏图换成相邻的一帧。只坏在一条 8 行窄带以内的图不会报。两种情况都会在窗口下方提示是哪台相机的第几帧，保存后再写一次，并记入质量报告的 `warnings` 和 `video_repairs`（`restarts`、`replaced`，从 0 起的帧下标）。单路坏图超过 3 帧时本条标为质量问题；超过 5 帧或反复无法恢复时中止本条。坏图集中在一台相机时请检查它的 USB 线。

单独的硬编、封装或归档异常不请求停止跟随。控制链路、相机采集和真实存储故障仍执行原有保护。异常中止时记录 `recording_aborted` 和 `video_finalized`，后者表示视频是否已封装。确认中止的文件会按组核对大小和 SHA-256，单独保存在归档根目录的 `diagnostics/`，保留 Cat 原件，不参与训练和二次压缩。重新启动时检查收据与副本，未变动的同一组文件不会反复传输。完整封装后主动按 Backspace 作废的录制继续走正常校验。

Cat 本地 CAN 录制在视频封装后合并主臂数据。仅当文件明确标记为合并前手动作废或确认异常中止时，归档才允许缺少 `leader/qpos`。已封装的视频仍逐路完整解码，已有的主臂数据仍须与帧数一致。正常完成后在审核窗口选择丢弃的录像也必须具备完整的主臂数据。

部署助手会检查 GStreamer、Rockchip MPP、FFmpeg 和 ffprobe，详见 [离线部署说明](deploy/OFFLINE.md)。如需单独切换为相机 MJPEG 落盘，可在 `piper-cat-video` 的 systemd 覆盖配置中设置 `[Service]` 下的 `Environment=PIPER_CAT_CODEC=mjpeg`。移除该设置可恢复硬编。仅切换编码时，退出采集并确认无人使用视频后重启视频服务即可。

其他分辨率、非三路或非 DCXIN 设备保留原录制方式。已确认搬到 ARM 的逐帧 JPEG 文件可由 `compress_hevc` 控制，在 ARM 用 libx265 CRF 21 后台压缩。已完成的 H.265 归档不会再次压缩。

H.265 是有损压缩。每条仍是原名的单个 HDF5，`archive_format=piper_hevc_mp4_v1`。每个 `observations/images/<cam>` 是一维 uint8 的完整 MP4，帧数见该数据集的 `video_frames`。旧版逐帧 JPEG 的 `cv2.imdecode(ds[i], ...)` 不能用于该格式。动作、关节、底盘、控制流、视角、原始时间戳和审核状态保留在原路径。用解码后的第 i 帧匹配 `action[i]`，用 `timing` 下的原时间戳分析真实采集间隔。视频按名义帧率封装。

对于需要 ARM 补压的旧格式，每条先核对原始 SHA-256，再写临时文件，逐项核对非图像内容和元数据，并把每路视频全部回解，检查帧数、顺序、尺寸和时间。校验后才替换文件，持久化新的 `SHA256.json` 并核对摘要后才释放原件。失败时保留原文件或 `.hevc/*.original` 恢复链接，待下次运行重试。不要手工清空 `.hevc`。成功记录 `.hevc/*.done` 包含转换前后的大小和摘要。未确认搬运、待审、损坏或异常中断的数据不自动替换。已完整写入并明确手动作废的记录仍标为作废。

旧版 JPEG 录像若已审为作废、明确记录手动作废且缺少质检完成标记，ARM 会先核对审核清单、文件摘要和数据结构，并逐帧解码。核对通过后保留原件，把跳过原因写入该批次的 `.hevc/*.skipped`。重启后不再尝试补压这条录像。明确质检失败、文件损坏或磁盘写入失败仍会报错。编码器暂时忙时，后台会分别等待约 5 秒、20 秒后重试，期间继续处理其他条目。两次重试仍失败则保留任务并报警。

窗口底栏显示压缩进度。后台进程在传输结束后继续处理已入队文件。状态和日志位于 `~/.cache/piper-live-archive/hevc-status.json` 和 `hevc-worker.log`。已归档数据不会因安装更新而自动重写。要明确转换一个已关闭批次，可使用最后一行命令，需保留对应的 `log.jsonl` 搬运记录。

```bash
py="$HOME/piper_teleop_cat/.venv-py310/bin/python"
app="$HOME/piper_teleop_cat_door"
batch="$HOME/采集数据归档/LubanCat_live_YYYYMMDD_HHMMSS"  # 替换成实际批次
# 原样提取三路 MP4 到新目录
"$py" "$app/episode_video.py" "$batch/raw/episode_001649.hdf5" --output "$HOME/videos-001649"
# 仅导出通过质检并符合训练条件的条目。全 HEVC 批次的视频直接复制
"$py" "$app/export_lerobot.py" --raw "$batch/raw" --output "$HOME/lerobot-export"
# 可选。完成校验后有损替换这一批原件
"$py" "$HOME/piper_live_archive/video_archive.py" --root "$HOME/采集数据归档" --enqueue "$batch"
```

历史 H.264 归档默认跳过。确认接受二次有损压缩时，给上面的 `--enqueue` 命令加 `--allow-h264`，该模式只迁移指定批次内有 H.264 完成记录的条目，使用独立的 `.recode` 任务，重试需执行同一命令。文件里的 `archive_original_sha256` 记录原始 JPEG 版 HDF5 的摘要，`archive_source_sha256` 记录本次转码输入的摘要。摘要供核对来源，无法用来恢复像素。

Python 训练代码在导入 `episode_video` 后可使用 `for i, rgb in enumerate(episode_video.iter_rgb(f, 'cam0'))`，其中 `f` 为打开的 HDF5。该接口兼容旧的逐帧 JPEG 和 H.264 文件。LeRobot 导出统一使用 H.265，元数据标注 `hevc`。即使同一批次包含多种格式，已有的 H.265 视频也会原样复制。逐帧 JPEG 和旧 H.264 仅在导出目录中编码为 H.265 CRF 21，原始归档不变。LeRobot 导出仍只输出原训练字段，需使用底盘指令、原始控制流或实际时间戳时请直接读取归档 HDF5。

### 还是不要做的事
录制中用文件管理器 / `cp` / `rsync` 直接从 `/mnt/piper_cat` 往外拖数据——那条路就是录制自己的 sftp 通道，
正是 2026-12-08 掉帧的原因。手工删 LubanCat 上的数据也不要，交给校验通过后的删除。

## 手工成批迁移（LubanCat → ARM）：必须停采后再做

边录边传负责日常搬运，不需要人工介入。只有在要**成批**搬历史数据、或边录边传出问题需要
排查时，才用手工迁移 —— 这条路**必须停采集之后再做**：录制中迁移会让三路相机同时漏帧、
写盘延迟从 ~0.2 s 涨到 1–2 s（2026-12-08 实测，也正是边录边传那套限速和暂停规则的由来）。

流程、脚本（`migrate.py` / `connect.sh` / `check_capture.sh`）和排查方法见
[`skills/piper-cat-data-transfer/SKILL.md`](skills/piper-cat-data-transfer/SKILL.md)
（也是 Claude Code skill：复制到 `~/.claude/skills/piper-cat-data-transfer/` 即可用）。

## LubanCat 系统时间

离线启动时 Cat 的系统时间可能与 ARM 相差数天。新版完整安装和增补模式会在配对的 USB RNDIS 或千兆网线上配置认证 UTC 对时，以 ARM 为时间参考。请先确认 ARM 的系统时间，并在 Cat 上用 `journalctl -u piper-time-sync.service -n 10` 检查结果。采集或归档期间会暂缓校时。分析校准前的旧日志仍需按当时的偏移量换算。录制数据使用原有的单调时钟和链路时钟映射 `ClockMap`。

从采集桌面入口启动时，会在选定链路并挂载数据盘后、打开相机预览前请求 LubanCat 校时。对时未确认会写入启动日志。新录制的目录时间由上位机在预留编号时提供。

## 主臂平时不广播

主臂只有在程序发了「恢复零力拖动」之后才会往 CAN 上发关节数据。
**所以 `candump can0` 没输出不等于主臂坏了**，用只读的固件查询确认它活着：
`hardware.query_firmware('can0')` 有回复就是好的（正常回 `Piper_L_MC30AHS-V1.9` 之类）。

## 相机心跳在「还没开始跟随」时是阵发的

`require_capture()`（= `capture_snapshot(wait_for_refresh=False)`）要求心跳年龄 ≤ 200 ms
（`CAPTURE_MAX_AGE`）且**一次都不容错**。跟随/录制中这是成立的——帧在以 30 Hz 被消耗，心跳很紧。
但**相机管线还是冷的时候，心跳一阵一阵**：实测 p50 60 ms、**p95 315 ms、max 371 ms**，
严格门限对单样本拒绝率约 24%（连查 497 次失败 249 次）；同期链路完全正常
（时钟不确定度 0.81 ms、RTT 0.69 ms、丢包 0）。

**写新功能时注意**：跟随开始前的等待循环（规划、等操作员确认——这些阶段机械臂没使能也不动）
如果每 20 ms 查一次严格门限，连查 10 秒就是 500 次机会，几乎必然误报
「LubanCat 相机状态未及时刷新」。这类**非运动**等待要容忍短暂抖动（例如连续 1.5 秒不恢复才报错），
**运动相关的调用点必须保持严格门限不变**。

---

# 七、常见报错对照

| 报错 | 真正原因 | 怎么办 |
|---|---|---|
| `can0 CAN 总线处于异常状态，请先检查连接后重新启动 CAN 接口` | 主臂没应答，CAN 控制器重发到 `tx_error_count` 128 进了 ERROR-PASSIVE；之后每次启动都卡在 `check_interfaces()` 的 `state != ERROR-ACTIVE` 检查上，空总线自己恢复不了 | 先查主臂供电 / CAN 线 / 急停，再重置接口（重插适配器或 `systemctl restart piper-leader-can-up`） |
| `can0 在线查询超过 500 ms 无回复，停止保护` | 同上，主臂不在总线上 | 同上 |
| `LubanCat 本地采集状态未就绪` | `link.last_status['acquisition']` 还是空的，或两端 `connection_profile` 不一致 | 确认两端一致（`ethernet` / `usb_rndis`）；刚连上时等采集起来再按 |
| `LubanCat 相机状态未及时刷新：camX（20x ms）` | 心跳门限卡在边界 | 见六-4 |
| `控制样本间隔异常 N 次（最大 >15 ms）` | `piper-arm-rt` 没装 / 没跑，或内核抢占不是 full | 见五-ARM |
| `等待 LubanCat 相机绑定修复驱动超时` | `piper_uvc` 没编译 / 没绑上 | 见三-3 |
| `USB-CAN 序列号不匹配，拒绝控制` | 换了适配器没改配置 | 通过部署助手重新选择适配器并同步两端配置 |
| `连接方式与固定 IP / 网口不匹配` | 网口名或 IP 和 `transport_profiles.py` 对不上 | 见四-2 |
| `Invalid link key` | 两端 `link.key` 不同，或长度不是 32 字节 | 见二-1 |

---

# 八、这些系统配置各自在解决什么

上面每一项调度 / 中断配置都对应一个实测过的掉帧或延迟原因。**不要因为「看起来是调优」就省掉**
——少一项的表现不是报错，而是几十条数据里偶尔坏一条。

| 配置 | 不装会怎样 | 原因 | 装了之后 |
|---|---|---|---|
| `preview_service.py` 里 `gc.freeze()`；`recorder.py` 录完主动 `gc.collect()` | 开始录制的瞬间三路相机同时卡约 40 ms | 一次完整 Python GC 在 A55 小核上要约 43 ms，期间所有读帧线程拿不到 GIL | GC 被挪到已知的空闲时刻 |
| `recorder.py` 的 `POSIX_FADV_DONTNEED`；`preview_service` 的 `mlockall` + 锁 2 MB 代码页；`LimitMEMLOCK=infinity`；`vm.*` sysctl | 录制中三路相机同时卡 40–120 ms，而 CPU 空闲 | 以约 25 MB/s 写 HDF5，page cache 把 python / libjpeg / libc 的代码页挤出去，下一帧触发 major fault，只能排在 eMMC 写队列后面 | `workingset_refault_file` 从 278 万降到约 80；12×300 秒压测 0 间隔 0 漏帧 |
| `piper-cat-net-irq`：dwc3→CPU3、mmc0→CPU1、workqueue cpumask `f3` | 控制命令到 LubanCat 晚 10–27 ms，质检报「控制样本间隔异常」 | Cat 内核是 `CONFIG_PREEMPT_VOLUNTARY` 且没编进 `PREEMPT_DYNAMIC`，内核态不可抢占；写盘时 `kworker/0:1H` 在 CPU0 连续派发 512 KB eMMC 写请求超过 10 ms，USB 网卡中断线程（SCHED_FIFO 50，同在 CPU0）抢不进去 | >9 ms 的到达间隔从 5 分钟 16 次降到 10 分钟 0 次（约 12 万包） |
| `piper-cat-node` 独占 CPU2 + SCHED_FIFO 40；看门狗子进程放 CPU3；systemd `CPUAffinity=0 1 3-7` | 控制端点被唤醒后排队 7–10 ms | `wired_node` 原本是普通优先级，同核的 `camera_bindings.py watch` 在内核态连续跑约 9 ms 不可抢占。看门狗和主进程共用 `state.lock`，同核会被实时主进程饿死（优先级反转） | 排队消失 |
| `teleop.py` 的 `sys.setswitchinterval(.0001)`（ARM） | 控制线程 1 ms 的计算墙钟拖到 13–17 ms | GIL 车队效应：默认切换间隔下，控制线程每次被界面 / 预览线程抢走 GIL 都要等满一个间隔才能强制拿回 | 最坏墙钟 21 ms → 8.6 ms，>10 ms 从 389 次降到 0 |
| `preview_service` 的 `sys.setswitchinterval(.0005)` + `F_SETPIPE_SZ` 把编码输出管道加到 1 MiB（Cat） | 连录 20 条里 1 次两路相机同时有到达间隔，帧延迟最大 79–84 ms | 管道默认只有 64 KiB，装不下 1/4 帧 720p JPEG，每帧要读 4–5 次、每次重抢 GIL；读得慢时管道写满堵住编码进程 | 20×60 秒 0 到达间隔，写管道 p99.9 从 7.7 ms 降到 2.3 ms |
| `v4l2_capture` 走 RK3588 MPP 硬件 JPEG | 三路编码占约 0.7 个 A76 核 | 原流程 YUYV→RGB→libjpeg 再转回 YCbCr，每帧约 9.3 ms | 每帧 6.9 ms、CPU 约 0.6 ms；画质同 q95（PSNR 48.3–49.0 dB，文件大 1.3%）；总延迟 p50/max 从 41.3/57.9 ms 降到 39.5/43.9 ms |
| `piper_uvc`（URB 5→17） | 三路 720p30 同时采集时丢帧 | 三路挂同一个 xHCI 控制器，URB 回收晚一点就丢 | — |
| `piper-arm-rt`（控制 / ACK 线程 SCHED_FIFO 20/19） | 按下开始录制时控制周期到 16.3 ms | 界面、预览、ACK、控制四个线程按 0.1 ms 轮流持有 GIL，控制线程 1.9 ms 的计算被拉到 9 ms。Linux 释放 GIL 时优先唤醒实时线程 | 控制一步 p99 11.7 ms → 6.8 ms，>10 ms 从 64–79 次降到 0–1 次 |
| `preempt=full`（ARM） | 偶尔一条 15–16 ms 的「控制样本间隔异常」 | 实时线程被准时唤醒，但所在 CPU 正在内核里跑长路径（例如监控调的 `ss -Htin` 遍历 TCP 表），voluntary 模式下只能等它让出 | 唤醒延迟 p99 1.8 ms → 16 µs，max 2.6 ms → 43 µs |

全部配置生效后的实测（真实界面、跟随中、连录 20×60 秒）：20 条质检全部无问题；三路相机
0 到达间隔、0 漏帧，帧延迟最大 41.9–46.1 ms；控制间隔最大 8.8–10.5 ms；ACK 往返最大 2.5–4.8 ms。

LubanCat 的内核没有 `PREEMPT_DYNAMIC`，切不了 full，所以那边改用独占 CPU + 中断绑核达到同样效果。
