#!/bin/sh
# Build piper_uvc.ko: the LubanCat kernel's uvcvideo driver, renamed and with a
# deeper USB receive queue for 720p30 on the D435i RGB interface.
#
# Why: with the stock 5 URBs, three 720p30 RealSense RGB streams on one RK3588
# xHCI controller lost frames whenever a URB completion was late.  piper_uvc
# uses 17 URBs for exactly that mode and the stock depth for everything else,
# and binds only to the D435i RGB control interface (8086:0b3a, interface 3),
# so the in-tree uvcvideo keeps driving every other UVC device.
#
# Run it on the LubanCat (needs the matching kernel headers), or on any machine
# with the same kernel source.  Fetching the upstream files needs internet; the
# LubanCat has none, so either pre-fetch ./upstream/ elsewhere and copy it over,
# or run the whole script on a machine that can reach GitHub.
#
#     ./build_piper_uvc.sh            # fetch + patch + build -> ./build/piper_uvc.ko
#
# Install (as root, on the LubanCat):
#     install -m 600 build/piper_uvc.ko    /opt/piper-cat-rgb-uvc/piper_uvc.ko
#     install -m 600 camera_bindings.py    /opt/piper-cat-rgb-uvc/camera_bindings.py
#     install -m 644 piper-cat-rgb-uvc.service /etc/systemd/system/
#     systemctl daemon-reload && systemctl enable --now piper-cat-rgb-uvc
#
# cameras.json is state, not configuration: camera_bindings.py writes it with the
# ports, roles, serials and minors it discovers, so it is not shipped here.
set -eu
cd "$(dirname "$0")"

COMMIT=702084600d7412132ab92c93906abd2da41c9d3d
BASE="https://raw.githubusercontent.com/LubanCat/kernel/$COMMIT/drivers/media/usb/uvc"
FILES="Makefile uvc_driver.c uvc_queue.c uvc_v4l2.c uvc_video.c uvc_ctrl.c \
       uvc_status.c uvc_isight.c uvc_debugfs.c uvc_metadata.c uvc_entity.c uvcvideo.h"

mkdir -p upstream
for f in $FILES; do
    if [ ! -f "upstream/$f" ] && [ "${PIPER_OFFLINE:-0}" = 1 ]; then
        echo "Missing offline UVC source: $f" >&2
        exit 1
    fi
    [ -f "upstream/$f" ] || curl -sSfL -o "upstream/$f" "$BASE/$f"
done
# The patch applies to these exact bytes; a silent upstream change must not build.
(cd upstream && sha256sum -c ../upstream.sha256)

rm -rf build
cp -r upstream build
(cd build && patch -p1 -s < ../piper_uvc.patch)

KDIR=${KDIR:-/lib/modules/$(uname -r)/build}
[ -d "$KDIR" ] || { echo "Kernel headers not found at $KDIR; set KDIR=" >&2; exit 1; }
make -C "$KDIR" M="$PWD/build" modules

echo
echo "built $PWD/build/piper_uvc.ko"
modinfo "$PWD/build/piper_uvc.ko" 2>/dev/null | sed -n '1,3p' || true
