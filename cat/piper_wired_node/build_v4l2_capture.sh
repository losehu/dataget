#!/bin/sh
# Build v4l2_capture on the LubanCat (Ubuntu 22.04 arm64, RK3588).
# Needs gcc, librockchip-mpp-dev and libjpeg-turbo8.  The libjpeg headers come from
# libjpeg-turbo8-dev; if that package is not installed, unpack the matching .deb
# (libjpeg-turbo8-dev_2.1.2-0ubuntu1_arm64.deb from ports.ubuntu.com) here:
#     dpkg-deb -x libjpeg-turbo8-dev_2.1.2-0ubuntu1_arm64.deb jpegdev
# Self-test on a studio-range YUYV frame (times hardware and libjpeg, writes both):
#     ./v4l2_capture --encode-test frame.yuyv 1280 720 100 /tmp/out
set -eu
cd "$(dirname "$0")"
INCLUDE=""
[ -f /usr/include/jpeglib.h ] || INCLUDE="-Ijpegdev/usr/include -Ijpegdev/usr/include/aarch64-linux-gnu"
# shellcheck disable=SC2086
gcc -O2 -Wall -Wextra -DPIPER_MPP $INCLUDE v4l2_capture.c -o v4l2_capture.new \
    /usr/lib/aarch64-linux-gnu/libjpeg.so.8 -lrockchip_mpp
mv -f v4l2_capture.new v4l2_capture
echo "built $(pwd)/v4l2_capture; restart piper-cat-video (with the ARM UI closed) so its code pages are locked"
