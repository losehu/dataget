# PiPER 遥操数据采集：ARM + LubanCat

PiPER 机械臂遥操数据采集系统的**全部源码与系统配置**。按本文从零装一套新的
ARM + LubanCat，就能复现现在这套在跑的采集链路（含实时调度、中断绑核、相机驱动与硬件编码）。

```
ARM 主机 (x86_64, Ubuntu 24.04/6.8)        LubanCat (RK3588, Ubuntu 22.04, 6.1.84)
├─ 采集界面 teleop.py (Tk)                 ├─ wired_node.py      控制端点：UDP→CAN，从臂反馈→UDP
├─ 120 Hz 控制循环 control.py              ├─ preview_service.py 3×D435i 720p 采集 + 预览
├─ can0 主臂 (gs_usb)                      ├─ v4l2_capture       取帧 + RK3588 硬件 JPEG
├─ /mnt/piper_cat (sshfs) ← 录制写入       ├─ recorder.py        HDF5 落盘到 eMMC
└─ piperusb0 192.168.56.100 ── USB ──→     └─ usb0 192.168.56.1 (dwc3 gadget, RNDIS)
                              或网线 ──→      eth1 192.168.1.3  (ARM 侧 eno1 192.168.1.1)
piperap0 192.168.57.1 ── WiFi 热点 ──→       piperwifi0 192.168.57.2（见四-8）
```

三条链路只能选一条，由两端配置里的 `connection_profile` 指定（`usb_rndis` / `ethernet` / `wifi`），
不会自动切换。固定 IP 和网口名写死在 `transport_profiles.py` 里，两端必须对得上。

## 仓库目录

| 目录 | 部署位置 | 内容 |
|---|---|---|
| `arm/piper_teleop_cat_door/` | ARM `~/piper_teleop_cat_door/` | **采集程序（当前在用的就是它）**：开门 MIT 助力版 + 从臂回零规划 + 边录边传状态条。说明见其中 `README_MIT助力.txt` |
| `arm/piper_teleop_cat/` | ARM `~/piper_teleop_cat/` | **不是程序，只有共享配置**：`network.json`（开门版把 `transport_profiles.ROOT` 写死指到这里）、`network.arm.json`、RNDIS udev 规则。`link.key` 和 venv 也放这个目录，见二、四-1 |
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

# 一、部署顺序

换一套新机器时照这个顺序走。**每一步做完立刻跑它的核对命令**——这套系统少装一个单元
不会报错，只会在几十条数据之后偶尔冒一条质检异常，很难回头查。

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

# 二、部署前要自己准备的东西（不在仓库里）

## 1. `link.key`：ARM↔LubanCat 链路 HMAC 密钥（必需）

32 字节随机数，两端必须是同一份，分别放在各自的程序目录下：

```sh
head -c 32 /dev/urandom > link.key
chmod 600 link.key
# 拷到 ARM  ~/piper_teleop_cat/link.key（采集程序通过写死的 ROOT 读这里）
# 拷到 Cat  /home/cat/piper_wired_node/link.key
```

长度不是 32 字节会直接报 `Invalid link key`（`wired_common.key_bytes`）。

## 2. ARM `/etc/piper-cat/`：数据盘挂载凭据（必需，权限 700）

`piper-cat-storage-launch` 读这三个文件，每套设备各自生成：

| 文件 | 内容 | 怎么来 |
|---|---|---|
| `storage_key` | 挂 LubanCat 数据目录用的 SSH 私钥 | `ssh-keygen -t ed25519 -f storage_key -N ""`，公钥追加到 Cat 的 `~cat/.ssh/authorized_keys` |
| `storage_known_hosts` | 对应的 LubanCat 主机公钥 | `ssh-keyscan 192.168.56.1 > storage_known_hosts` |
| `storage_transport` | 当前链路（`ethernet` / `usb_rndis`） | 由 `piper-cat-storage-transport` 自动写入 |

## 3. 构建产物（可重建，所以不入库）

| 产物 | 重建方式 |
|---|---|
| LubanCat `v4l2_capture` | `cat/piper_wired_node/build_v4l2_capture.sh` |
| LubanCat `/opt/piper-cat-rgb-uvc/piper_uvc.ko` | `cat/uvc-driver/build_piper_uvc.sh` |
| LubanCat `/opt/piper-camera-monitor/{usb_status,uvc-work}` | `cat/system-config/opt/piper-camera-monitor/src/build.sh` |
| ARM `tools/realsense_sdk/` | 按 `tools/realsense_sdk_wheel.json` 的 URL 下载 wheel（校验 sha256），再跑 `tools/unpack_realsense_sdk.py` |
| ARM venv `~/piper_teleop_cat/.venv-py310` | `arm/requirements.txt` |

