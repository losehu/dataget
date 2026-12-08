# PiPER 遥操数据采集：ARM + LubanCat

PiPER 机械臂遥操数据采集系统的代码与部署配置。

```
ARM 主机 (x86, RTX 5090)                LubanCat (RK3588, Ubuntu 22.04, 6.1.84)
├─ 采集界面 teleop.py (Tk)              ├─ wired_node.py      控制端点：UDP→CAN，从臂反馈→UDP
├─ 120 Hz 控制循环 control.py           ├─ preview_service.py 3×D435i 720p 采集 + 预览
├─ can0 主臂 (gs_usb)                   ├─ recorder.py        HDF5 本地录制到 eMMC
└─ piperusb0 (rndis_host) ── USB ──→    └─ usb0 (dwc3 gadget, RNDIS)
```

| 目录 | 部署位置 |
|---|---|
| `arm/piper_teleop_cat/` | ARM `~/piper_teleop_cat/` |
| `arm/piper_teleop_cat_door/` | ARM `~/piper_teleop_cat_door/`：开门 MIT 助力版（JointMitCtrl + 偏离拉回力矩，保护范围不变），说明见其中 `README_MIT助力.txt` |
| `cat/piper_wired_node/` | LubanCat `/home/cat/piper_wired_node/` |
| `cat/system-config/` | LubanCat 根目录 `/`（systemd 单元与 drop-in、sysctl、`/usr/local/sbin` 脚本） |
| `arm/system-config/` | ARM 根目录 `/`（systemd 单元、`/usr/local/sbin` 脚本） |
| `cat/uvc-driver/` | LubanCat `piper_uvc` 内核模块：补丁、构建脚本、绑定服务 |

---

## 不入库的部分：换机部署前必须准备

仓库里是全部源码和系统配置。下面这些**不在仓库里**，新装一套时要另外准备。

### 1. `link.key`：ARM↔LubanCat 链路 HMAC 密钥（必需）

32 字节随机数，两端必须是同一份，分别放在各自的程序目录下。生成一次、两边拷同一份：

```sh
head -c 32 /dev/urandom > link.key
chmod 600 link.key
# 放到 ARM ~/piper_teleop_cat/link.key 和 LubanCat /home/cat/piper_wired_node/link.key
```

长度不是 32 字节会直接报 `Invalid link key`（`wired_common.key_bytes`）。

### 2. `piper_uvc`：加深 USB 接收队列的 UVC 驱动（必需，源码已入库）

`piper-cat-video.service.d/80-require-patched-uvc.conf` 设了 `PIPER_RGB_DRIVER=piper_uvc`，
`wired_video_node.factory_identities()` 会等三台相机的 `:1.3`（RGB）接口都绑定到这个驱动才继续，
否则报"等待 LubanCat 相机绑定修复驱动超时"。

**它是什么**：LubanCat 内核自带的 `uvcvideo` 驱动改名而来，只改了两处实质内容：

- 720p30 的 USB 接收队列从默认 5 个 URB 加深到 17 个。三路 720p30 的 D435i RGB 流
  挂在同一个 RK3588 xHCI 控制器上，URB 回收一旦晚一点就会丢帧；其余采集模式仍用默认深度。
- 只绑定 D435i 的 RGB 控制接口（`8086:0b3a`，接口 3），并且不注册模块别名，
  所以其他 UVC 设备照常由内核自带的 `uvcvideo` 驱动。

**源码与构建**：`cat/uvc-driver/`。补丁是针对 LubanCat 内核某个固定 commit 的 12 个上游文件，
构建脚本会按 sha256 校验后再打补丁，确保上游文件没有悄悄变动。

```sh
cd cat/uvc-driver && ./build_piper_uvc.sh      # 产出 build/piper_uvc.ko
```

下载上游源码需要外网，LubanCat 本机没有外网：可以在有外网的机器上先跑一次、
把 `cat/uvc-driver/upstream/` 整个拷到 LubanCat，再在 LubanCat 上编译（需要对应内核头）。
安装步骤写在脚本开头的注释里。

`cameras.json` 是运行时状态不是配置：`camera_bindings.py` 自己探测端口、角色、序列号和
设备号后写入，所以不入库。

