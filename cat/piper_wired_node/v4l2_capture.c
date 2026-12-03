/* SPDX-License-Identifier: MIT
 * Minimal dependency-free Linux V4L2 YUYV capture. No robot control path.
 */
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include <jpeglib.h>
#if defined(__aarch64__) && defined(__ARM_NEON)
#include <arm_neon.h>
#define PIPER_NEON_COLOR
#endif
static void fail(const char *name);

static double monotonic(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0) fail("clock_gettime");
    return now.tv_sec + now.tv_nsec / 1000000000.0;
}

static unsigned char clip(int x) { return x < 0 ? 0 : x > 255 ? 255 : (unsigned char)x; }

static void rgb_pair(const unsigned char *src, unsigned char *out) {
    int u = src[1]-128, v = src[3]-128;
    for (unsigned i = 0; i < 2; ++i) {
        int y = src[2*i]-16;
        if (y < 0) y = 0;
        y *= 298;
        out[3*i] = clip((y+409*v+128)>>8);
        out[3*i+1] = clip((y-100*u-208*v+128)>>8);
        out[3*i+2] = clip((y+516*u+128)>>8);
    }
}

#ifdef PIPER_NEON_COLOR
static uint8x8_t pack_rgb(int32x4_t lo, int32x4_t hi, int32x4_t chroma_lo, int32x4_t chroma_hi) {
    return vqmovun_s16(vcombine_s16(vshrn_n_s32(vaddq_s32(lo, chroma_lo), 8),
                                    vshrn_n_s32(vaddq_s32(hi, chroma_hi), 8)));
}

static uint8x16_t interleave(uint8x8_t even, uint8x8_t odd) {
    uint8x8x2_t zipped = vzip_u8(even, odd);
    return vcombine_u8(zipped.val[0], zipped.val[1]);
}

static void rgb_sixteen(const unsigned char *src, unsigned char *out) {
    uint8x8x4_t pairs = vld4_u8(src);
    uint8x8_t black = vdup_n_u8(16);
    uint8x8_t neutral = vdup_n_u8(128);
    int16x8_t y0 = vreinterpretq_s16_u16(vmovl_u8(vqsub_u8(pairs.val[0], black)));
    int16x8_t y1 = vreinterpretq_s16_u16(vmovl_u8(vqsub_u8(pairs.val[2], black)));
    int16x8_t u = vreinterpretq_s16_u16(vsubl_u8(pairs.val[1], neutral));
    int16x8_t v = vreinterpretq_s16_u16(vsubl_u8(pairs.val[3], neutral));
    int16x4_t ul = vget_low_s16(u), uh = vget_high_s16(u);
    int16x4_t vl = vget_low_s16(v), vh = vget_high_s16(v);
    int32x4_t rounding = vdupq_n_s32(128);
    int32x4_t y0l = vmlal_n_s16(rounding, vget_low_s16(y0), 298);
    int32x4_t y0h = vmlal_n_s16(rounding, vget_high_s16(y0), 298);
    int32x4_t y1l = vmlal_n_s16(rounding, vget_low_s16(y1), 298);
    int32x4_t y1h = vmlal_n_s16(rounding, vget_high_s16(y1), 298);
    int32x4_t red_l = vmull_n_s16(vl, 409), red_h = vmull_n_s16(vh, 409);
    int32x4_t green_l = vmlal_n_s16(vmull_n_s16(ul, -100), vl, -208);
    int32x4_t green_h = vmlal_n_s16(vmull_n_s16(uh, -100), vh, -208);
    int32x4_t blue_l = vmull_n_s16(ul, 516), blue_h = vmull_n_s16(uh, 516);
    uint8x16x3_t rgb = {{
        interleave(pack_rgb(y0l, y0h, red_l, red_h), pack_rgb(y1l, y1h, red_l, red_h)),
        interleave(pack_rgb(y0l, y0h, green_l, green_h), pack_rgb(y1l, y1h, green_l, green_h)),
        interleave(pack_rgb(y0l, y0h, blue_l, blue_h), pack_rgb(y1l, y1h, blue_l, blue_h)),
    }};
    vst3q_u8(out, rgb);
}
#endif

static void rgb_row(const unsigned char *src, unsigned char *out, unsigned width) {
    unsigned x = 0;
#ifdef PIPER_NEON_COLOR
    for (; x + 16 <= width; x += 16)
        rgb_sixteen(src + 2*x, out + 3*x);
#endif
    for (; x < width; x += 2)
        rgb_pair(src + 2*x, out + 3*x);
}