`cameras.json` 也不入库：它是运行时状态不是配置，`camera_bindings.py` 自己探测端口、角色、
序列号和设备号后写进去。

---

# 三、LubanCat 部署

## 1. 系统包

见 `cat/requirements-system.txt`。要点：**不用 venv，全部跑系统 python3**（3.10.12）；
**不装 h5py**（`native_hdf5.py` 用 ctypes 直接调系统 `libhdf5_serial.so.103`）。

```sh
sudo apt install python3-numpy python3-pil python3-msgpack \
                 build-essential librockchip-mpp-dev linux-headers-$(uname -r)
```

不要用 pip 升级 numpy/pillow/msgpack：系统 python 的包被换掉会连带影响相机服务。

## 2. 网络：USB gadget 与网线

USB 侧 `usb0` 由 Rockchip 自带的 `usbdevice.service` 创建，模式取决于
`/etc/init.d/.usb_config`，内容必须是 `usb_rndis_en`（仓库里有一份）。
两个固定 IP 用 NetworkManager keyfile 配置：

```sh
sudo cp cat/system-config/etc/init.d/.usb_config /etc/init.d/.usb_config
sudo cp "cat/system-config/etc/NetworkManager/system-connections/Piper ARM Ethernet.nmconnection" \
        "cat/system-config/etc/NetworkManager/system-connections/Piper ARM USB RNDIS.nmconnection" \
        /etc/NetworkManager/system-connections/
sudo chmod 600 "/etc/NetworkManager/system-connections/Piper ARM Ethernet.nmconnection" \
               "/etc/NetworkManager/system-connections/Piper ARM USB RNDIS.nmconnection"
sudo systemctl restart NetworkManager
```

`chmod 600` 不能省，NetworkManager 会拒绝读权限过宽的 keyfile。网口名不一样时改
`interface-name=`（eth1 / usb0），IP 要和 `transport_profiles.py` 里的一致。

## 3. `piper_uvc`：加深 USB 接收队列的 UVC 驱动（必需）

`piper-cat-video.service.d/80-require-patched-uvc.conf` 设了 `PIPER_RGB_DRIVER=piper_uvc`，
`wired_video_node.factory_identities()` 要等三台相机的 `:1.3`（RGB）接口都绑到这个驱动才继续，
否则报「等待 LubanCat 相机绑定修复驱动超时」。

**它改了什么**：从 LubanCat 内核自带的 `uvcvideo` 改名而来，只有两处实质修改——

- 720p30 的 USB 接收队列从默认 5 个 URB 加深到 17 个。三路 720p30 的 D435i RGB 流挂在同一个
  RK3588 xHCI 控制器上，URB 回收晚一点就丢帧；其余采集模式仍用默认深度。
- 只绑定 D435i 的 RGB 控制接口（`8086:0b3a`，接口 3），并且不注册模块别名，
  所以其他 UVC 设备照常由内核自带的 `uvcvideo` 接管。

```sh
cd cat/uvc-driver && ./build_piper_uvc.sh      # 产出 build/piper_uvc.ko，安装步骤见脚本开头注释
```

补丁是针对 LubanCat 内核某个固定 commit 的 12 个上游文件，构建脚本先按 sha256 校验再打补丁。
**下载上游源码需要外网，LubanCat 本机没有**：先在有外网的机器上跑一次，把
`cat/uvc-driver/upstream/` 整个拷过去，再在 LubanCat 上编译（需要对应内核头）。

`piper-cat-rgb-uvc.service` 负责开机加载 `.ko` 并把三个 RGB 接口从 `uvcvideo` 解绑、重绑到它。

不想用它时删掉那个 drop-in 即可退回自带 `uvcvideo`（相机能识别，但三路 720p 同时采集会重新丢帧）。

## 4. `v4l2_capture`：取帧 + 硬件 JPEG

```sh
cd /home/cat/piper_wired_node && ./build_v4l2_capture.sh
```

编完要在 **ARM 界面关闭的状态下**重启 `piper-cat-video`，这样它的代码页才会被重新 mlock。
启动日志里出现 `output=jpeg95-rk3588-hardware` 表示走的是 RK3588 硬件编码器；
设 `PIPER_JPEG_ENCODER=software` 可强制回退到 libjpeg（CPU 从约 0.6 ms/帧涨到约 8 ms/帧）。

## 5. 程序目录

```sh
rsync -a cat/piper_wired_node/ cat@<cat-ip>:/home/cat/piper_wired_node/
```

然后改 `/home/cat/piper_wired_node/network.json`：