不想用它时，把那个 drop-in 删掉即可退回内核自带的 `uvcvideo`（相机识别会走通用路径，
但 720p 三路同时采集可能重新出现丢帧）。

### 3. ARM `/etc/piper-cat/`：数据盘挂载凭据（必需）

`piper-cat-storage-launch` 读取这三个文件，都是每套设备各自生成，不入库：

| 文件 | 内容 |
|---|---|
| `storage_key` | 挂载 LubanCat 数据目录用的 SSH 私钥 |
| `storage_known_hosts` | 对应的 LubanCat 主机公钥 |
| `storage_transport` | 当前链路（`ethernet` / `usb_rndis`），由 `piper-cat-storage-transport` 写入 |

### 4. 构建产物（可重建，不入库）

| 产物 | 重建方式 |
|---|---|
| LubanCat `v4l2_capture` | `cat/piper_wired_node/build_v4l2_capture.sh` |
| `tools/realsense_sdk/` | 按 `tools/realsense_sdk_wheel.json` 的 URL 下载 wheel（校验 sha256），再跑 `tools/unpack_realsense_sdk.py` |
| ARM Python 环境 | `/home/arm/piper_teleop/.venv-py310`，依赖清单尚未记录；至少需要 numpy、h5py、Pillow、python-can、tkinter |

### 5. 诊断监控（可选，采集本身不依赖）

排查掉帧和控制延迟时用的被动监控不在本仓库：LubanCat `/opt/piper-camera-monitor/`
（`piper-cat-camera-monitor.service`），ARM `/usr/local/libexec/piper-camera-monitor/`
（`piper-camera-monitor-arm`、`piper-control-wire`、`piper-arm-control-phases` 三个服务）。
每条录制的质检 `*.quality.json` 由 `recorder.inspect_quality()` 生成，与这些工具无关。

---

## 数据迁移（LubanCat → ARM）：停采后再迁

录制中迁移数据会让三路相机同时漏帧、写盘延迟从 ~0.2 s 涨到 1–2 s（2026-12-08 实测）。
流程、脚本（`migrate.py` / `connect.sh` / `check_capture.sh`）和排查方法见
[`skills/piper-cat-data-transfer/SKILL.md`](skills/piper-cat-data-transfer/SKILL.md)
（也是 Claude Code skill：复制到 `~/.claude/skills/piper-cat-data-transfer/` 即可用）。

## 2026-12-03 掉帧 / 控制延迟排查与修复

整条采集链路一共查出 4 个问题，修复后相机不再掉帧，控制间隔和命令往返也都稳定在低位。

### 1. 录制开始时三路相机同时卡顿（Python 全量 GC）

- **现象**：开始录制的瞬间，三路相机同时出现约 40 ms 的到达间隔。
- **原因**：一次完整的 Python GC 在 A55 小核上要约 43 ms。期间所有读帧线程都拿不到 GIL。
- **修复**：
  - `preview_service.py`：进入服务循环前先 `gc.collect(); gc.freeze()`，把启动期创建的对象移出 GC 扫描范围。
  - `recorder.py`：每条录完、文件关闭后，在已知的空闲时刻主动执行一次 `gc.collect()`，不让 GC 落到下一次 START 上。

### 2. 录制中三路相机偶发同时卡 40–120 ms（page cache 挤掉代码页）

- **现象**：录制过程中三路相机会同时卡住 40–120 ms，而这时 CPU 是空闲的。
- **原因**：录制以约 25 MB/s 的速度往 eMMC 写 HDF5，写过的数据页留在 page cache 里，会把 python、libjpeg、libc 的代码页挤出内存。下一帧再执行到这些代码时触发 major fault，只能排在 eMMC 写队列后面等。证据：`workingset_refault_file` 高达 278 万，allocstall 112 次。
- **修复**：
  - `recorder.py` 新增 `_sync_episode_file()`：每秒 fsync 之后用 `POSIX_FADV_DONTNEED` 丢掉已经落盘的页。
  - `preview_service.py`：`mlockall`，并把 `v4l2_capture`、libjpeg、libc、ld.so 的代码页 mmap 后 mlock，共约 2 MB。
  - systemd drop-in：`LimitMEMLOCK=infinity`；相机服务固定在 A76 大核 `CPUAffinity=4 5 6 7`。
  - sysctl：`vm.swappiness=10`、`vm.min_free_kbytes=65536`、`vm.watermark_scale_factor=100`。
  - 相机 xHCI 中断固定到 CPU6（`piper-cat-camera-irq.service`）。
