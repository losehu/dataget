/* SPDX-License-Identifier: MIT
 * Minimal Linux V4L2 YUYV capture with optional JPEG output. No robot control path.
 *
 * JPEG: built with -DPIPER_MPP, frames are encoded by the RK3588 hardware JPEG
 * encoder through Rockchip MPP; libjpeg is used when the hardware is unavailable,
 * fails, or PIPER_JPEG_ENCODER=software.  Both encoders take the same full-range
 * YCbCr, so their output differs only by encoder rounding.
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
#ifdef PIPER_MPP
#include <rockchip/rk_mpi.h>
#include <rockchip/mpp_buffer.h>
#include <rockchip/mpp_frame.h>
#include <rockchip/mpp_packet.h>
#include <rockchip/mpp_meta.h>
#include <rockchip/rk_venc_cfg.h>
#endif

#ifndef JPEG_QUALITY
#define JPEG_QUALITY 95
#endif

static void fail(const char *name);

static double monotonic(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0) fail("clock_gettime");
    return now.tv_sec + now.tv_nsec / 1000000000.0;
}

static unsigned char clip(int x) { return x < 0 ? 0 : x > 255 ? 255 : (unsigned char)x; }

/* BT.601 studio-range YUYV -> full-range (JFIF) YUYV, in the copy out of the driver
 * buffer.  The former path (YUYV -> RGB with Y'=(Y-16)*298/256, then libjpeg
 * RGB -> YCbCr) produced the same values: luma and chroma scale cancel through RGB,
 * leaving Y'=(Y-16)*298/256 and C'=128+(C-128)*1.138, apart from rounding and RGB
 * clipping of out-of-gamut colours, which the decoder applies anyway. */
static unsigned char full_luma(int y) {
    y = ((y < 16 ? 0 : y - 16) * 149 + 64) >> 7;
    return y > 255 ? 255 : (unsigned char)y;
}

static unsigned char full_chroma(int c) { return clip(c + (((c - 128) * 71 + 256) >> 9)); }

#ifdef PIPER_NEON_COLOR
static uint8x8_t full_luma8(uint8x8_t y) {
    return vqrshrn_n_u16(vmull_u8(vqsub_u8(y, vdup_n_u8(16)), vdup_n_u8(149)), 7);
}

static uint8x8_t full_chroma8(uint8x8_t c) {
    int16x8_t centred = vreinterpretq_s16_u16(vsubl_u8(c, vdup_n_u8(128)));
    int16x8_t offset = vrshrq_n_s16(vmulq_n_s16(centred, 71), 9);
    return vqmovun_s16(vaddq_s16(vreinterpretq_s16_u16(vmovl_u8(c)), offset));
}
#endif

static void full_range_copy(unsigned char *dst, const unsigned char *src, size_t bytes) {
    size_t i = 0;
#ifdef PIPER_NEON_COLOR
    for (; i + 32 <= bytes; i += 32) {
        uint8x16x2_t in = vld2q_u8(src + i), out;   /* val[0] = Y, val[1] = U/V */
        out.val[0] = vcombine_u8(full_luma8(vget_low_u8(in.val[0])), full_luma8(vget_high_u8(in.val[0])));
        out.val[1] = vcombine_u8(full_chroma8(vget_low_u8(in.val[1])), full_chroma8(vget_high_u8(in.val[1])));
        vst2q_u8(dst + i, out);
    }
#endif
    for (; i + 1 < bytes; i += 2) {
        dst[i] = full_luma(src[i]);
        dst[i + 1] = full_chroma(src[i + 1]);
    }
}

/* One YUYV row -> interleaved Y Cb Cr per pixel for libjpeg (JCS_YCbCr, no colour
 * conversion; libjpeg only subsamples the chroma to 4:2:0). */
static void ycc_row(const unsigned char *src, unsigned char *out, unsigned width) {
    unsigned x = 0;
#ifdef PIPER_NEON_COLOR
    for (; x + 16 <= width; x += 16) {
        uint8x8x4_t p = vld4_u8(src + 2 * x);       /* Y0 U Y1 V for 8 pixel pairs */
        uint8x8x2_t y = vzip_u8(p.val[0], p.val[2]);
        uint8x8x2_t u = vzip_u8(p.val[1], p.val[1]);
        uint8x8x2_t v = vzip_u8(p.val[3], p.val[3]);
        uint8x16x3_t ycc = {{vcombine_u8(y.val[0], y.val[1]), vcombine_u8(u.val[0], u.val[1]),
                             vcombine_u8(v.val[0], v.val[1])}};
        vst3q_u8(out + 3 * x, ycc);
    }
#endif
    for (; x < width; x += 2) {
        const unsigned char *s = src + 2 * x;
        unsigned char *o = out + 3 * x;
        o[0] = s[0]; o[1] = s[1]; o[2] = s[3];
        o[3] = s[2]; o[4] = s[1]; o[5] = s[3];
    }
}