- `can_serial`：从臂 USB-CAN 适配器的序列号（**换适配器必须改**）
- `connection_profile`：`usb_rndis` 或 `ethernet`，要和 ARM 侧一致

接口名不持久（只插一个适配器时它就是 `can0`），所以用 `piper-wired-can-up.py` 按序列号
把它改名成 `piper_can`，1 Mbps。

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
| `piper-cat-video.service` + 三个 drop-in | 相机服务；固定在 A76 大核 `CPUAffinity=4 5 6 7`，`LimitMEMLOCK=infinity`，要求 `piper_uvc` |
| `piper-cat-camera-irq.service` | 相机 xHCI 中断固定到 CPU6 |
| `piper-cat-net-irq.service` | dwc3 中断移到 CPU3、mmc0 移到 CPU1、unbound workqueue cpumask 设为 `f3` |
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

```sh
sudo apt install python3.10 python3.10-venv python3-tk sshfs
python3.10 -m venv ~/piper_teleop_cat/.venv-py310
~/piper_teleop_cat/.venv-py310/bin/pip install -r arm/requirements.txt
```

`python3-tk` 必须用系统包（pip 装不了）。开门版共用主程序的 venv。

## 2. 网络

```sh
sudo cp arm/system-config/etc/NetworkManager/system-connections/piper-direct-rndis.nmconnection \
        /etc/NetworkManager/system-connections/
sudo chmod 600 /etc/NetworkManager/system-connections/piper-direct-rndis.nmconnection
sudo cp arm/system-config/etc/udev/rules.d/70-piper-cat-rndis.rules /etc/udev/rules.d/
sudo udevadm control --reload
sudo systemctl restart NetworkManager
```

`70-piper-cat-rndis.rules` 按 **LubanCat gadget 的 USB 序列号**把网口改名成 `piperusb0`：

```
ACTION=="add", SUBSYSTEM=="net", ATTRS{idVendor}=="2207", ATTRS{idProduct}=="0019", \
  ATTRS{serial}=="fb9ecc9d8a464705", NAME="piperusb0"
```

**换 LubanCat 必须改这里的 serial**，否则网口不会改名、`validate_arm_device()` 会报
「连接方式与固定 IP / 网口不匹配」。新机器的序列号：
`udevadm info -a /sys/class/net/<新网口> | grep serial`。

走网线时，ARM 侧网口名必须是 `transport_profiles.py` 里写死的 `eno1`、IP `192.168.1.1`。
网卡名不一样（例如 `enp128s31f6`）就改 `transport_profiles.py`，或用 udev 规则改名。

## 3. 程序目录

```sh
rsync -a arm/piper_teleop_cat/      arm@<arm-ip>:~/piper_teleop_cat/      # 只有共享配置，没有程序
rsync -a arm/piper_teleop_cat_door/ arm@<arm-ip>:~/piper_teleop_cat_door/ # 采集程序本体
```

**两个目录都要**：程序在 `piper_teleop_cat_door/`，但它共用 `piper_teleop_cat/` 里的
`network.json`、`link.key` 和 venv——`transport_profiles.py` 里写死了
`ROOT = Path('/home/arm/piper_teleop_cat')`，`start.sh` 用那边的 `.venv-py310` 和 `.app.lock`
（所以同一台机器上两个采集窗口不会同时打开）。换路径的话这三处要一起改。

改 `~/piper_teleop_cat_door/config.json`：`adapter_serials`（主臂适配器）、`remote_adapter_serial`
（从臂适配器，要和 Cat 的 `network.json` 一致）、`data_root`。
改 `~/piper_teleop_cat/network.json` 的 `connection_profile`，和 Cat 保持一致。
`transport_profiles.py` 里两个 profile 的 `interface` 名（现在是 `enp128s31f6` / `piperusb0`）
按本机网卡改。

> `teleop.py` 每次「启动跟随」都会重写 `config.json`，所以这些东西都单独放文件：MIT 参数在
> `mit_assist.json` / `mit_assist_filtered.json`（每次启动跟随重新读，改完不用重启），
> 回零规划在 `home_plan.json`（同上），边录边传在 `live_archive.json`（只在启动时读一次）。

**`robot_model/` 不在仓库里**（22 MB 的 URDF + 网格，属于本机 CAD 资产）。回零规划要用它：
把 `x1w_piper_l_wedge_urdf.zip` 解压成 `~/piper_teleop_cat_door/robot_model/x1w_piper_l_model/`。
没有它时把 `home_plan.json` 的 `enabled` 设成 `false`，其余功能照常。

> `live_archive_ui.py` 是 `arm/piper_live_archive/live_archive_ui.py` 的副本，由
> `patch_live_archive.py` 放进来并保持同步；`teleop.py` 里那 4 行调用也是它插的（见六-边录边传）。

