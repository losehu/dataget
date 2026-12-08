---
name: piper-cat-data-transfer
description: 把 LubanCat（RK3588，eMMC）上的 Piper 网线遥操采集数据安全地迁到 ARM 主机（~/采集数据归档），并排查"传数据时采集掉帧/写入变慢"。用户提到 传数据 / 拷数据 / 迁移 / 归档 / 导出采集数据 / 腾 LubanCat 空间 / migrate.py / 采集数据归档 / 边录边传，或者问"掉帧是不是传数据导致的"、"相机原始采集间隔异常/设备漏帧"出现在某条 episode 里，都要用这个 skill。
---

# LubanCat 采集数据迁移：怎么传才不影响采集

2026-12-08 实测结论：**录制时跑数据迁移会让采集掉帧、写盘变慢。** 正确做法是停采后再迁，
脚本本身（拷贝 → 两端 SHA256 → 校验后删源）是安全的，问题只在"什么时候跑"。

## 0. 拓扑（数据走哪条路）

```
Mac ──(网线共享 192.168.2.x)──> ARM arm@192.168.2.5  (x86, NVMe, ~/采集数据归档/)
                                  │  piperusb0 = USB gadget 网卡 (192.168.56.100 ↔ .1)
                                  │  /mnt/piper_cat = sshfs → cat@192.168.56.1:/home/cat/Piper网线遥操数据
                                  ▼
                               LubanCat cat@192.168.56.1  (RK3588, 58G eMMC, 3×UVC 在 xhci bus 2)
                                  /home/cat/Piper网线遥操数据/{manifest.json, raw/, discarded/}
```

- **录制本身就是 ARM 通过 `/mnt/piper_cat` 这条 sshfs 把 HDF5 写进 LubanCat eMMC 的。**
  迁移如果也从 `/mnt/piper_cat` 读，就和录制抢同一条 sftp 通道、同一块 eMMC。
- LubanCat CPU6/7 是相机核（xhci IRQ 84 绑 CPU6，三个 `v4l2_capture` 在 6/7），但 sshd/sftp
  和普通 Python 进程的亲和性是 `0,1,3-7`，会跑到相机核上。
- LubanCat 时钟是错的（比 ARM 慢约 904248 s ≈ 10 天 11 小时），对时间要换算。
- LubanCat 的 authorized_keys 都是 `command="internal-sftp"` 限制的存储钥匙，**不能用它们跑 rsync/shell**；
  shell 要用 cat 账号密码登录（经 ARM 跳，见 `scripts/connect.sh`）。

## 1. 2026-12-08 事故复盘（为什么不能边录边传）

迁移脚本 17:09:27 开始（ARM 时间），对每个文件：经 `/mnt/piper_cat` 读 → ARM 写入并算 SHA256 →
**在 LubanCat 上用 Python 把整个文件再读一遍算 SHA256** → 一致则删源。无限速、无 nice/ionice、无 CPU 限制。

| episode | 迁移状态 | frame_to_write p95 | 相机 |
|---|---|---|---|
| 760–761 | 未开始 | ~0.22 s | 正常 |
| 762 | 刚开始 | 0.54 s | 正常 |
| **763–778** | **进行中（piperusb0 ~45 MB/s，iowait ~10%）** | **1.1–1.9 s** | **763：三路同时设备漏帧 2 次** |
| 780–783 | 收尾 | ~0.6 s | 正常 |
| 784+ | 已结束 | ~0.2 s | 正常 |

- 掉帧特征：三路相机在 ~12 ms 内**同时**各丢 1 帧（采集间隔 66.7 ms），用户态 dq−cap 仍 ~32 ms 正常
  → 帧在 USB/UVC 层就丢了，是整机受扰，不是某个相机坏。之前一小时 0 丢帧。
- 控制链路不受影响（控制间隔 max 9.5 ms，0 异常）。
- 每个文件在 LubanCat eMMC 上被读 **两遍**（sftp 一遍 + 校验一遍），校验的 Python 跑在默认优先级。

## 2. 推荐做法：停采后再迁（照做即可）

1. **录完最后一条，并在采集界面把所有 pending 审核完**（accepted / 保留问题 / 作废）。
   未审核的 pending 不会被迁移（会留在 LubanCat 上，下次再迁）。