static unsigned long encode_software(const unsigned char *yuv, unsigned width, unsigned height,
                                     unsigned char **output) {
    struct jpeg_compress_struct c;
    struct jpeg_error_mgr error;
    unsigned long length = 0;
    unsigned char *row = malloc(width * 3);
    if (!row) fail("malloc JPEG row");
    *output = NULL;
    c.err = jpeg_std_error(&error);
    jpeg_create_compress(&c);
    jpeg_mem_dest(&c, output, &length);
    c.image_width = width; c.image_height = height;
    c.input_components = 3; c.in_color_space = JCS_YCbCr;
    jpeg_set_defaults(&c); jpeg_set_quality(&c, JPEG_QUALITY, TRUE);
    jpeg_start_compress(&c, TRUE);
    while (c.next_scanline < height) {
        ycc_row(yuv + (size_t)c.next_scanline * width * 2, row, width);
        JSAMPROW rows[] = {row};
        jpeg_write_scanlines(&c, rows, 1);
    }
    jpeg_finish_compress(&c);
    jpeg_destroy_compress(&c); free(row);
    return length;
}

static int valid_jpeg(const unsigned char *data, unsigned long length) {
    return length >= 4 && data[0] == 0xFF && data[1] == 0xD8 &&
           data[length - 2] == 0xFF && data[length - 1] == 0xD9;
}

typedef struct {
    int active;
    unsigned char *input;          /* full-range YUYV the next encode reads */
#ifdef PIPER_MPP
    MppCtx ctx;
    MppApi *api;
    MppBufferGroup group;
    MppBuffer in_buf, out_buf;
    MppPacket packet;
    unsigned width, height;
#endif
} HwJpeg;

#ifdef PIPER_MPP
static int hw_unavailable(const char *step, int status) {
    fprintf(stderr, "Hardware JPEG unavailable (%s: %d); using libjpeg\n", step, status);
    return -1;
}

/* Fixed quality 95 with the IJG-scaled Annex K tables, as libjpeg quality 95. */
static int hw_open(HwJpeg *h, unsigned width, unsigned height) {
    MppEncCfg cfg = NULL;
    RK_S64 timeout_ms = 200;
    MPP_RET r;
    h->width = width; h->height = height;
    if ((r = mpp_create(&h->ctx, &h->api)) != MPP_OK) return hw_unavailable("mpp_create", r);
    if ((r = h->api->control(h->ctx, MPP_SET_OUTPUT_TIMEOUT, &timeout_ms)) != MPP_OK)
        return hw_unavailable("output timeout", r);
    if ((r = mpp_init(h->ctx, MPP_CTX_ENC, MPP_VIDEO_CodingMJPEG)) != MPP_OK) return hw_unavailable("mpp_init", r);
    if ((r = mpp_enc_cfg_init(&cfg)) != MPP_OK) return hw_unavailable("cfg init", r);
    if ((r = h->api->control(h->ctx, MPP_ENC_GET_CFG, cfg)) != MPP_OK) return hw_unavailable("get cfg", r);
    static const char *names[] = {"prep:width", "prep:height", "prep:hor_stride", "prep:ver_stride",
                                  "prep:format", "rc:mode", "jpeg:q_factor", "jpeg:qf_max", "jpeg:qf_min"};
    RK_S32 values[] = {(RK_S32)width, (RK_S32)height, (RK_S32)width * 2, (RK_S32)height,
                       MPP_FMT_YUV422_YUYV, MPP_ENC_RC_MODE_FIXQP, JPEG_QUALITY, JPEG_QUALITY, JPEG_QUALITY};
    for (unsigned i = 0; i < sizeof values / sizeof values[0]; ++i)
        if ((r = mpp_enc_cfg_set_s32(cfg, names[i], values[i])) != MPP_OK) return hw_unavailable(names[i], r);
    if ((r = h->api->control(h->ctx, MPP_ENC_SET_CFG, cfg)) != MPP_OK) return hw_unavailable("set cfg", r);
    mpp_enc_cfg_deinit(cfg);
    if ((r = mpp_buffer_group_get_internal(&h->group, MPP_BUFFER_TYPE_DRM | MPP_BUFFER_FLAGS_CACHABLE)) != MPP_OK)
        return hw_unavailable("buffer group", r);
    size_t frame_bytes = (size_t)width * height * 2;
    if ((r = mpp_buffer_get(h->group, &h->in_buf, frame_bytes)) != MPP_OK) return hw_unavailable("input buffer", r);
    /* A q95 JPEG of camera content is ~15% of the YUYV size; leave room for noise. */
    if ((r = mpp_buffer_get(h->group, &h->out_buf, frame_bytes)) != MPP_OK) return hw_unavailable("output buffer", r);
    h->input = mpp_buffer_get_ptr(h->in_buf);
    if (!h->input) return hw_unavailable("map input", -1);
    h->active = 1;
    return 0;
}