### 开门版的两档跟随与计数

在跟随已停止、保存和审查已结束时，使用窗口上方的「跟随档位」。切换只保存选择，下一次手动启动跟随时才生效。

| 档位 | 配置项 `follow_preset` | 从臂控制 |
|---|---|---|
| 硬 · 开门 MIT | `door`（默认） | 加载原开门版的 `mit_assist_filtered.json`，支持在线调参 |
| 软 · 原版位置 | `standard` | 沿用原版采集程序的固件位置模式，关闭 MIT 助力和在线调参 |

两档共用当前连接、夹爪标定、回零流程和运动限制。「软」是原版模式的名称，实际手感需在现场确认。

WiFi 热点、USB RNDIS 和网线直连下，两档的夹爪扭矩指令均默认使用协议最大值 5 N·m。两端的 `config.json` 中，`gripper_effort` 在 ARM 指定指令值，在 LubanCat 指定接收上限。单位为 0.001 N·m，允许整数 0–5000。指令值不代表实际夹持力。
旧设备升级时，请先确认夹具适用、退出采集、确保两臂断电或可靠支撑且夹爪区域无人，再同步更新两端代码和配置，将两端的 `gripper_effort` 都设为 5000 并重启 Cat 控制服务。Cat 未上报上限时，ARM 按旧上限 500 校验，超限会在回零前报错。

左上角的「累计采集」统计该数据集已通过和带问题保留的唯一编号，归档后仍然计数。
「本次」统计本窗口审查保留数，「板上」只统计 LubanCat 仍有文件的保留数。丢弃、待审、预留和缺失均不计入累计。
历史待审可用「待审」按钮继续处理。未登记的文件不自动分配新编号。

录制队列溢出、样本缺失和配对超时会写入质检报告。纯录制质量问题不主动停跟随，真实控制断链和硬件故障仍触发保护。
USB RNDIS 按图像与动作发送时刻之差测量样本年龄，记录在 `timing/control_sample_age`，控制周期开始到发送的间隔另记在 `timing/control_command_ack_lag`。
默认超过 20 ms 的数据不能用于训练导出，超过 50 ms 中止当前有线录制。开始录制最多等 2 秒匹配实时样本。
MIT 在线调参重新检查接管误差，反馈过期触发保护。遥测记录本周期实际发送的量化力矩和发送时间。

索引和审查由后台串行写入。请先退出采集程序再手工修改索引或整理文件，避免跨 SSHFS 与当前窗口同时写入。
更新时一并部署 ARM 采集目录、边录边传程序及 Cat 端服务。控制服务需在机械臂安全停放、无需依靠阻尼保持时重启。
启动只读试录前请等待底盘手柄数据稳定。离线测试在完整仓库目录下运行。

本分支追加写入 `manifest.jsonl`。归档端在采集期间读取已提交的变更，见第九节。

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

```sh
sudo cp arm/system-config/etc/udev/rules.d/9*-piper-*-can.rules /etc/udev/rules.d/
sudo install -m 755 arm/system-config/usr/local/libexec/piper-calibration-can0-up.py /usr/local/libexec/
sudo install -m 755 arm/system-config/usr/local/libexec/piper-follower-can-up /usr/local/libexec/
sudo cp arm/system-config/etc/systemd/system/piper-leader-can-up.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now piper-leader-can-up
```

`piper-leader-can-up` 按序列号认主臂适配器并把它拉成 1 Mbps 的 `can0`，**只配置接口，不发任何
机器人命令**。`piper-follower-can-up` / `90-piper-follower-can.rules` 是给本机直连从臂（`can1`）
用的，纯遥操采集不需要。

## 5. `arm/system-config/`：实时调度

```sh
sudo install -m 755 arm/system-config/usr/local/sbin/* /usr/local/sbin/
sudo install -m 644 arm/system-config/etc/systemd/system/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now piper-arm-rt
sudo systemctl enable --now piper-arm-preempt      # 见下一节：Secure Boot 机器这条会失败
sudo systemctl enable --now piper-cat-storage      # 需要先准备好 /etc/piper-cat/（二-2）
```

- `piper-arm-rt`：读 `/dev/shm/piper-rt-threads/` 里程序自己登记的线程号，把控制线程和 ACK 线程
  设成 SCHED_FIFO 20 / 19（带 reset-on-fork），并清理失效登记。**只处理 arm 用户 `teleop.py`
  进程里登记过的线程。**
