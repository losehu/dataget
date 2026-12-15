#!/bin/sh
# Build on the RK3588 with gcc and the native JPEG headers (Ubuntu 22.04
# libjpeg-turbo8-dev, Debian 11 libjpeg62-turbo-dev). The default D435i build
# additionally needs librockchip-mpp-dev for YUYV-to-JPEG conversion.
# For DCXIN, use ./build_v4l2_capture.sh --dcxin. Native MJPEG comes from
# V4L2 directly. The recorder's GStreamer MPP H.265 pipeline is independent.
# For manual offline builds, unpack the matching development package here:
#     dpkg-deb -x libjpeg-turbo8-dev_2.1.2-0ubuntu1_arm64.deb jpegdev
# Self-test on a studio-range YUYV frame (times hardware and libjpeg, writes both):
#     ./v4l2_capture --encode-test frame.yuyv 1280 720 100 /tmp/out
set -eu
cd "$(dirname "$0")"
case "$#:${1-}" in
    0:) hardware_jpeg=yes ;;
    1:--dcxin) hardware_jpeg=no ;;
    *) echo "Usage: $0 [--dcxin]" >&2; exit 2 ;;
esac
set --
jpeg=-ljpeg
if [ ! -f /usr/include/jpeglib.h ]; then
    # An extracted -dev package has a dangling libjpeg.so symlink. Ask the
    # linker for that exact ABI in the system runtime library directories.
    link=jpegdev/usr/lib/aarch64-linux-gnu/libjpeg.so
    soname=$(readlink "$link" || true)
    case "${soname##*/}" in
        libjpeg.so.8|libjpeg.so.8.*) jpeg=-l:libjpeg.so.8 ;;
        libjpeg.so.62|libjpeg.so.62.*) jpeg=-l:libjpeg.so.62 ;;
        *) echo "Missing native JPEG headers and matching development package" >&2; exit 1 ;;
    esac
    set -- -Ijpegdev/usr/include -Ijpegdev/usr/include/aarch64-linux-gnu
fi
set -- "$@" v4l2_capture.c -o v4l2_capture.new "$jpeg"
if [ "$hardware_jpeg" = yes ]; then
    set -- -DPIPER_MPP "$@" -lrockchip_mpp
fi
gcc -O2 -Wall -Wextra "$@"
mv -f v4l2_capture.new v4l2_capture
echo "built $(pwd)/v4l2_capture; restart piper-cat-video (with the ARM UI closed) so its code pages are locked"