static void hw_begin_write(HwJpeg *h) { mpp_buffer_sync_begin(h->in_buf); }

/* Encode h->input; on success data and length point into the output buffer until hw_release. */
static int hw_encode(HwJpeg *h, const unsigned char **data, unsigned long *length) {
    MppFrame frame = NULL;
    MppPacket packet = NULL;
    MPP_RET r;
    mpp_buffer_sync_end(h->in_buf);
    if ((r = mpp_frame_init(&frame)) != MPP_OK) return r;
    mpp_frame_set_width(frame, h->width); mpp_frame_set_height(frame, h->height);
    mpp_frame_set_hor_stride(frame, h->width * 2); mpp_frame_set_ver_stride(frame, h->height);
    mpp_frame_set_fmt(frame, MPP_FMT_YUV422_YUYV);
    mpp_frame_set_buffer(frame, h->in_buf);
    mpp_frame_set_eos(frame, 0);
    if ((r = mpp_packet_init_with_buffer(&packet, h->out_buf)) != MPP_OK) { mpp_frame_deinit(&frame); return r; }
    mpp_packet_set_length(packet, 0);
    mpp_meta_set_packet(mpp_frame_get_meta(frame), KEY_OUTPUT_PACKET, packet);
    r = h->api->encode_put_frame(h->ctx, frame);
    mpp_frame_deinit(&frame);
    if (r != MPP_OK) { mpp_packet_deinit(&packet); return r; }
    if ((r = h->api->encode_get_packet(h->ctx, &packet)) != MPP_OK) return r;
    if (!packet) return MPP_ERR_TIMEOUT;
    h->packet = packet;
    unsigned char *base = mpp_buffer_get_ptr(h->out_buf), *pos = mpp_packet_get_pos(packet);
    size_t bytes = mpp_packet_get_length(packet);
    if (pos < base || bytes > mpp_buffer_get_size(h->out_buf) - (size_t)(pos - base)) return MPP_NOK;
    mpp_buffer_sync_ro_partial_begin(h->out_buf, pos - base, bytes);
    *data = pos; *length = bytes;
    return valid_jpeg(pos, bytes) ? MPP_OK : MPP_NOK;
}

static void hw_release(HwJpeg *h) {
    if (h->packet) mpp_packet_deinit(&h->packet);
    h->packet = NULL;
}
#else
static int hw_open(HwJpeg *h, unsigned width, unsigned height) {
    (void)h; (void)width; (void)height;
    fprintf(stderr, "Hardware JPEG not built in; using libjpeg\n");
    return -1;
}
static void hw_begin_write(HwJpeg *h) { (void)h; }
static int hw_encode(HwJpeg *h, const unsigned char **data, unsigned long *length) {
    (void)h; (void)data; (void)length; return -1;
}
static void hw_release(HwJpeg *h) { (void)h; }
#endif

static int want_hardware(void) {
    const char *choice = getenv("PIPER_JPEG_ENCODER");
    return !choice || strcmp(choice, "software") != 0;
}

/* Encodes jpeg->input (or soft when hardware is off). After a hardware failure the
 * frame is encoded in software and the hardware is not used again in this process:
 * a timed-out job may still own its buffers, so they are left alone. */
static void write_jpeg(HwJpeg *hw, const unsigned char *yuv, unsigned width, unsigned height,
                       double stamp, unsigned sequence, unsigned flags, const char *device) {
    const unsigned char *data = NULL;
    unsigned long length = 0;
    unsigned char *owned = NULL;
    if (hw->active) {
        int status = hw_encode(hw, &data, &length);
        if (status != 0) {
            fprintf(stderr, "Hardware JPEG failed: device=%s sequence=%u status=%d; libjpeg from now on\n",
                    device, sequence, status);
            hw->active = 0; hw->packet = NULL;
        }
    }
    if (!hw->active) {
        length = encode_software(yuv, width, height, &owned);
        data = owned;
    }
    printf("%lu %.9f %u %u\n", length, stamp, sequence, flags);
    if (fwrite(data, 1, length, stdout) != length) exit(1);
    if (hw->active) hw_release(hw);
    free(owned);
}

static void fail(const char *name) { perror(name); exit(1); }
static void xioctl(int fd, unsigned long request, void *value) {
    int status;
    do { status = ioctl(fd, request, value); } while (status < 0 && errno == EINTR);
    if (status < 0) fail("V4L2 ioctl");
}