- `piper-arm-preempt`：开机把内核抢占模式切到 `full`。
- `piper-cat-storage`：按当前链路把 Cat 的数据目录 sshfs 挂到 `/mnt/piper_cat`。
- `piper-camera-monitor-arm` / `piper-control-wire` / `piper-arm-control-phases`：可选的诊断监控，
  和 Cat 侧那套对应，采集本身不依赖。

> **这三条 `enable --now` 要分开写、分别确认。** 写成一条时，中间任何一个失败（Secure Boot 下
> `piper-arm-preempt` 必然失败）会让后面的被跳过，而且事后没有任何报错——症状只是几十条数据里
> 偶尔一条 `控制样本间隔异常`。

## 6. 开了 Secure Boot 的机器：`piper-arm-preempt` 会失败，改用启动参数

`piper-arm-preempt` 靠 `echo full > /sys/kernel/debug/sched/preempt` 切换抢占模式。
**Secure Boot 会把内核 lockdown 打到 `integrity`，debugfs 连读都不允许**，于是
`systemctl enable --now` 报 `... failed because the control process exited with error code`，
`sudo cat /sys/kernel/debug/sched/preempt` 报「不允许的操作」(EPERM)。

先确认是不是这个原因：

```sh
cat /sys/kernel/security/lockdown     # 出现 [integrity] 或 [confidentiality] 就是
mokutil --sb-state                    # SecureBoot enabled
```

是的话改走 GRUB 启动参数——lockdown 管不着启动参数：

```sh
sudo sed -i 's/\(GRUB_CMDLINE_LINUX_DEFAULT="[^"]*\)"/\1 preempt=full"/' /etc/default/grub
grep GRUB_CMDLINE_LINUX_DEFAULT /etc/default/grub    # 确认只多了 preempt=full 再继续
sudo update-grub
sudo systemctl disable piper-arm-preempt             # 启动参数接管后它就多余了，留着每次开机报失败
sudo reboot
grep -o 'preempt=full' /proc/cmdline                 # 重启后必须有输出
```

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

## 8. WiFi 热点链路（`connection_profile: wifi`）

ARM 用自己的无线网卡在同一块射频上再开一个 2.4 GHz 热点（`piperap0`，hostapd），LubanCat 连上它；
不走网线也不走 USB。5 GHz 在 iwlwifi 自管的 CN 规则下全是 No-IR，开不了 AP，只能 2.4 GHz。

```sh
# ARM
sudo apt install hostapd iw
sudo install -m 755 arm/system-config/usr/local/sbin/piper-wifi-ap-iface \
                    arm/system-config/usr/local/sbin/piper-wifi-sta-watchdog /usr/local/sbin/
sudo install -m 644 arm/system-config/etc/NetworkManager/conf.d/90-piper-ap-unmanaged.conf \
                    arm/system-config/etc/NetworkManager/conf.d/91-piper-wifi-powersave-off.conf /etc/NetworkManager/conf.d/
sudo nmcli general reload conf          # 不 reload 的话 NM 还会去管 piperap0，hostapd 反复起落
# 密码只替换 wpa_passphrase 那一行（整文件替换会把注释里的占位符也换成真密码）
sudo sh -c 'umask 077; sed "s|^wpa_passphrase=@PIPER_AP_PSK@$|wpa_passphrase=<密码>|" \
     arm/system-config/etc/hostapd/piper-ap.conf > /etc/hostapd/piper-ap.conf'
sudo install -m 644 arm/system-config/etc/systemd/system/piper-wifi-ap.service \
                    arm/system-config/etc/systemd/system/piper-wifi-sta-watchdog.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now piper-wifi-ap piper-wifi-sta-watchdog
# 上网 STA 锁在 2.4 GHz 的一个固定 BSS 上（原因见下）。BSSID 换成自己路由器 2.4 GHz 的那个
sudo nmcli con modify galileo_office 802-11-wireless.band bg 802-11-wireless.bssid cc:d8:43:c7:85:e1 \
     802-11-wireless.powersave 2
# LubanCat（同一个密码；网卡统一改名 piperwifi0；同样只替换 psk= 那一行）
sudo install -m 644 cat/system-config/etc/udev/rules.d/70-piper-cat-wifi.rules /etc/udev/rules.d/
sudo sh -c 'umask 077; sed "s|^psk=@PIPER_AP_PSK@$|psk=<密码>|" \
     "cat/system-config/etc/NetworkManager/system-connections/Piper ARM WiFi.nmconnection" \
     > "/etc/NetworkManager/system-connections/Piper ARM WiFi.nmconnection"'
sudo install -m 755 cat/system-config/usr/local/sbin/piper-cat-net-irq /usr/local/sbin/   # 含 iwlwifi 中断绑核
```

**密码不进仓库**，两份模板里都是占位符 `@PIPER_AP_PSK@`，而且只出现在密码那一行。

