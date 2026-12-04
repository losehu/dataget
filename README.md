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
| `cat/piper_wired_node/` | LubanCat `/home/cat/piper_wired_node/` |
| `cat/system-config/` | LubanCat 根目录 `/`（systemd、sysctl、`/usr/local/sbin` 脚本） |

`link.key`（ARM↔LubanCat 链路 HMAC 密钥）不入库，每套设备各自保存。

---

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

---

## 部署 `cat/system-config/` 到 LubanCat

```sh
sudo cp -r cat/system-config/etc/* /etc/
sudo cp cat/system-config/usr/local/sbin/* /usr/local/sbin/
sudo chmod 755 /usr/local/sbin/piper-cat-*
sudo systemctl daemon-reload
sudo sysctl --system
sudo systemctl enable --now piper-cat-camera-irq piper-cat-net-irq
sudo reboot   # system.conf.d 的 CPUAffinity 需要重启后才对所有进程生效
```

检查是否生效：

```sh
grep -E "dwc3|mmc0|xhci" /proc/interrupts      # 计数应分别落在 CPU3 / CPU1 / CPU6
chrt -p $(systemctl show -p MainPID --value piper-cat-node)    # 应为 SCHED_FIFO 40
journalctl -u piper-cat-video -b | grep "memory locked"
```