static int compare_double(const void *a, const void *b) {
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}

static void report(const char *name, double *ms, unsigned count) {
    qsort(ms, count, sizeof *ms, compare_double);
    fprintf(stderr, "%-26s min %6.2f  median %6.2f  max %6.2f ms\n", name, ms[0], ms[count / 2], ms[count - 1]);
}

static void save(const char *prefix, const char *suffix, const unsigned char *data, unsigned long length) {
    char path[512];
    snprintf(path, sizeof path, "%s.%s.jpg", prefix, suffix);
    FILE *f = fopen(path, "wb");
    if (!f || fwrite(data, 1, length, f) != length || fclose(f)) fail(path);
}

/* --encode-test STUDIO.yuyv WIDTH HEIGHT COUNT OUTPREFIX: time both encoders on one frame
 * through the same code the capture loop uses, and keep one output of each. */
static int encode_test(char **argv) {
    unsigned width = (unsigned)atoi(argv[3]), height = (unsigned)atoi(argv[4]), count = (unsigned)atoi(argv[5]);
    size_t bytes = (size_t)width * height * 2;
    if (!width || width % 2 || !height || !count || count > 10000) return 2;
    unsigned char *src = malloc(bytes), *soft = malloc(bytes);
    double *copy_ms = calloc(count, sizeof(double)), *enc_ms = calloc(count, sizeof(double));
    if (!src || !soft || !copy_ms || !enc_ms) fail("malloc");
    FILE *f = fopen(argv[2], "rb");
    if (!f || fread(src, 1, bytes, f) != bytes) fail(argv[2]);
    fclose(f);
    HwJpeg hw = {0};
    if (want_hardware() && hw_open(&hw, width, height) == 0) {
        for (unsigned i = 0; i < count; ++i) {
            const unsigned char *data; unsigned long length;
            double t0 = monotonic();
            hw_begin_write(&hw);
            full_range_copy(hw.input, src, bytes);
            double t1 = monotonic();
            if (hw_encode(&hw, &data, &length) != 0) { fprintf(stderr, "hardware encode failed\n"); return 1; }
            double t2 = monotonic();
            if (i == 0) { save(argv[6], "hw", data, length); fprintf(stderr, "hardware JPEG %lu bytes\n", length); }
            hw_release(&hw);
            copy_ms[i] = (t1 - t0) * 1000; enc_ms[i] = (t2 - t1) * 1000;
        }
        report("hw copy+range (cached)", copy_ms, count);
        report("hw encode (put+get)", enc_ms, count);
    }
    for (unsigned i = 0; i < count; ++i) {
        unsigned char *out;
        double t0 = monotonic();
        full_range_copy(soft, src, bytes);
        double t1 = monotonic();
        unsigned long length = encode_software(soft, width, height, &out);
        double t2 = monotonic();
        if (i == 0) { save(argv[6], "sw", out, length); fprintf(stderr, "libjpeg JPEG %lu bytes\n", length); }
        free(out);
        copy_ms[i] = (t1 - t0) * 1000; enc_ms[i] = (t2 - t1) * 1000;
    }
    report("sw copy+range", copy_ms, count);
    report("sw libjpeg encode", enc_ms, count);
    return 0;
}

int main(int argc, char **argv) {
    if (argc == 7 && strcmp(argv[1], "--encode-test") == 0) return encode_test(argv);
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
    HwJpeg hw = {0};
    if (jpeg && want_hardware()) hw_open(&hw, width, height);
    enum v4l2_buf_type type = req.type;
    xioctl(fd, VIDIOC_STREAMON, &type);
    fprintf(stderr, "V4L2 capture started: device=%s format=%ux%u@%u buffers=%u output=%s\n",
            argv[1], width, height, fps, req.count,
            !jpeg ? "yuyv" : hw.active ? "jpeg95-rk3588-hardware" : "jpeg95-libjpeg");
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
        // For JPEG the copy also does the range expansion, straight into the encoder input.
        unsigned char *copy = jpeg && hw.active ? hw.input : frame;
        if (jpeg) {
            if (hw.active) hw_begin_write(&hw);
            full_range_copy(copy, buffers[b.index], bytes);
        } else {
            memcpy(copy, buffers[b.index], bytes);
        }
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
        if (jpeg) write_jpeg(&hw, copy, width, height, stamp, sequence, flags, argv[1]);
        else {
            printf("%u %.9f %u %u\n", bytes, stamp, sequence, flags);
            if (fwrite(frame, 1, bytes, stdout) != bytes) return 1;
        }
        previous_output_ms = (monotonic() - requeued) * 1000;
    }
}