- **结果**：连续 12 次 300 秒 720p 压测全部 0 间隔、0 漏帧；refault 从每次数万降到 12 次合计约 80。

### 3. 控制命令到 LubanCat 被延迟 10–27 ms（eMMC 写派发压住 USB 网卡收包）

- **现象**：质检报"控制样本间隔异常"。ARM 侧抓包确认命令按时发出，LubanCat 侧抓包却晚 12–20 ms 才收到；回程正常。
- **原因**：内核是 `CONFIG_PREEMPT_VOLUNTARY`，并且没有编进 `PREEMPT_DYNAMIC`，不支持在内核态抢占。
  - 录制写盘时，`kworker/0:1H` 在 CPU0 上连续派发 512 KB 的 eMMC 写请求达 10 ms 以上。
  - USB 网卡（dwc3）的中断线程虽然是 SCHED_FIFO 50，也在 CPU0 上，被唤醒后 need-resched 一直置位，却抢不进去。
  - ftrace 记录：dwc3 硬中断在 t=14.06 ms 到达，中断线程到 t=24.10 ms 才运行。
- **修复**（`piper-cat-net-irq.service`）：
  - dwc3 中断移到 CPU3。
  - mmc0 中断移到 CPU1。
  - unbound workqueue 的 cpumask 设为 `f3`，不进 CPU2/3。
- **结果**：用 25 MB/s 写盘加每秒 fsync 模拟录制，同时跑 200 Hz 探测包。超过 9 ms 的到达间隔从 16 次（5 分钟）降到 0 次（10 分钟，约 12 万包）。

### 4. LubanCat 控制端点被唤醒后排队 7–10 ms；ARM 控制线程抢不到 GIL

- **LubanCat 侧**
  - **原因**：`wired_node` 是普通优先级。被唤醒时，同核上的 `camera_bindings.py watch` 正在内核态连续跑约 9 ms，无法被抢占，`wired_node` 只能等它让出。
  - **修复**：
    - `wired_node` 主进程独占 CPU2，并设为 SCHED_FIFO 40（`piper-cat-node-rt`，由 drop-in 的 `ExecStartPost` 调用）。
    - 看门狗子进程放 CPU3：它和主进程共用 `state.lock`，同核会被实时主进程饿死，造成优先级反转。
    - systemd 默认 `CPUAffinity=0 1 3-7`，其余用户进程和可迁移的内核线程都不进 CPU2。
- **ARM 侧**
  - **原因**：`tracking_check` 只需约 1 ms CPU，墙钟却达 13–17 ms，期间主动让出 CPU 28–45 次。这是 GIL 车队效应：`switchinterval=1 ms` 时，控制线程每次被界面或预览线程抢走 GIL，都要等满 1 ms 才能强制拿回来。
  - **修复**：`teleop.py` 中 `sys.setswitchinterval(.0001)`。
  - **基准**：同样的模拟负载下，控制计算的最坏墙钟从 21 ms 降到 8.6 ms，超过 10 ms 的次数从 389 次降到 0。

### 修复后实测（真实采集界面，跟随中，每条 60 秒）

| 条目 | 质检问题 | 控制间隔最大 | ACK 往返最大 | 相机间隔 / 漏帧 | 帧延迟最大 |
|---|---|---|---|---|---|
| 506 | 无 | 9.43 ms | 4.94 ms | 0 / 0 | 62.1 ms |
| 507 | 无 | 9.91 ms | 2.93 ms | 0 / 0 | 51.1 ms |
| 508 | 无 | 9.28 ms | 3.51 ms | 0 / 0 | 52.1 ms |
| 509 | 无 | 9.18 ms | 3.29 ms | 0 / 0 | 49.9 ms |
| 510 | 无 | 10.74 ms | 5.22 ms | 0 / 0 | 47.1 ms |
| 511 | 无 | 8.99 ms | 2.99 ms | 0 / 0 | 51.5 ms |