/* BT.601 studio-range YUYV -> RGB, matching the original capture conversion.
 * Encode once on NVIDIA; ARM displays a decode and stores these exact bytes. */
static void jpeg_frame(const unsigned char *raw, unsigned width, unsigned height,
                       double stamp, unsigned sequence, unsigned flags) {
    struct jpeg_compress_struct c;
    struct jpeg_error_mgr error;
    unsigned char *output = NULL;
    unsigned long length = 0;
    unsigned char *row = malloc(width * 3);
    if (!row) fail("malloc JPEG row");
    c.err = jpeg_std_error(&error);
    jpeg_create_compress(&c);
    jpeg_mem_dest(&c, &output, &length);
    c.image_width = width; c.image_height = height;
    c.input_components = 3; c.in_color_space = JCS_RGB;
    jpeg_set_defaults(&c); jpeg_set_quality(&c, 95, TRUE);
    jpeg_start_compress(&c, TRUE);
    while (c.next_scanline < height) {
        const unsigned char *src = raw + c.next_scanline * width * 2;
        rgb_row(src, row, width);
        JSAMPROW rows[] = {row};
        jpeg_write_scanlines(&c, rows, 1);
    }
    jpeg_finish_compress(&c);
    printf("%lu %.9f %u %u\n", length, stamp, sequence, flags);
    if (fwrite(output, 1, length, stdout) != length) exit(1);
    jpeg_destroy_compress(&c); free(output); free(row);
}

static void fail(const char *name) { perror(name); exit(1); }
static void xioctl(int fd, unsigned long request, void *value) {
    int status;
    do { status = ioctl(fd, request, value); } while (status < 0 && errno == EINTR);
    if (status < 0) fail("V4L2 ioctl");
}

