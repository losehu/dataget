/* Read-only-in-purpose USBFS probe for D435i RGB bulk queue depth.
 * This does not detach the running driver. A caller must acquire the camera
 * separately before using --stream. It consumes frames without saving images.
 */
#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/usb/ch9.h>
#include <linux/usb/video.h>
#include <linux/usbdevice_fs.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

#define CONTROL_INTERFACE 3U
#define STREAM_INTERFACE 4U
#define RGB_ENDPOINT 0x84U
#define TARGET_WIDTH 1280U
#define TARGET_HEIGHT 720U
#define TARGET_INTERVAL 333333U
#define RGB_BYTES (TARGET_WIDTH * TARGET_HEIGHT * 2U)
#define TRANSFER_BYTES 32768U
#define MAX_DEPTH 32U
#define CONTROL_BYTES 48U

static volatile sig_atomic_t stopping;

struct profile {
    unsigned format, frame, endpoint;
    uint32_t period;
};

struct parser {
    size_t frame_bytes, frame_size, payload_size, max_payload;
    uint64_t complete, incomplete, bad_headers, timestamp_gaps;
    uint8_t fid, payload_flags;
    uint32_t pts, previous_pts;
    bool frame_open, payload_open, payload_invalid, bad_frame, have_pts, have_previous_pts;
    bool report_incomplete;
};

static void stop(int signal_number)
{
    (void)signal_number;
    stopping = 1;
}

static double monotonic(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0) {
        perror("clock_gettime");
        exit(EXIT_FAILURE);
    }
    return (double)now.tv_sec + (double)now.tv_nsec / 1e9;
}

static uint16_t le16(const uint8_t *p)
{
    return (uint16_t)p[0] | (uint16_t)p[1] << 8;
}