修复前：控制间隔最大 14–24 ms，ACK 往返最大 12–22 ms；生产录制中约 3% 的条目报"控制样本间隔异常"，约 1/14 的条目出现相机掉帧。

相机帧延迟的下限约 41 ms：UVC 时间戳取的是一帧的第一个包，这里包含整帧 USB 传输的约 32 ms，再加上约 9 ms 的 JPEG 编码。

## 2026-12-04 相机读取 GIL 争用；JPEG 改用 RK3588 硬件编码器

### 5. 偶发相机到达间隔（Python 读帧线程抢 GIL）

- **现象**：连录 20 条中出现 1 次两路相机同时有到达间隔，帧延迟最大 79–84 ms。
- **原因**：`preview_service` 里三个读管道线程、录制线程和预览线程共用一把 GIL，默认切换间隔是 5 ms。管道只有 64 KiB，只装得下 1/4 帧 720p JPEG，所以每帧要读 4–5 次，每次都要重新抢 GIL。读得慢时管道写满，编码进程就被堵住。
- **修复**：`sys.setswitchinterval(.0005)`；用 `F_SETPIPE_SZ` 把编码输出管道加大到 1 MiB。
- **结果**：真实界面连录 20×60 秒，0 到达间隔，帧延迟最大 44–64 ms。写管道阶段 p99.9 从 7.7 ms 降到 2.3 ms。

### 6. JPEG：去掉 RGB 来回转换，改用硬件编码器（MPP）

- **原流程**：YUYV（BT.601 有限范围）→ RGB → libjpeg 再转回 YCbCr，q95，每帧约 9.3 ms，三路合计约占 0.7 个 A76 核。
- **新流程**（`v4l2_capture.c`）：
  - 从驱动缓冲区拷出时，用 NEON 一步把有限范围扩展到 JFIF 全范围，直接写进硬件编码器的输入缓冲区。数值与原流程经 RGB 中转后得到的一致。
  - 由 RK3588 JPEG 编码器（`jpege-core`，经 MPP）用 q95 编码，三路相机各占一个硬件核。
  - 如果硬件不可用、出错或超时，自动改用 libjpeg，同样直接输入 YCbCr。设置 `PIPER_JPEG_ENCODER=software` 可以强制使用软件编码。
  - 启动日志中 `output=jpeg95-rk3588-hardware` 表示正在使用硬件编码。
- **实测**（720p，每帧）：

  | | 拷贝＋范围扩展 | 编码 | CPU |
  |---|---|---|---|
  | 原 RGB + libjpeg | — | 约 9.3 ms | 约 9 ms |
  | libjpeg 直接输入 YCbCr | 0.6 ms | 7.4–7.9 ms | 约 8 ms |
  | 硬件 MPP | 0.6 ms | 6.9 ms（纯硬件 6.4 ms） | 约 0.6 ms |

- **画质**：量化表与原流程相同（q95），色度采样都是 4:2:0。解码后与原流程平均相差 0.5 个灰阶，99.9% 的像素相差 ≤3，没有色偏。相对源图的 PSNR 为 48.3–49.0 dB（原流程 49.0–49.9 dB），文件大 1.3%。
- **硬件频率上限**：设备树要求 594 MHz，但时钟链路是 `aclk_jpeg_encoderN ← aclk_vdpu_low_root`（只能在 400M/200M/100M/24M 之间选择）`← clk_400m_src = GPLL/3 = 396 MHz`。`clk_400m_src` 同时给中心/顶层总线、PMU、NPU、VOP、CSI 供时钟，不能为编码器单独提频。
- **构建**：在 LubanCat 上运行 `cat/piper_wired_node/build_v4l2_capture.sh`（说明见脚本开头），然后在 ARM 界面关闭时重启 `piper-cat-video`。
- **结果**（真实界面连录 20×60 秒）：0 到达间隔，帧延迟最大 41–47 ms。拍摄到写完的总延迟 p50 / p99.9 / 最大为 39.5 / 41.1 / 43.9 ms，硬件编码前是 41.3 / 48.4 / 57.9 ms。

### 7. ARM 控制周期偶发 15–16 ms：GIL 交接顺序；内核态任务压住实时线程