两端 `network.json` 选 `wifi`。LubanCat 的 `network.json` 里 `listen_profiles` 同时列了网线 / wifi / USB，
`wired_node.py` 绑 `0.0.0.0:45440`，切换链路时 LubanCat 这边不用改配置。

### 单射频 AP+STA 的坑（Intel AX211 / iwlwifi，2026-12-11 实测）

- **5 GHz 开不了热点**（自管 CN 规则下全是 No-IR），只能 2.4 GHz。
- **热点信道必须和 STA 相同**，否则射频在两个信道之间分时切换，控制包被拖几十毫秒。
  `piper-wifi-ap-iface` 启动时读 STA 当前频率，自动把热点放到同一信道（先等 STA 最多 15 s），
  `/etc/hostapd/piper-ap.conf` 里的 `channel=` 只是 STA 没连上时的备用值。
  所以 STA 必须锁 `band bg`：连到 5 GHz 时就跟不上了。
- **锁 BSSID**：NM 只有在没锁 BSSID 时才给 wpa_supplicant 开 bgscan，bgscan 会定期离开信道扫描。
- **热点开着时 STA 扫描永远完不成**（`Reject scan trigger since one is already pending`，固件 30 s 后 scan aborted），
  STA 一掉线就再也连不回去，主机在办公网上失联。`piper-wifi-sta-watchdog` 兜底：STA 掉线超过 30 s，
  或热点和 STA 信道不一致时，停热点、扫描重连、再起热点（LubanCat 断开约 1 分钟后自动连回）。
  **采集程序开着（`.app.lock` 被持有）时绝不动热点**，只记日志。日志：`journalctl -u piper-wifi-sta-watchdog`。
- 桌面上开着 GNOME 设置的 Wi-Fi 页面会每隔几秒请求一次扫描，用完就关掉。
- 省电：STA 和 LubanCat 的 `piperwifi0` 都关（`powersave=2`）；AP 模式不支持 `set power_save`（-95），不用管。
- LubanCat 的 iwlwifi 是多队列 MSI，驱动会把各队列中断散到 CPU1（eMMC 派发核）、CPU2（控制核）、
  CPU4–7（相机核）。`piper-cat-net-irq` 把它们全部绑到 CPU3（接替 USB 控制链路 dwc3 的位置），
  不放 CPU0：CPU0 扛着 eth0（X1W 底盘）的大量中断。

实测（办公室 2.4 GHz 信道 8 很挤，LubanCat 旁边还有一个 -27 dBm 的同信道 AP），120 Hz ping ARM↔LubanCat：
p50 2.5–11 ms，p99 70–105 ms，最大 150–190 ms，重传上千次。控制链路能跑，但抖动远比网线 / USB 大。
**要更稳只能把热点挪到单独的射频上**：ARM 空着的有线口 `enp0s31f6` 接一个 5 GHz 路由器 / AP（推荐），
或插一块能在 5.8 GHz 开 AP 的非 Intel USB 网卡；或者干脆让这块 Intel 网卡只当热点、换最干净的
2.4 GHz 信道，ARM 上网改走网线。

无线天然有抖动，所以 `transport_profiles.py` 给 wifi 单独一套 `WIFI_TIMING`，**只放宽跨无线的那部分**：
指令年龄 25→60 ms、时钟不确定度 2.5→8 ms、各租约/心跳超时、ACK 等待 40→75 ms、ARM 看到的从臂反馈
和相机状态的到达时间、控制循环间隔和录制质检里的控制间隔。
**LubanCat 本地的检查完全不变**：从臂 CAN 反馈、三路相机取帧/到达/写盘、相机间对齐、图像-动作对齐都还是
原来的严格门限。网线和 USB 两条链路的数值也完全没动。

边录边传在 wifi 上自动限速到 3 MB/s（`live_archive.py` 的 `WIFI_RATE_MB_S`），把空口留给控制链路。

---

# 五、装完必须逐项核对

少装一个单元**不会有任何报错**，所以这一步不能省。两台都跑一遍，每条都要对上。

## LubanCat

```sh
systemctl is-active piper-cat-camera-irq piper-cat-net-irq piper-cat-node \
                    piper-cat-video piper-cat-rgb-uvc
grep -E "dwc3|mmc0|xhci" /proc/interrupts                      # 计数分别落在 CPU3 / CPU1 / CPU6
chrt -p $(systemctl show -p MainPID --value piper-cat-node)    # SCHED_FIFO 40
journalctl -u piper-cat-video -b | grep "memory locked"
journalctl -u piper-cat-video -b | grep -o 'output=jpeg95-rk3588-hardware' | head -1  # 必须有
lsusb -t | grep -c piper_uvc                                   # 三路 RGB 都绑上了，应 ≥ 3
ip -4 addr show usb0                                           # 192.168.56.1/24
```