2. **不要再开始新的录制**。界面和服务可以开着，不用关。
3. 在 Mac 上建连接并跑迁移（密码通过环境变量给，不要写进文件）：
   ```bash
   cd ~/dataget/skills/piper-cat-data-transfer/scripts     # 或 ~/.claude/skills/piper-cat-data-transfer/scripts
   export ARM_PW=... CAT_PW=...
   ./connect.sh                     # 建 ARM / LubanCat 的 ssh ControlMaster（socket 在 ~/.piper-xfer/）
   python3 migrate.py | tee -a ~/.piper-xfer/migration.log
   ```
   `migrate.py` 会先检查 LubanCat `raw/` 里有没有 `*.partial.hdf5`（= 正在录制），有就拒绝运行；
   确认要强行跑才加 `--allow-while-recording`（不推荐，见第 3 节）。
   参考速度：18 GB / 48 条约 9 分钟。
4. 核对：
   - 日志最后是 `DONE <条数> <文件数> <归档目录>`；
   - `REMAIN [...]` 里只应剩 pending（未审核）、aborted 未处理或正在录的条目；
   - ARM 上归档目录里有 `manifest.json`、`SHA256.json`、`raw/`、`discarded/`；
   - LubanCat 剩余空间回升：`df -h /`。
5. 迁完再继续录。之后从 ARM 往 H100 / 移动硬盘拷，不经过 LubanCat，任何时候都可以。

迁移规则（脚本已实现，不要绕过）：
- 只搬 manifest 状态为 `accepted` / `retained_issues` / `discarded` 的条目，搬完删源；
- `pending` 只在是 `.aborted.` 文件时**只拷不删**；其它 pending 不动；
- 有 `.partial.` 文件的条目（正在录）不动；
- 删源前在 LubanCat 上复核：manifest 条目没变、文件 stat 签名没变、SHA256 与 ARM 侧一致。

## 3. 如果确实必须边录边传：要先改脚本（目前没有现成实现）

在现有 `migrate.py` 基础上需要四处改动，改完要先在**不录制时**用几条小 episode 验证：

1. **不走 `/mnt/piper_cat`**：另开一条 ssh 连接读 LubanCat，别和录制写入共用那条 sftp 通道。
2. **LubanCat 端所有读取进程降级并避开相机核**：`taskset -c 0-5 nice -n 19 ionice -c 3 …`
   （eMMC 调度器是 mq-deadline，内核 6.1，支持 idle 类）。
3. **限速 ~15 MB/s**（18 GB 约 20 分钟）。
4. **LubanCat 上每个文件只读一次**：在 LubanCat 上边读边算 SHA256 边发出，ARM 对收到的数据再算一次，
   两者一致才删源；去掉现在的第二遍全量重读。

即便如此，边录边传仍会抬高写盘延迟，优先用第 2 节。

## 4. 不要做的事

- 录制中用文件管理器 / `cp` / `rsync` 直接从 `/mnt/piper_cat` 往外拖数据（同样抢 sftp 通道和 eMMC）。
- 手工删 LubanCat 上的数据。只能由脚本在两端 SHA256 一致后删。
- 碰 `.partial.hdf5`（正在录）和未审核的 pending。
- 把密码写进脚本或提交到仓库。

## 5. 排查：某条 episode 掉帧/写入慢，是不是传数据导致的

```bash
export ARM_PW=... CAT_PW=...
./connect.sh
./check_capture.sh            # 默认看最近 ~3 小时
```
输出两部分：
- **相机设备漏帧时间表**（读 LubanCat `/var/log/piper-camera-monitor/pipeline/`，需要 sudo）：
  每次 cam0/1/2 序号跳号的时刻，同时给出 LubanCat 时间和换算后的 ARM 时间；
- **每条 episode 的 `frame_to_write_ms` p95/max 和 QC issues**（`raw/*.quality.json`）。

判断：漏帧时刻落在迁移进行期间（对照 `~/.piper-xfer/migration.log` 和归档目录名里的开始时间），
且同期 frame_to_write p95 从 ~0.2 s 涨到 1 s 以上 → 就是迁移造成的。
三路**同时**丢 1 帧且 dq−cap 正常 = 整机受扰；只有一路丢 = 查那一路相机/线缆。
现场实时看：LubanCat `top`（看 sshd / sftp 的 D 状态和 iowait）、ARM `cat /proc/net/dev | grep piperusb0` 两次相减看吞吐。

相关：仓库根 README 的"控制命令到 LubanCat 被延迟（eMMC 写派发压住 USB 网卡收包）"一节，是同一类 eMMC/USB 争用。