- **A. 开始录制那一刻抢 GIL**
  - **现象**：按 Return 开始录制时，有一次控制周期达到 16.3 ms。
  - **原因**：界面主线程、预览接收线程、ACK 线程和控制线程按 0.1 ms 的间隔轮流持有 GIL，控制线程 1.9 ms 的计算被拉长到 9 ms。
  - **修复**：控制线程和 ACK 线程启动时调用 `control_timing.request_realtime()`，把自己的线程号登记到 `/dev/shm/piper-rt-threads/`。root 服务 `piper-arm-rt` 把它们设为 SCHED_FIFO 20 / 19，并加上 reset-on-fork，让它们创建的子线程保持普通优先级。只处理 arm 用户 `teleop.py` 进程中登记过的线程。Linux 释放 GIL 时会优先唤醒实时线程。
  - **基准**：模拟开始录制时的负载，控制一步的 p99 从 11.7 ms 降到 6.8 ms，超过 10 ms 的次数从 64–79 次降到 0–1 次。
  - 线程名会被子线程继承，所以按线程号登记，不靠线程名识别。
- **B. 实时线程被唤醒后上不了 CPU**
  - **现象**：录制中有一次控制周期 15.5 ms，质检报"控制样本间隔异常"。
  - **原因**：控制线程被准时唤醒，但所在 CPU 上正在运行诊断监控 `monitor.py` 调用的 `ss -Htin`，它在内核里遍历 TCP 表。内核处于 voluntary 抢占模式，实时线程只能等它让出 CPU，累计晚了约 7 ms。
  - **修复**：ARM 内核（Ubuntu 6.8）带有 `PREEMPT_DYNAMIC`，由 `piper-arm-preempt.service` 开机时切到 `full` 抢占模式。
  - **实测**（同一 CPU 上 nice 10 的 `ss` 连续运行，测 SCHED_FIFO 线程每 1 ms 唤醒一次的延迟）：voluntary 下 p99 1.8 ms、最大 2.6 ms；full 下 p99 16 µs、最大 43 µs。
  - LubanCat 的内核没有 `PREEMPT_DYNAMIC`，所以那边用独占 CPU 的方式解决（见第 4 节）。

### 2026-12-04 最终验证（真实界面，跟随中，连录 20×60 秒，ep608–627）

全部配置生效后：20 条质检全部无问题；三路相机 0 到达间隔、0 漏帧，帧延迟最大 41.9–46.1 ms；控制间隔最大 8.8–10.5 ms（阈值 15 ms）；ACK 往返最大 2.5–4.8 ms；ARM 慢周期触发跟踪（>15 ms）全程 0 次。

---

## 部署 `cat/system-config/` 到 LubanCat

```sh
sudo cp -r cat/system-config/etc/* /etc/
sudo cp cat/system-config/usr/local/sbin/* /usr/local/sbin/
sudo chmod 755 /usr/local/sbin/piper-cat-* /usr/local/sbin/piper-wired-can-up.py
sudo systemctl daemon-reload
sudo sysctl --system
sudo systemctl enable --now piper-cat-camera-irq piper-cat-net-irq
sudo systemctl enable --now piper-cat-node piper-cat-video
sudo reboot   # system.conf.d 的 CPUAffinity 需要重启后才对所有进程生效
```

检查是否生效：

```sh
grep -E "dwc3|mmc0|xhci" /proc/interrupts      # 计数应分别落在 CPU3 / CPU1 / CPU6
chrt -p $(systemctl show -p MainPID --value piper-cat-node)    # 应为 SCHED_FIFO 40
journalctl -u piper-cat-video -b | grep "memory locked"
```

## 部署 `arm/system-config/` 到 ARM

```sh
sudo install -m 755 arm/system-config/usr/local/sbin/* /usr/local/sbin/
sudo install -m 644 arm/system-config/etc/systemd/system/*.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now piper-arm-rt piper-arm-preempt piper-cat-storage
```

`piper-cat-storage` 还需要先准备好 `/etc/piper-cat/`（见上文"不入库的部分"第 3 节）。

检查是否生效（采集界面启动跟随后）：

```sh
sudo cat /sys/kernel/debug/sched/preempt     # 应为 "none voluntary (full)"
journalctl -u piper-arm-rt -n 2              # control / ack 线程 -> SCHED_FIFO 20 / 19
```