static uint32_t le32(const uint8_t *p)
{
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

static void store_le32(uint8_t *p, uint32_t value)
{
    for (unsigned i = 0; i < 4; ++i)
        p[i] = (uint8_t)(value >> (8 * i));
}

static bool read_profile(const char *path, struct profile *out)
{
    uint8_t data[8192];
    FILE *source = fopen(path, "rb");
    if (!source) {
        perror(path);
        return false;
    }
    size_t count = fread(data, 1, sizeof data, source);
    bool complete = feof(source) && !ferror(source);
    fclose(source);
    if (!complete || count < 18 || data[1] != USB_DT_DEVICE || le16(data + 8) != 0x8086 ||
        le16(data + 10) != 0x0b3a) {
        fputs("Expected complete Intel D435i USB descriptors\n", stderr);
        return false;
    }

    unsigned interface = 255, format = 0;
    unsigned expected_frame_type = 0, uvc = 0;
    for (size_t i = 0; i < count;) {
        const uint8_t *d = data + i;
        size_t n = *d;
        if (n < 2 || n > count - i) {
            fputs("Malformed USB descriptor length\n", stderr);
            return false;
        }
        i += n;
        if (d[1] == USB_DT_INTERFACE && n >= 9) {
            interface = d[3] == 0 ? d[2] : 255;
            format = 0;
            continue;
        }
        if (interface == STREAM_INTERFACE && d[1] == USB_DT_ENDPOINT && n >= 7 &&
            d[2] == RGB_ENDPOINT && (d[3] & 3) == USB_ENDPOINT_XFER_BULK &&
            le16(d + 4) == 1024) {
            out->endpoint = d[2];
            continue;
        }
        if (d[1] != USB_DT_CS_INTERFACE || n < 3)
            continue;
        if (interface == CONTROL_INTERFACE && n >= 5 && d[2] == UVC_VC_HEADER)
            uvc = le16(d + 3);
        if (interface != STREAM_INTERFACE)
            continue;
        if ((d[2] == UVC_VS_FORMAT_UNCOMPRESSED || d[2] == UVC_VS_FORMAT_FRAME_BASED) && n >= 22) {
            format = memcmp(d + 5, "YUY2", 4) == 0 && d[21] == 16 ? d[3] : 0;
            expected_frame_type = d[2] == UVC_VS_FORMAT_FRAME_BASED ?
                UVC_VS_FRAME_FRAME_BASED : UVC_VS_FRAME_UNCOMPRESSED;
        }
        if (!format || d[2] != expected_frame_type || n < 26 ||
            le16(d + 5) != TARGET_WIDTH || le16(d + 7) != TARGET_HEIGHT)
            continue;
        unsigned intervals = d[d[2] == UVC_VS_FRAME_FRAME_BASED ? 21 : 25];
        if (!intervals || intervals > (n - 26) / 4)
            continue;
        for (unsigned j = 0; j < intervals; ++j) {
            uint32_t period = le32(d + 26 + 4 * j);
            if (period == TARGET_INTERVAL) {
                out->format = format;
                out->frame = d[3];
                out->period = period;
            }
        }
    }
    return uvc == 0x150 && out->format && out->frame && out->endpoint;
}

static void finish_frame(struct parser *p, bool complete_boundary)
{
    if (!p->frame_open)
        return;
    if (complete_boundary && !p->bad_frame && p->frame_size == p->frame_bytes)
        ++p->complete;
    else {
        ++p->incomplete;
        if (p->report_incomplete) {
            printf("{\"state\":\"incomplete_frame\",\"mono\":%.6f,\"bytes\":%zu,"
                   "\"expected_bytes\":%zu,\"pts\":%" PRIu32 ",\"has_pts\":%s}\n",
                   monotonic(), p->frame_size, p->frame_bytes, p->pts, p->have_pts ? "true" : "false");
            fflush(stdout);
        }
    }
    if (p->have_pts) {
        if (p->have_previous_pts) {
            uint32_t distance = p->pts - p->previous_pts;
            /* These D435i streams expose a 1 MHz PTS clock. */
            if (distance > 50000U && distance < UINT32_MAX / 2)
                ++p->timestamp_gaps;
        }
        p->previous_pts = p->pts;
        p->have_previous_pts = true;
    }
    p->frame_open = false;
}

static void feed(struct parser *p, const uint8_t *data, size_t got, size_t capacity)
{
    if (!got && !p->payload_open)
        return;
    size_t header = 0;
    if (!p->payload_open) {
        p->payload_open = true;
        p->payload_size = 0;
        p->payload_invalid = got < 2 || data[0] < 2 || data[0] > got ||
                             !(data[1] & UVC_STREAM_EOH);
        if (p->payload_invalid) {
            ++p->bad_headers;
            p->bad_frame = true;
        } else {
            header = data[0];
            p->payload_flags = data[1];
            uint8_t fid = data[1] & UVC_STREAM_FID;
            if (p->frame_open && fid != p->fid)
                finish_frame(p, false);
            if (!p->frame_open) {
                p->frame_open = true;
                p->fid = fid;
                p->frame_size = 0;
                p->bad_frame = false;
                p->have_pts = false;
            }
            if (header >= 6 && (data[1] & UVC_STREAM_PTS) && !p->have_pts) {
                p->have_pts = true;
                p->pts = le32(data + 2);
            }
            if (data[1] & UVC_STREAM_ERR)
                p->bad_frame = true;
        }
    }
    p->payload_size += got;
    if (!p->payload_invalid)
        p->frame_size += got - header;
    if (got < capacity || p->payload_size >= p->max_payload) {
        if (!p->payload_invalid && (p->payload_flags & UVC_STREAM_EOF))
            finish_frame(p, true);
        p->payload_open = false;
    }
}

static int usb_control(int fd, unsigned request, unsigned selector, uint8_t *data, size_t length)
{
    struct usbdevfs_ctrltransfer msg = {
        .bRequestType = (request & 0x80 ? USB_DIR_IN : USB_DIR_OUT) | USB_TYPE_CLASS | USB_RECIP_INTERFACE,
        .bRequest = (uint8_t)request,
        .wValue = (uint16_t)(selector << 8),
        .wIndex = STREAM_INTERFACE,
        .wLength = (uint16_t)length,
        .timeout = 1500,
        .data = data,
    };
    int got = ioctl(fd, USBDEVFS_CONTROL, &msg);
    if (got < 0)
        perror("UVC control request");
    else if ((size_t)got != length)
        fprintf(stderr, "UVC control 0x%02x returned %d of %zu bytes\n", request, got, length);
    return got >= 0 && (size_t)got == length ? 0 : -1;
}

static bool negotiate(int fd, struct profile profile, struct parser *parser)
{
    uint8_t control[CONTROL_BYTES] = {0};
    if (usb_control(fd, UVC_GET_CUR, UVC_VS_PROBE_CONTROL, control, sizeof control) < 0)
        return false;
    control[0] |= 1;
    control[2] = (uint8_t)profile.format;
    control[3] = (uint8_t)profile.frame;
    store_le32(control + 4, profile.period);
    if (usb_control(fd, UVC_SET_CUR, UVC_VS_PROBE_CONTROL, control, sizeof control) < 0 ||
        usb_control(fd, UVC_GET_CUR, UVC_VS_PROBE_CONTROL, control, sizeof control) < 0)
        return false;
    parser->frame_bytes = le32(control + 18);
    parser->max_payload = le32(control + 22);
    if (control[2] != profile.format || control[3] != profile.frame ||
        le32(control + 4) != profile.period || parser->frame_bytes != RGB_BYTES ||
        parser->max_payload < TRANSFER_BYTES || parser->max_payload > RGB_BYTES + TRANSFER_BYTES) {
        fprintf(stderr, "Camera accepted unexpected mode: %u/%u interval=%u frame=%zu payload=%zu\n",
                control[2], control[3], le32(control + 4), parser->frame_bytes, parser->max_payload);
        return false;
    }
    return usb_control(fd, UVC_SET_CUR, UVC_VS_COMMIT_CONTROL, control, sizeof control) == 0;
}

static void report(const struct parser *parser, double start, double interval, unsigned depth,
                   uint64_t requests, uint64_t errors, double max_gap, bool finished)
{
    printf("{\"state\":\"%s\",\"mono\":%.6f,\"start\":%.6f,\"elapsed\":%.3f,"
           "\"depth\":%u,\"complete\":%" PRIu64 ",\"incomplete\":%" PRIu64 ","
           "\"pts_gaps\":%" PRIu64 ",\"bad_headers\":%" PRIu64 ",\"urbs\":%" PRIu64 ","
           "\"urb_errors\":%" PRIu64 ",\"max_reap_gap_ms\":%.3f}\n",
           finished ? "finished" : "running", start + interval, start, interval, depth,
           parser->complete, parser->incomplete, parser->timestamp_gaps, parser->bad_headers,
           requests, errors, max_gap * 1000);
    fflush(stdout);
}

static int stream(const char *path, struct profile profile, unsigned seconds, unsigned depth,
                  unsigned pause_us)
{
    struct parser parser = {.report_incomplete=true};
    struct usbdevfs_urb requests[MAX_DEPTH] = {{0}};
    uint8_t *memory = calloc(depth, TRANSFER_BYTES);
    if (!memory) {
        perror("allocate transfer buffers");
        return EXIT_FAILURE;
    }
    int fd = open(path, O_RDWR | O_CLOEXEC);
    if (fd < 0) {
        perror(path);
        free(memory);
        return EXIT_FAILURE;
    }
    int status = EXIT_FAILURE;
    bool committed = false;
    uint8_t device[18];
    if (read(fd, device, sizeof device) != sizeof device || device[1] != USB_DT_DEVICE ||
        le16(device + 8) != 0x8086 || le16(device + 10) != 0x0b3a) {
        fputs("USB node is not an Intel D435i\n", stderr);
        goto done;
    }
    unsigned interface = STREAM_INTERFACE;
    if (ioctl(fd, USBDEVFS_CLAIMINTERFACE, &interface) < 0) {
        perror("claim RGB interface; the probe does not detach a running driver");
        goto done;
    }
    if (!negotiate(fd, profile, &parser))
        goto done;
    committed = true;
    unsigned endpoint = profile.endpoint;
    for (unsigned i = 0; i < depth; ++i) {
        requests[i] = (struct usbdevfs_urb){.type=USBDEVFS_URB_TYPE_BULK,
            .endpoint=(unsigned char)endpoint,.buffer=memory + i * TRANSFER_BYTES,
            .buffer_length=TRANSFER_BYTES};
        if (ioctl(fd, USBDEVFS_SUBMITURB, &requests[i]) < 0) {
            perror("submit RGB bulk request");
            goto done;
        }
    }
    const double started = monotonic();
    double previous = started, next_report = started + 5, max_gap = 0;
    double next_pause = started + 5.013;
    unsigned injected = 0;
    uint64_t count = 0, errors = 0;
    struct usbdevfs_urb *startup_failed = NULL;
    struct pollfd poll_fd = {.fd=fd,.events=POLLOUT};
    while (!stopping && monotonic() < started + seconds) {
        bool queue_refilled = false;
        int ready = poll(&poll_fd, 1, 100);
        if (ready < 0 && errno == EINTR)
            continue;
        if (ready < 0 || (poll_fd.revents & (POLLERR | POLLHUP | POLLNVAL))) {
            fputs("RGB USB device became unavailable\n", stderr);
            goto done;
        }
        if (ready) {
            for (unsigned batch = 0; batch < 256 && !stopping; ++batch) {
                struct usbdevfs_urb *urb = NULL;
                if (ioctl(fd, USBDEVFS_REAPURBNDELAY, &urb) < 0) {
                    if (errno == EAGAIN || errno == EINTR) {
                        queue_refilled = errno == EAGAIN;
                        break;
                    }
                    perror("reap RGB bulk request");
                    goto done;
                }
                double now = monotonic();
                if (++count > 1 && now - previous > max_gap)
                    max_gap = now - previous;
                previous = now;
                if (count == 1 && urb->status == -EPROTO && urb->actual_length == 0) {
                    printf("{\"state\":\"startup_protocol_error\",\"mono\":%.6f}\n", now);
                    startup_failed = urb;
                    continue;
                }
                if (urb->status || urb->actual_length < 0 || urb->actual_length > urb->buffer_length) {
                    fprintf(stderr, "RGB USB transfer failed: %d\n", urb->status);
                    ++errors;
                    report(&parser, started, now - started, depth, count, errors, max_gap, true);
                    goto done;
                }
                feed(&parser, urb->buffer, (size_t)urb->actual_length, (size_t)urb->buffer_length);
                if (ioctl(fd, USBDEVFS_SUBMITURB, urb) < 0) {
                    perror("resubmit RGB bulk request");
                    goto done;
                }
                if (startup_failed) {
                    if (ioctl(fd, USBDEVFS_SUBMITURB, startup_failed) < 0) {
                        perror("restore RGB request depth after startup");
                        goto done;
                    }
                    startup_failed = NULL;
                }
            }
        }
        double now = monotonic();
        if (pause_us && queue_refilled && now >= next_pause && parser.complete >= 120 && !stopping) {
            /* Hold only this reader. Previously submitted transfers and host IRQs continue. */
            double began = now;
            struct timespec wait = {.tv_nsec=(long)pause_us * 1000};
            while (!stopping && nanosleep(&wait, &wait) < 0 && errno == EINTR) {
            }
            now = monotonic();
            ++injected;
            printf("{\"state\":\"resubmit_pause\",\"mono\":%.6f,\"end\":%.6f,"
                   "\"requested_us\":%u,\"observed_us\":%.1f,\"number\":%u}\n",
                   began, now, pause_us, (now - began) * 1e6, injected);
            fflush(stdout);
            next_pause = now + 2 + .0013 * (injected % 11);
        }
        if (now >= next_report) {
            report(&parser, started, now - started, depth, count, errors, max_gap, false);
            next_report = now + 5;
        }
        if (now - previous > 3) {
            fputs("No RGB USB completions for three seconds\n", stderr);
            goto done;
        }
    }
    report(&parser, started, monotonic() - started, depth, count, errors, max_gap, true);
    status = parser.complete ? EXIT_SUCCESS : EXIT_FAILURE;
done:
    if (committed) {
        for (unsigned i = 0; i < depth; ++i)
            if (requests[i].buffer)
                ioctl(fd, USBDEVFS_DISCARDURB, &requests[i]);
        unsigned stop_endpoint = profile.endpoint;
        if (ioctl(fd, USBDEVFS_CLEAR_HALT, &stop_endpoint) < 0) {
            perror("stop RGB bulk stream");
            status = EXIT_FAILURE;
        }
    }
    /* close() releases the exclusive claim and synchronously cancels outstanding URBs. */
    close(fd);
    free(memory);
    return status;
}

static int self_test(void)
{
    struct parser p = {.frame_bytes=8,.max_payload=14};
    uint8_t first[] = {6,UVC_STREAM_EOH|UVC_STREAM_EOF|UVC_STREAM_PTS,0,0,0,0,10,11};
    uint8_t second[] = {20,21,22,23,24,25};
    feed(&p, first, sizeof first, 8);
    feed(&p, second, sizeof second, 8);
    first[1] |= UVC_STREAM_FID;
    store_le32(first + 2, 33360);
    feed(&p, first, sizeof first, 8);
    feed(&p, second, 2, 8);
    first[1] &= (uint8_t)~UVC_STREAM_FID;
    store_le32(first + 2, 100080);
    feed(&p, first, sizeof first, 8);
    feed(&p, second, sizeof second, 8);
    feed(&p, second, 0, 8);
    if (p.complete != 2 || p.incomplete != 1 || p.timestamp_gaps != 1 || p.bad_headers != 0)
        return EXIT_FAILURE;

    /* Replay the three consecutive payload sizes and PTS values observed on cam0. */
    p = (struct parser){.frame_bytes=RGB_BYTES,.max_payload=1843455};
    uint8_t packet[TRANSFER_BYTES] = {0};
    const size_t sizes[] = {1843448,410624,1843448};
    const uint32_t timestamps[] = {1888852218U,1888885578U,1888918938U};
    for (unsigned i = 0; i < 3; ++i) {
        packet[0] = 248;
        packet[1] = UVC_STREAM_EOH | UVC_STREAM_EOF | UVC_STREAM_PTS | (i & 1);
        store_le32(packet + 2, timestamps[i]);
        size_t remaining = sizes[i];
        while (remaining) {
            size_t got = remaining < sizeof packet ? remaining : sizeof packet;
            feed(&p, packet, got, sizeof packet);
            remaining -= got;
        }
        feed(&p, packet, 0, sizeof packet);
    }
    if (p.complete != 2 || p.incomplete != 1 || p.timestamp_gaps || p.bad_headers)
        return EXIT_FAILURE;
    puts("RGB payload parser tests passed, including the original D435i short-frame signature");
    return EXIT_SUCCESS;
}

int main(int argc, char **argv)
{
    if (argc == 2 && strcmp(argv[1], "--self-test") == 0)
        return self_test();
    bool inventory = argc == 3 && strcmp(argv[1], "--descriptors") == 0;
    bool live = (argc == 6 || argc == 7) && strcmp(argv[1], "--stream") == 0;
    if (!inventory && !live) {
        fprintf(stderr, "Usage: %s --descriptors SYSFS_FILE | --self-test | --stream USB_NODE SYSFS_FILE SECONDS DEPTH [PAUSE_US]\n", argv[0]);
        return EXIT_FAILURE;
    }
    struct profile mode = {0};
    if (!read_profile(argv[inventory ? 2 : 3], &mode)) {
        fputs("D435i 1280x720@30 YUYV bulk RGB descriptors were not verified\n", stderr);
        return EXIT_FAILURE;
    }
    if (inventory) {
        printf("{\"format\":%u,\"frame\":%u,\"period_100ns\":%u,\"endpoint\":%u}\n",
               mode.format, mode.frame, mode.period, mode.endpoint);
        return EXIT_SUCCESS;
    }
    char *suffix;
    unsigned long duration = strtoul(argv[4], &suffix, 10);
    if (*suffix || duration < 1 || duration > 3600)
        return EXIT_FAILURE;
    unsigned long depth = strtoul(argv[5], &suffix, 10);
    if (*suffix || depth < 4 || depth > MAX_DEPTH)
        return EXIT_FAILURE;
    unsigned long pause = 0;
    if (argc == 7) {
        pause = strtoul(argv[6], &suffix, 10);
        if (*suffix || pause < 500 || pause > 10000)
            return EXIT_FAILURE;
    }
    struct sigaction signals = {.sa_handler=stop};
    sigemptyset(&signals.sa_mask);
    sigaction(SIGINT, &signals, NULL);
    sigaction(SIGTERM, &signals, NULL);
    return stream(argv[2], mode, (unsigned)duration, (unsigned)depth, (unsigned)pause);
}
