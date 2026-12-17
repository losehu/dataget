# 首装依赖与离线包

目标是让联网的 ARM 主机代替无法访问公网的 LubanCat 下载文件。命令均在同一版完整仓库的根目录执行，使用系统 Python。示例用可移动介质挂载点 `/media/usb`，也可以把文件经已核验身份的 SSH 通道传输。所有目录参数使用绝对路径。

| 角色 | 支持的系统 | 构建位置 |
| --- | --- | --- |
| `arm` | x86_64 主机，Ubuntu 22.04 或 24.04 | ARM 主机，Python 3.10 虚拟环境 |
| `cat` | RK3588 LubanCat，arm64，厂商 Ubuntu 22.04 或 Debian 11 | Cat 本机。DCXIN 用系统 UVC，D435i 仅支持 Ubuntu，需当前内核的头文件编译驱动 |

## 选择直连方式

在联网 ARM 上打开部署助手，选择「采集链路」并点击「制作离线包」。两端离线安装时用 `./install.sh --offline-dir /media/usb/piper-deps` 打开同一助手，选择对应链路。依赖包不包含网卡身份和密钥，安装时会核对设备并配对。

- 使用**千兆网线**时，选择直连 Cat 的 ARM 专用网口，确认显示 1000 Mbps。正式部署会自动配置 ARM `192.168.1.1/24`、Cat `192.168.1.3/24`，原网线重装复用配对。保留 Wi-Fi 上网，勿选带默认路由的网口。三路 DCXIN 也可按[终端部署示例](README.md#ssh-install)使用 `--headless --ethernet enp2s0`，再加 `--offline-dir /media/usb/piper-deps`。替换实际网口名，勿同时传入 `--host` 或 `--direct`。
- 使用默认的 **USB RNDIS** 时，接通 USB 3 OTG 数据线。首次开通 RNDIS 可选择临时管理网口，或填写 Cat 已有管理地址。
- 如果还要配对 **80 MHz 独立热点**，制作离线包前先在「添加 WiFi / USB」中选择主机独立热点和 80 MHz。主机将缺少的 `hostapd`、`iw` 及其依赖放进 `arm/ap80/`，将缺少的 `usb-modeswitch` 及其依赖单独放进 `arm/ap80/aic/`。两组文件均由 `arm/manifest.json` 校验。完整安装和「仅升级采集并添加链路」都会在配置热点前检查工具。仅当主机检测到 AIC8800D80 无线网卡且缺少 `/usr/sbin/usb_modeswitch` 时才安装后一组。该工具用于切换 USB 工作模式，主机仍需安装与内核匹配的无线驱动。

Debian 11 请先接上 DCXIN。若厂商镜像没有 Bullseye 的 arm64 基础包索引，请在联网 ARM 的部署助手中制作离线包。助手代取签名索引，由 Cat 在临时目录用系统 Debian 密钥环验证，不改系统软件源。单独在离线 Cat 上执行下文的 `plan` 仍需要本机索引。

对禁用 `CONFIG_CAN_GS_USB` 的 5.10.160 厂商内核，离线包会附带校验过 SHA256 的同版 `gs_usb.c`。Cat 需要匹配的完整内核头和 `Module.symvers`，在临时副本中构建驱动。DCXIN 透传 MJPEG，Debian 使用 `libjpeg62-turbo-dev`，无需 JPEG 编码用的 MPP 开发库。

两种采集链路的三路 DCXIN 在 1280×720、30 fps 下都使用 Cat 的 GStreamer MPP 插件硬编 H.265。安装后可用 Cat 普通账户执行 `python3 -I -B ~/piper_wired_node/tools/check_mpp_hevc.py --profile ethernet`，USB 模式改用 `--profile usb_rndis`。程序合成三路 JPEG，硬编后写入临时 HDF5，再用 FFmpeg 逐帧解码检查。此测试不打开相机或 CAN，也不测试网线。

两端都要有可启动系统、Python 3、APT、dpkg 和管理员权限。首装介质需同时携带**完整项目源码**和**对应目标机的依赖目录**。依赖包不包含操作系统、USB gadget 固件、SSH 凭据、机器人标定或运行数据。尚未配置 RNDIS 的新板可在本机终端或串口上先导出清单，用移动介质传输。如果使用安装向导远程部署，需先让 ARM 能通过有线链路登录 Cat。

## 一、用 Cat 的清单在联网 ARM 上制包

1. 在离线 Cat 上导出计划。此操作只使用本机已安装包状态和本机 APT 索引，不更新软件源、不安装任何包。

   ```bash
   mkdir -p /media/usb/piper-plan
   /usr/bin/python3 -m deploy.deps plan --role cat \
       --output /media/usb/piper-plan/cat.json
   ```

   记录命令输出的 `plan SHA256`。清单包含目标内核、系统版本、架构、依赖名和缺少的 deb 下载地址及 SHA256。若配置了私有软件源，按私有配置管理清单。

   如果 APT 找不到 `librockchip-mpp-dev`、DCXIN 的 `gstreamer1.0-rockchip1` 或 D435i 与 `uname -r` 匹配的内核头，将厂商提供并验证过的 arm64 或 all 架构 deb 连同对应运行库放入独立的 `/media/usb/vendor-cat/`。将 `--deb-dir /media/usb/vendor-cat` 同时追加到本步骤和下一步的命令。脚本会请求安装该目录顶层的所有 deb，请只放本机需要的软件包。若当前系统已有匹配的 `/lib/modules/$(uname -r)/build/Makefile`，无需再下载内核头。

   连接 DCXIN 后重新生成离线清单。安装器会加入 `gstreamer1.0-tools`、`gstreamer1.0-rockchip1` 及 `gstreamer1.0-plugins-base`、`gstreamer1.0-plugins-good` 和 `gstreamer1.0-plugins-bad`。升级前的离线包如果缺少这些依赖名，安装器会要求重新制包。

   Cat 的 `/usr/bin/ffmpeg` 和 `/usr/bin/ffprobe` 都已可执行时，安装器会保留这两个程序，包括厂商直接安装的版本。请勿另加 `ffmpeg` 的 deb。缺少工具时，清单会加入 Ubuntu 的 `ffmpeg` 包。制包后如果这两项工具的安装状态变化，请重新生成清单和安装包。

2. 将介质接入联网 ARM。对照 Cat 显示的摘要，再运行下载。

   ```bash
   sha256sum /media/usb/piper-plan/cat.json
   /usr/bin/python3 -m deploy.deps bundle --role cat \
       --plan /media/usb/piper-plan/cat.json \
       --offline-dir /media/usb/piper-deps
   ```

   ARM 按 Cat 指定的版本和架构下载，不会在 ARM 上安装这些 deb。请在制作清单前接好所有相机。DCXIN 走原生 MJPEG，不需要专用内核模块和 RealSense SDK。D435i 会下载固定版本的 SDK wheel 和 12 个 UVC 上游源文件。更换相机系列后要重新生成 Cat 的离线包。供应商 deb 通过文件名及 SHA256 与计划核对。全部下载完成后生成 `/media/usb/piper-deps/cat/manifest.json`，请把输出的 **manifest.json SHA256** 单独保存。已有 `cat/` 不会被覆盖，重新打包时请换新目录。

3. 将整个 `piper-deps/cat/` 连同完整源码带回 Cat。给安装向导的离线包路径填写父目录 `/media/usb/piper-deps`。Cat 端 CLI 执行时也要使用该目录在 **Cat 本机**的实际路径。仅需安装系统依赖时，在 Cat 上执行以下命令，并把摘要变量换成制包机保存的值。

   ```bash
   CAT_SHA256='替换成制包机显示的64位摘要'
   sudo /usr/bin/python3 -m deploy.deps bootstrap --role cat \
       --offline-dir /media/usb/piper-deps --offline --manifest-sha256 "$CAT_SHA256"
   ```

   正常向导会在准备阶段安装依赖。已能登录 Cat 时可跳过单独的 `bootstrap`。离线安装不再传入 `--deb-dir`，所需厂商包已经随离线包复制。

### 清单导出或下载失败

- `Unable to locate package` 通常说明 Cat 镜像没有完整的 APT 索引，或厂商源没有对应版本。可以在目标系统临时联网执行 `sudo apt-get update` 后重新导出，也可以通过受信任的同版镜像提供匹配的索引或一整套缺少的本地 deb，并使用 `--deb-dir`。仅凭一台联网的 x86 主机，无法推断厂商内核头和板上已安装的包。
- 下载报 404 或校验失败时，请更新目标系统的索引并重新导出。不要手工替换为其他版本的文件。离线包是相对于目标镜像已装包的增量，已经安装且满足要求的包通常不会再次下载。重新刷机、切换内核或更换目标主机后请重新导出。
- 缺少 BSP、SDK、驱动源或所需 wheel 时会停止。请保留终端中的包名或报错路径，以便补齐后重试。

## 二、ARM 首装和 ARM 离线包

若 ARM 能联网，首次打开安装界面前可先装系统 GUI 和其他系统依赖。该命令还会验证系统 Python 能导入 Tk 和 PIL.ImageTk。

```bash
sudo /usr/bin/python3 -m deploy.deps bootstrap --role arm --offline-dir /var/cache/piper-deps
```

若 ARM 也离线，在**目标 ARM** 导出清单，在另一台具备 Python 3 和 pip 的联网 Linux x86_64 机器上制包。两种角色可以共用同一父目录。

```bash
# 目标 ARM
mkdir -p /media/usb/piper-plan
/usr/bin/python3 -m deploy.deps plan --role arm --output /media/usb/piper-plan/arm.json

# 联网的 Linux x86_64 制包机
sha256sum /media/usb/piper-plan/arm.json
/usr/bin/python3 -m deploy.deps bundle --role arm \
    --plan /media/usb/piper-plan/arm.json --offline-dir /media/usb/piper-deps

# 回到目标 ARM
ARM_SHA256='替换成ARM制包时显示的64位摘要'
sudo /usr/bin/python3 -m deploy.deps bootstrap --role arm \
    --offline-dir /media/usb/piper-deps --offline --manifest-sha256 "$ARM_SHA256"
```

系统包包含 `python3-tk`、`python3-pil`、`python3-pil.imagetk`、`openssh-client`、SSHFS、网络及 USB 工具。采集环境另按 `arm/requirements.txt` 下载 CPython 3.10 的二进制 wheel。Ubuntu 24.04 缺少 Python 3.10 时会额外下载官方 CPython 3.10.18 源码和构建依赖，准备阶段安装到 `/opt/piper-python/3.10.18`。系统 Python 不会被替换。

通过命令行制作包含 80 MHz 热点工具的包时，把上面的 ARM 清单导出命令换成以下命令。后续 `bundle --plan` 会自动读取这项选择。

```bash
/usr/bin/python3 -m deploy.deps plan --role arm --wifi-ap80 --output /media/usb/piper-plan/arm.json
```

直接在目标 ARM 上运行 `bundle` 且不传 `--plan` 时，加上 `--wifi-ap80` 即可。首次启动界面的 `bootstrap` 仅安装基础依赖。选择 80 MHz 独立热点后，部署助手会按需安装热点工具。如果当前网卡所需工具已经齐备，仍可沿用适配本机的旧包。如果缺少工具，且离线包没有对应的 deb，请在目标机重新生成清单和离线包。仅部署有线、使用现有 WiFi 或同卡并发热点时，无需为本项重做离线包。

## 三、直接调用依赖准备模块

通常由安装向导负责下列步骤。手动检查依赖或构建时，先暂存对应角色的项目源码。以下示例在 Cat 上执行，`CAT_SHA256` 沿用第一节的值。

```bash
STAGE=$(sudo mktemp -d /var/tmp/piper-stage.XXXXXXXX)
sudo /usr/bin/python3 -c 'from deploy.layout import stage_sources; from pathlib import Path; import sys; stage_sources("cat", Path(sys.argv[1]))' "$STAGE"
sudo /usr/bin/python3 -m deploy.deps prepare --role cat --user cat --destination "$STAGE" \
    --offline-dir /media/usb/piper-deps --offline --manifest-sha256 "$CAT_SHA256"
```

`--user cat` 指运行视频服务的普通账户。账户名不同时请替换，图形助手会自动使用部署账户。ARM 端同样使用新暂存目录。

```bash
STAGE=$(sudo mktemp -d /var/tmp/piper-stage.XXXXXXXX)
sudo /usr/bin/python3 -c 'from deploy.layout import stage_sources; from pathlib import Path; import sys; stage_sources("arm", Path(sys.argv[1]))' "$STAGE"
sudo /usr/bin/python3 -m deploy.deps prepare --role arm --user arm --home /home/arm \
    --destination "$STAGE" --offline-dir /media/usb/piper-deps --offline --manifest-sha256 "$ARM_SHA256"
```

目标机可联网时，去掉 `--offline` 和 `--manifest-sha256 "$..."`，将 `--offline-dir` 指向本机可写的临时下载目录。联网准备会执行 APT 更新、安装并下载所需资源，不会顺带生成可复用的离线包。联网时也可以通过 `--deb-dir` 补齐厂商软件包。

- Cat 使用系统 Python。DCXIN 完整安装会以视频服务账户和 `video` 附加组验证 `/dev/mpp_service` 读写权限与 `gst-launch-1.0`。安装器逐项运行 `gst-inspect-1.0`，检查 `fdsrc`、`jpegparse`、`capssetter`、`mppjpegdec`、`mpph265enc`、`h265parse`、`fdsink`。D435i 按原流程检查 RealSense SDK、原生 HDF5 绑定及内核模块版本，编译 `piper_uvc.ko`。
- H.265 由 GStreamer 的 MPP 插件硬编。FFmpeg 只做 `-c:v copy` 重封装和全范围标记修正，普通 Ubuntu 版即可。预检要求 `ffmpeg -hide_banner -bsfs` 包含 `hevc_metadata`，并验证 `ffprobe -version`。在 Cat 仓库根目录可以单独运行 `sudo /usr/bin/python3 -B -c "from deploy.deps import check_cat_hevc; check_cat_hevc('cat')"` 复核本节的硬编依赖，账户名按实际修改。该命令不会安装软件包。
- 两类相机都构建 `v4l2_capture` 和三个监控程序，检查 MPP 和 JPEG 的动态链接。安装器根据 `system_files()` 的路径和权限安装暂存目录里的构建结果。预检不会打开相机、启动控制服务或重绑摄像头，验收时还需实际录制并核对三路帧数。
- ARM 使用普通用户权限创建独立的版本目录，验证导入、版本及 `pip check` 后发布 `~/piper_teleop_cat/.venv-py310` 软链接。若已有环境，验证通过就复用，失败则保留原目录并报告错误。
- `bootstrap` 和 `prepare` 会修改系统软件包状态。系统包、私有 Python 和新建的虚拟环境不在项目文件回退日志内。构建成功后仍需验收相机、采集链路和机械臂。

## 四、校验范围

- APT 下载依据目标机已经验证过的软件源索引，读取精确版本的 SHA256。工具不会仅依赖 `--print-uris` 可能提供的 MD5。预置厂商 deb 的来源由提供者确认。
- RealSense SDK 和 UVC 上游源码的预期摘要固定在仓库中。ARM wheel 由 pip 按固定版本要求解析，CPython 源码默认从 python.org 经 HTTPS 下载。若另有经核验的 CPython 源码 SHA256，可在制包或联网准备进程中设置 `PIPER_PYTHON_SHA256`。默认仓库没有为每个 ARM wheel 和 CPython 压缩包预置独立摘要。
- 离线安装检查角色、系统版本、架构、内核、文件集合和每个文件的 SHA256，拒绝符号链接。ARM 还会核对 `requirements.txt`。离线模式不运行 APT 更新，禁用 APT 网络源和 pip 索引，缺少驱动源文件会直接终止。
- 文件摘要只能检测相对于清单的变化。为防止整个介质及清单一并被替换，请从独立可信渠道核对制包机保存的摘要，并使用 `--manifest-sha256`。仓库源码和安装介质都必须来自可信来源。

## 五、补齐三项时的离线条件

- 已配对的 USB RNDIS 或千兆网线设备可执行 `./install.sh --supplement`。已有采集环境时直接使用两端本地程序。仅补齐不会下载系统包。
- 新版 Cat 依赖清单包含 `netcat-openbsd`，新配对工控机时要使用它。请重新制作旧版离线包。工控机数据源脚本随安装包提供，工控机需已有 SSH、ROS 2 Humble、Galileo 导航环境和厂商 SDK。配对通过现场局域网完成。
- 对时使用已配对的采集网口、系统 Python 3 和 systemd，无需公网时间服务器。请预先校准 ARM。开启 Secure Boot 的机器使用已有 Ubuntu 内核和 GRUB 工具，不随包提供替换内核或签名密钥。