int main(int argc, char **argv) {
    int probe = argc == 3 && strcmp(argv[1], "--probe") == 0;
    int jpeg = argc == 6 && strcmp(argv[5], "--jpeg") == 0;
    if (!probe && argc != 5 && !jpeg) {
        fprintf(stderr, "usage: capture DEVICE WIDTH HEIGHT FPS [--jpeg] | --probe DEVICE\n"); return 2;
    }
    int fd = open(probe ? argv[2] : argv[1], O_RDWR | O_NONBLOCK);
    if (fd < 0) fail("open camera");
    struct v4l2_capability cap = {0};
    xioctl(fd, VIDIOC_QUERYCAP, &cap);
    unsigned caps = cap.capabilities & V4L2_CAP_DEVICE_CAPS ? cap.device_caps : cap.capabilities;
    if (probe) {
        printf("{\"capture\":%s,\"formats\":[", caps & V4L2_CAP_VIDEO_CAPTURE ? "true" : "false");
        struct v4l2_fmtdesc fmt = {.type = V4L2_BUF_TYPE_VIDEO_CAPTURE};
        int first = 1;
        for (; ioctl(fd, VIDIOC_ENUM_FMT, &fmt) == 0; ++fmt.index) {
            unsigned code = fmt.pixelformat;
            printf("%s\"%c%c%c%c\"", first ? "" : ",", code & 255, (code>>8)&255,
                   (code>>16)&255, (code>>24)&255); first = 0;
        }
        puts("]}"); close(fd); return 0;
    }
    unsigned width = (unsigned)atoi(argv[2]), height = (unsigned)atoi(argv[3]);
    unsigned fps = (unsigned)atoi(argv[4]);
    if (!width || width % 2 || !height || !fps || width > 1920 || height > 1080 || fps > 60) return 2;
    struct v4l2_format fmt = {.type = V4L2_BUF_TYPE_VIDEO_CAPTURE};
    fmt.fmt.pix.width = width; fmt.fmt.pix.height = height;
    fmt.fmt.pix.pixelformat = V4L2_PIX_FMT_YUYV; fmt.fmt.pix.field = V4L2_FIELD_NONE;
    xioctl(fd, VIDIOC_S_FMT, &fmt);
    if (fmt.fmt.pix.width != width || fmt.fmt.pix.height != height ||
        fmt.fmt.pix.pixelformat != V4L2_PIX_FMT_YUYV || fmt.fmt.pix.bytesperline != width * 2) {
        fprintf(stderr, "Camera did not accept the exact YUYV size/stride\n"); return 1;
    }
    struct v4l2_streamparm parm = {.type = V4L2_BUF_TYPE_VIDEO_CAPTURE};
    parm.parm.capture.timeperframe.numerator = 1;
    parm.parm.capture.timeperframe.denominator = fps;
    xioctl(fd, VIDIOC_S_PARM, &parm);
    if (parm.parm.capture.timeperframe.denominator != fps * parm.parm.capture.timeperframe.numerator) {
        fprintf(stderr, "Camera did not accept the requested frame rate\n"); return 1;
    }
    struct v4l2_requestbuffers req = {.count = 8, .type = V4L2_BUF_TYPE_VIDEO_CAPTURE,
                                     .memory = V4L2_MEMORY_MMAP};
    xioctl(fd, VIDIOC_REQBUFS, &req);
    if (req.count < 2 || req.count > 16) return 1;
    void *buffers[16] = {0}; size_t lengths[16] = {0};
    for (unsigned i = 0; i < req.count; ++i) {
        struct v4l2_buffer b = {.type = req.type, .memory = req.memory, .index = i};
        xioctl(fd, VIDIOC_QUERYBUF, &b); lengths[i] = b.length;
        buffers[i] = mmap(NULL, b.length, PROT_READ | PROT_WRITE, MAP_SHARED, fd, b.m.offset);
        if (buffers[i] == MAP_FAILED) fail("mmap");
        xioctl(fd, VIDIOC_QBUF, &b);
    }
    unsigned char *frame = malloc(width * height * 2);
    if (!frame) fail("allocate capture copy");
    enum v4l2_buf_type type = req.type;
    xioctl(fd, VIDIOC_STREAMON, &type);
    fprintf(stderr, "V4L2 capture started: device=%s format=%ux%u@%u buffers=%u\n",
            argv[1], width, height, fps, req.count);
    setvbuf(stdout, NULL, _IONBF, 0);
    unsigned invalid = 0;
    unsigned previous_sequence = 0, gap_reports_suppressed = 0;
    int have_previous = 0;
    double previous_stamp = 0, previous_output_ms = 0, last_gap_report = 0;
    for (;;) {
        struct pollfd p = {.fd = fd, .events = POLLIN};
        int status;
        do { status = poll(&p, 1, 1500); } while (status < 0 && errno == EINTR);
        if (status <= 0) { fprintf(stderr, "Camera frame timeout\n"); return 1; }
        struct v4l2_buffer b = {.type = req.type, .memory = req.memory};
        xioctl(fd, VIDIOC_DQBUF, &b);
        if (b.index >= req.count) return 1;
        if (b.bytesused != width * height * 2 ||
            b.bytesused > lengths[b.index] || (b.flags & V4L2_BUF_FLAG_ERROR) ||
            (b.flags & V4L2_BUF_FLAG_TIMESTAMP_MASK) != V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC) {
            fprintf(stderr, "Rejected frame: device=%s bytes=%u expected=%u flags=0x%x sequence=%u\n",
                    argv[1], b.bytesused, width * height * 2, b.flags, b.sequence);
            xioctl(fd, VIDIOC_QBUF, &b);
            if (++invalid >= 30) return 1;
            continue;
        }
        invalid = 0;
        double stamp = b.timestamp.tv_sec + b.timestamp.tv_usec / 1000000.0;
        unsigned sequence = b.sequence, flags = b.flags, bytes = b.bytesused;
        // Return the driver buffer before encoding or waiting on the output pipe.
        memcpy(frame, buffers[b.index], bytes);
        xioctl(fd, VIDIOC_QBUF, &b);
        double requeued = monotonic();
        if (have_previous && (sequence != previous_sequence + 1 ||
                              stamp - previous_stamp > 1.8 / fps)) {
            if (requeued - last_gap_report >= 1) {
                fprintf(stderr, "V4L2 capture discontinuity: device=%s seq=%u->%u "
                        "capture_gap_ms=%.2f age_at_requeue_ms=%.2f previous_output_ms=%.2f "
                        "buffers=%u suppressed=%u\n", argv[1], previous_sequence, sequence,
                        (stamp - previous_stamp) * 1000, (requeued - stamp) * 1000,
                        previous_output_ms, req.count, gap_reports_suppressed);
                last_gap_report = requeued;
                gap_reports_suppressed = 0;
            } else {
                ++gap_reports_suppressed;
            }
        }
        have_previous = 1;
        previous_sequence = sequence;
        previous_stamp = stamp;
        if (jpeg) jpeg_frame(frame, width, height, stamp, sequence, flags);
        else {
            printf("%u %.9f %u %u\n", bytes, stamp, sequence, flags);
            if (fwrite(frame, 1, bytes, stdout) != bytes) return 1;
        }
        previous_output_ms = (monotonic() - requeued) * 1000;
    }
}