`V4L2 capture started` 后面跟着 8 条 `Rejected frame ... bytes=0` 是**正常的**：那是启动时
队列里的 8 个空缓冲，之后就正常出帧，不要当成相机坏了。

## ARM

```sh
systemctl is-active piper-arm-rt piper-cat-storage piper-leader-can-up
grep -o 'preempt=full' /proc/cmdline    # Secure Boot 机器必须有；否则 sudo cat /sys/kernel/debug/sched/preempt 应显示 (full)
mountpoint /mnt/piper_cat               # 数据盘已挂上
ip -4 addr show piperusb0               # 192.168.56.100/24
# wifi 链路时改看这几条：
systemctl is-active piper-wifi-ap piper-wifi-sta-watchdog
ip -4 addr show piperap0                # 192.168.57.1/24
iw dev piperap0 station dump | grep Station   # LubanCat 已连上
iw dev wlp0s20f3 link | grep freq; grep ^channel= /run/piper-wifi-ap.conf   # 信道一致
ip -d link show can0 | grep -o 'bitrate 1000000'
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

## 一边采集一边往 ARM 传（边录边传）

`arm/piper_live_archive/` + `cat/piper_archive/`。采集程序启动时会自动拉起后台搬运进程，
把**已审核**的 episode 从 LubanCat 搬到 ARM `~/采集数据归档/LubanCat_live_<时间>/`，
搬完删 LubanCat 上的源文件，窗口底部有一行状态。LubanCat 的 eMMC 因此不会被录满。

**为什么这样写**（2026-12-08 的事故：边录边用 `migrate.py` 迁数据，763–778 条写盘 p95 从
0.22 s 涨到 1.1–1.9 s，763 三路相机同时各丢 1 帧）：

| 事故脚本的做法 | 现在的做法 |
|---|---|
| 经 `/mnt/piper_cat` 读 = 和录制抢同一条 sftp 通道 | 另开一条 ssh 会话，强制命令只能跑 `archive_serve.py` |
| 每个文件在 eMMC 上读两遍（传一遍 + 校验再读一遍） | 只读一遍：Cat 边读边算 SHA-256，ARM 对收到的字节再算一次 |
| 读进 page cache，把相机进程的代码页挤出去 | `O_DIRECT`（退化时 `POSIX_FADV_DONTNEED`），不污染 page cache |
| 普通优先级，可能落在相机核 6/7 | 服务端自己和它的 sshd 都降到 `SCHED_IDLE` + nice 19 + ionice idle，并绑到 CPU 0-1 |
| 不限速、录制中照跑 | 默认 12 MB/s；只要 `raw/` 里有 `*.partial.hdf5`（正在录）就停，录完再等 `quiet_s` 秒 |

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
不符就拒绝，30 秒后重试，已拷到 ARM 的半成品回滚删掉。操作员在传输途中改审核结论也安全（已实测）。

**删除结果未知时宁可留重复**：拒绝（`phase=precheck`，保证一个文件都没删）之外的任何情况——
删到一半失败、链路断在回复之前——ARM 这份副本都**保留不删**，状态条上出现红色
「⚠ N 条删除未确认」且不会自己消失，`log.jsonl` 里是 `delete_unconfirmed`（含已删掉哪几个文件）。
重复可以人工删，两边都没了找不回来。实测：把 `discarded/` 设成只读让第二个文件删不掉，
ARM 两个文件都在、告警挂住、同一条连接继续搬下一条。

### 装
```bash
# ARM
mkdir -p ~/piper_live_archive && cp arm/piper_live_archive/*.py ~/piper_live_archive/ && chmod 755 ~/piper_live_archive/*.py
d=~/.config/piper-live-archive; mkdir -p $d && chmod 700 $d
ssh-keygen -t ed25519 -N "" -C piper-live-archive@arm -f $d/id_ed25519
k=$(ssh cat@192.168.56.1 'cat /etc/ssh/ssh_host_ed25519_key.pub' | cut -d" " -f1,2)   # 或在 Cat 上看
printf '192.168.56.1 %s\n192.168.1.3 %s\n' "$k" "$k" > $d/known_hosts
~/piper_live_archive/patch_live_archive.py ~/piper_teleop_cat_door --rate 20   # 改 teleop.py（留 .bak_prelivearchive）

# LubanCat
mkdir -p ~/piper_archive && cp cat/piper_archive/archive_serve.py ~/piper_archive/ && chmod 755 ~/piper_archive/archive_serve.py
cp -p ~/.ssh/authorized_keys ~/.ssh/authorized_keys.bak_prelivearchive
cat >> ~/.ssh/authorized_keys <<K
restrict,from="192.168.1.1,192.168.56.100",command="/usr/bin/python3 -I /home/cat/piper_archive/archive_serve.py" <ARM 的 id_ed25519.pub>
K
```
采集程序**重启后**生效。两条已有的 `command="internal-sftp"` 钥匙（录制用）不要动。

### 调
设置在**采集程序目录下的 `live_archive.json`**（即 `~/piper_teleop_cat_door/live_archive.json`），不在 `config.json` 里——`teleop.py` 每次启动跟随都会重写 `config.json`。

| 键 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 关掉：`patch_live_archive.py ~/piper_teleop_cat_door --disable`，重启程序 |
| `rate_mb_s` | `12` | 不录制时的上限。18 GB 约 25 分钟。**不要调回 20**：2026-12-09 实测带积压全速跑时，即使录制期间已完全暂停，相邻 episode 的 `frame_to_write` p50 仍从 89 ms 抬到 120 ms、p95 从 195 ms 抬到 644-892 ms（相机仍 0 丢帧，但 12-08 出现三路同时丢帧时 p95 是 1.1-1.9 s，余量已经不多） |
| `rate_recording_mb_s` | `0` | 正在录制时的上限，`0` = 完全停。**必须保持 0**：2026-12-09 实测开到 10 MB/s 后 `frame_to_write` p95 中位数从 0.24 s 涨到 0.80-0.90 s（max 2.06 s），虽然相机 0 丢帧，但这正是 12-08 掉帧前的特征 |
| `quiet_s` | `5` | 录制结束后再等几秒才恢复 |
| `archive_root` | `~/采集数据归档` | 归档根目录 |

`enabled` / 限速改完**要重启采集程序**（文件只在启动时读一次）。

采集程序这边是"出了事也不许影响采集"：`live_archive_ui.start/tick` 整体包了异常保护
（`App.tick` 后面紧接着就是喂 0.6 s 控制看门狗的那行，不能被它带崩），拉起子进程放到单独线程里 fork，
上一轮搬运还没结束就重启采集程序时（拿不到 flock，退出码 3）退避 60 秒再试——
**不能永久放弃**，否则等上一轮搬完退出后这一轮整场都不会再搬（12-09 实机踩到过）。

### 看
- 采集窗口底部那行：状态、当前文件进度与速度、待传条数、已搬条数、LubanCat 剩余空间；
- `~/.cache/piper-live-archive/status.json`（实时状态）、`log.jsonl`（每条搬了什么、跳过了什么）;
- 归档目录里 `manifest.json`（已搬条目）、`SHA256.json`（每个文件的校验和）。

关掉采集窗口后，搬运进程会把剩下的队列传完再自己退出（`--parent-pid`）。
手工跑一趟（采集程序没开时）：`~/piper_live_archive/live_archive.py --settings ~/piper_teleop_cat_door/live_archive.json --once`。
停采后一次性全量迁移仍可以用 skill `piper-cat-data-transfer` 里的 `migrate.py`，两者不要同时跑。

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

## LubanCat 的时钟是错的

没有 RTC 也没有外网对时，开机后系统时间可能差好几天（实测差过 10 天）。对日志时要用两边的
`date +%s.%N` 现算偏移，不能直接比文件时间戳。录制数据本身用单调时钟加链路时钟同步
（`ClockMap`，实测不确定度 0.8 ms），不受影响。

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
| `USB-CAN 序列号不匹配，拒绝控制` | 换了适配器没改配置 | 改 ARM `config.json` / Cat `network.json` 里的序列号 |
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

# 九、索引格式和分支切换

WiFi 分支在后台追加写入 `manifest.jsonl`，关闭时再更新 `manifest.json`。
每行保存一条完整记录或下一个编号。相同编号以最后一次完整提交为准。
归档服务和手动迁移脚本都读取快照与日志，删除前再次检查条目及文件签名。
归档目录的 `manifest.json` 使用已搬运条目的最新审核状态。
采集期间，新审核的记录可以进入下一轮搬运，无需等待窗口退出。实际传输仍遵守录制暂停、静默期和 WiFi 限速。

切换分支前先退出采集窗口。新版 main 会核对日志，安全合并后把日志改名存档。
再切回 WiFi 时，若没有活动日志，会用当前快照创建日志。
遇到索引冲突、日志落后或编号不一致时，先备份快照和日志，再核对保留状态及实际文件。
请勿在采集过程中通过另一端直接改写挂载卷上的索引。旧版程序不具备上述兼容检查。
