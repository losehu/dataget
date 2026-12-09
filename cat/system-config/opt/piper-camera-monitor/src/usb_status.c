#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <poll.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

/* usbmon's binary ABI. Inspect only known UVC control and payload headers. */
struct mon_header {
    uint64_t id;
    uint8_t event, transfer, endpoint, device;
    uint16_t bus;
    uint8_t setup_flag, data_flag;
    int64_t seconds;
    int32_t microseconds, status;
    uint32_t length, captured;
    uint8_t setup[8];
    uint32_t interval, start_frame, transfer_flags, iso_descriptors;
};
struct mon_fetch { uint32_t *offsets; uint32_t count, flush; };
struct mon_stats { uint32_t queued, dropped; };
_Static_assert(offsetof(struct mon_header, status) == 28, "usbmon status field");
_Static_assert(offsetof(struct mon_header, length) == 32, "usbmon length field");
_Static_assert(sizeof(struct mon_header) == 64, "usbmon binary header size");
#define MON_STATS _IOR(0x92, 3, struct mon_stats)
#define MON_RING_SIZE _IO(0x92, 4)
#define MON_FETCH _IOWR(0x92, 7, struct mon_fetch)
#define CAMERAS 3
#define BATCH 256
#define RING_BYTES (1U << 20)
#define URB_SLOTS 24
#define RGB_STREAM_INTERFACE 4

struct request {
    uint64_t id;
    double submitted, completed;
    uint32_t size;
    int active;
};

struct payload {
    double first;
    uint32_t bytes, pts, scr;
    uint16_t sof;
    uint8_t length, flags, valid;
};

struct camera_stats {
    const char *port;
    int address;
    uint64_t completions, errors, bytes;
    double last_completion, max_gap;
    unsigned detailed_errors;
    uint32_t submits, paired, unmatched, pending, min_pending, bad_headers;
    unsigned char at_boundary;
    uint32_t max_payload, frame_bytes;
    struct request requests[URB_SLOTS];
    struct payload payload;
};
struct usb_slice {
    uint32_t packets, errors, short_packets, submissions, matched, pending_max;
    double max_wait_ms;
    uint64_t bytes;
};
static volatile sig_atomic_t running = 1;

static void stop(int signal_number) {
    (void)signal_number;
    running = 0;
}

static double clock_seconds(clockid_t id) {
    struct timespec t;
    clock_gettime(id, &t);
    return (double)t.tv_sec + (double)t.tv_nsec / 1e9;
}

static int read_address(const char *port) {
    char path[160];
    snprintf(path, sizeof path, "/sys/bus/usb/devices/%s/devnum", port);
    FILE *fp = fopen(path, "r");
    int address = -1;
    if (fp) {
        if (fscanf(fp, "%d", &address) != 1)
            address = -1;
        fclose(fp);
    }
    return address;
}

static uint32_t le32(const unsigned char *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static void reset_tracking(struct camera_stats *cam) {
    memset(cam->requests, 0, sizeof cam->requests);
    memset(&cam->payload, 0, sizeof cam->payload);
    cam->pending = 0;
    cam->min_pending = 0;
    cam->at_boundary = 0;
    cam->last_completion = 0;
}

static struct request *find_request(struct camera_stats *cam, uint64_t id, int allocate) {
    struct request *free = NULL;
    for (int i = 0; i < URB_SLOTS; ++i) {
        struct request *r = &cam->requests[i];
        if (r->id == id)
            return r;
        if (!r->active && (!free || r->completed < free->completed))
            free = r;
    }
    if (allocate && free) {
        *free = (struct request){.id = id};
        return free;
    }
    return NULL;
}

static void submit(struct camera_stats *cam, struct usb_slice *slice,
                   const struct mon_header *usb, double stamp, double offset, int n) {
    struct request *r = find_request(cam, usb->id, 1);
    ++cam->submits;
    ++slice->submissions;
    if (!r)
        return;
    if (!r->active)
        ++cam->pending;
    if (cam->pending > slice->pending_max)
        slice->pending_max = cam->pending;
    double requeue = r->completed ? (stamp - r->completed) * 1000 : 0;
    if (requeue >= 5 && requeue < 500)
        printf("{\"kind\":\"usb_resubmit_delay\",\"mono\":%.6f,\"camera\":\"cam%d\","
               "\"delay_ms\":%.3f,\"pending_after\":%u}\n", stamp - offset, n, requeue, cam->pending);
    r->submitted = stamp;
    r->size = usb->length;
    r->active = 1;
}

static int parse_uvc_header(struct payload *part, const unsigned char *data, size_t cap) {
    if (cap < 2)
        return 0;
    uint8_t bytes = data[0], flags = data[1];
    size_t needed = 2 + ((flags & 4) ? 4 : 0) + ((flags & 8) ? 6 : 0);
    if (bytes < needed || bytes > cap)
        return 0;
    part->length = bytes;
    part->flags = flags;
    size_t index = 2;
    if (flags & 4) {
        part->pts = le32(data + index);
        index += 4;
    }
    if (flags & 8) {
        part->scr = le32(data + index);
        part->sof = ((uint32_t)data[index + 4] | ((uint32_t)data[index + 5] << 8)) & 0x7ff;
    }
    return 1;
}

static void payload_complete(struct camera_stats *cam, const struct mon_header *usb,
                             const unsigned char *data, size_t cap, uint32_t requested,
                             double stamp, double offset, int n) {
    if (usb->status) {
        cam->at_boundary = 0;
        cam->payload = (struct payload){0};
        return;
    }
    struct payload *part = &cam->payload;
    if (cam->at_boundary && !usb->length)
        return; /* Keep sync across an empty completion at a known boundary. */
    if (cam->at_boundary) {
        *part = (struct payload){.first = stamp};
        part->valid = parse_uvc_header(part, data, cap);
        if (!part->valid)
            ++cam->bad_headers;
        cam->at_boundary = 0;
    }
    part->bytes += usb->length;
    int short_end = requested && usb->length < requested;
    if (!short_end && !(cam->max_payload && part->bytes >= cam->max_payload))
        return;
    if (part->valid)
        printf("{\"kind\":\"uvc_payload_boundary\",\"mono\":%.6f,\"start_mono\":%.6f,"
               "\"camera\":\"cam%d\",\"fid\":%u,\"eof\":%u,\"err\":%u,\"flags\":%u,"
               "\"header_bytes\":%u,\"payload_bytes\":%u,\"last_urb_bytes\":%u,"
               "\"negotiated_max_payload\":%u,\"pts\":%" PRIu32 ",\"stc\":%" PRIu32 ",\"sof\":%u}\n",
               stamp - offset, part->first - offset, n, part->flags & 1, !!(part->flags & 2),
               !!(part->flags & 0x40), part->flags, part->length, part->bytes,
               usb->length, cam->max_payload, part->pts, part->scr, part->sof);
    *part = (struct payload){0};
    cam->at_boundary = 1;
}

static void observe_commit(struct camera_stats *cam, const struct mon_header *usb,
                           const unsigned char *data, double stamp, double offset, int n) {
    const uint8_t *s = usb->setup;
    if (usb->setup_flag || usb->captured < 26 || usb->data_flag ||
            s[0] != 0x21 || s[1] != 1 || s[2] != 0 || s[3] != 2 ||
            s[4] != RGB_STREAM_INTERFACE || s[5] != 0)
        return;
    uint32_t max = le32(data + 22), size = le32(data + 18);
    if (!max || max > (8U << 20) || !size || size > (8U << 20))
        return;
    reset_tracking(cam);
    cam->max_payload = max;
    cam->frame_bytes = size;
    cam->at_boundary = 1;
    printf("{\"kind\":\"uvc_commit\",\"mono\":%.6f,\"camera\":\"cam%d\","
           "\"format\":%u,\"frame\":%u,\"interval_100ns\":%" PRIu32
           ",\"frame_bytes\":%" PRIu32 ",\"max_payload_bytes\":%" PRIu32 "}\n",
           stamp - offset, n, data[2], data[3], le32(data + 4), size, max);
}

static void complete(struct camera_stats *cam, struct usb_slice *slice,
                     const struct mon_header *usb, const unsigned char *data, size_t cap,
                     double stamp, double offset, int n) {
    struct request *r = find_request(cam, usb->id, 0);
    uint32_t requested = r ? r->size : 0;
    double delay = 0;
    uint32_t before = cam->pending;
    unsigned matched = r && r->active;
    if (matched) {
        delay = (stamp - r->submitted) * 1000;
        r->active = 0;
        --cam->pending;
        ++cam->paired;
        ++slice->matched;
        if (delay > slice->max_wait_ms)
            slice->max_wait_ms = delay;
    } else {
        ++cam->unmatched;
    }
    if (r)
        r->completed = stamp;
    double gap = cam->last_completion ? stamp - cam->last_completion : 0;
    if (gap > cam->max_gap)
        cam->max_gap = gap;
    if ((gap >= .005 && gap < .5) || (delay >= 8 && delay < 500))
        printf("{\"kind\":\"usb_urb_timing\",\"mono\":%.6f,\"camera\":\"cam%d\","
               "\"gap_ms\":%.3f,\"matched\":%u,\"wait_ms\":%.3f,\"pending_before\":%u,"
               "\"pending_min_since_previous_completion\":%u,\"requested\":%u,\"actual\":%u,\"status\":%d}\n",
               stamp - offset, n, gap * 1000, matched, delay, before, cam->min_pending,
               requested, usb->length, usb->status);
    cam->min_pending = cam->pending;
    cam->last_completion = stamp;
    ++cam->completions;
    cam->bytes += usb->length;
    ++slice->packets;
    slice->bytes += usb->length;
    slice->errors += usb->status != 0;
    slice->short_packets += requested && usb->length < requested;
    if (usb->status) {
        ++cam->errors;
        if (cam->detailed_errors++ < 20)
            printf("{\"kind\":\"usb_completion_error\",\"mono\":%.6f,\"wall\":%.6f,"
                   "\"camera\":\"cam%d\",\"usb_status\":%d,\"length\":%u}\n",
                   stamp - offset, stamp, n, usb->status, usb->length);
    }
    payload_complete(cam, usb, data, cap, requested, stamp, offset, n);
}

static void write_slice(int64_t bucket, double offset, struct usb_slice *slice) {
    printf("{\"kind\":\"usb_slice\",\"mono\":%.6f,\"cameras\":[",
           (double)bucket / 100 - offset);
    for (int i = 0; i < CAMERAS; ++i)
        printf("%s[%u,%" PRIu64 ",%u,%u,%u,%u,%u,%.3f]", i ? "," : "",
               slice[i].packets, slice[i].bytes, slice[i].errors, slice[i].short_packets,
               slice[i].submissions, slice[i].matched, slice[i].pending_max, slice[i].max_wait_ms);
    puts("]}");
    memset(slice, 0, CAMERAS * sizeof *slice);
}

static void write_tick(int fd, struct camera_stats *cameras, double now, double span, double offset) {
    struct mon_stats stats;
    if (ioctl(fd, MON_STATS, &stats) < 0) {
        perror("usbmon statistics");
        exit(1);
    }
    printf("{\"kind\":\"usb_tick\",\"mono\":%.6f,\"span_s\":%.3f,"
           "\"realtime_minus_mono\":%.6f,\"monitor_dropped\":%u,\"monitor_queued\":%u,\"cameras\":[",
           now, span, offset, stats.dropped, stats.queued);
    for (int i = 0; i < CAMERAS; ++i) {
        struct camera_stats *cam = &cameras[i];
        printf("%s{\"camera\":\"cam%d\",\"address\":%d,\"completions\":%" PRIu64
               ",\"errors\":%" PRIu64 ",\"bytes\":%" PRIu64 ",\"max_completion_gap_ms\":%.3f,"
               "\"submissions\":%u,\"matched\":%u,\"unmatched\":%u,\"pending\":%u,"
               "\"invalid_uvc_headers\":%u,\"max_payload\":%u,\"frame_bytes\":%u}",
               i ? "," : "", i, cam->address, cam->completions, cam->errors, cam->bytes, cam->max_gap * 1000,
               cam->submits, cam->paired, cam->unmatched, cam->pending, cam->bad_headers, cam->max_payload,
               cam->frame_bytes);
        int address = read_address(cam->port);
        if (address != cam->address || stats.dropped)
            reset_tracking(cam);
        if (address != cam->address) {
            cam->max_payload = 0;
            cam->frame_bytes = 0;
        }
        cam->address = address;
        cam->completions = cam->errors = cam->bytes = cam->detailed_errors = 0;
        cam->submits = cam->paired = cam->unmatched = cam->bad_headers = 0;
        cam->max_gap = 0;
    }
    puts("]}");
}

int main(int argc, char **argv) {
    if (argc != CAMERAS + 2) {
        fprintf(stderr, "Usage: usb_status /dev/usbmonN CAM0_PORT CAM1_PORT CAM2_PORT\n");
        return 2;
    }
    struct camera_stats cameras[CAMERAS] = {0};
    for (int i = 0; i < CAMERAS; ++i) {
        cameras[i].port = argv[i + 2];
        cameras[i].address = read_address(cameras[i].port);
    }
    signal(SIGINT, stop);
    signal(SIGTERM, stop);
    setvbuf(stdout, NULL, _IOLBF, 0);
    int fd = open(argv[1], O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0 || ioctl(fd, MON_RING_SIZE, RING_BYTES) < 0) {
        perror("open usbmon");
        if (fd >= 0)
            close(fd);
        return 1;
    }
    const unsigned char *ring = mmap(NULL, RING_BYTES, PROT_READ, MAP_SHARED, fd, 0);
    if (ring == MAP_FAILED) {
        perror("map usbmon");
        close(fd);
        return 1;
    }
    uint32_t offsets[BATCH], flush = 0;
    struct pollfd poll_fd = {.fd = fd, .events = POLLIN};
    double tick = clock_seconds(CLOCK_MONOTONIC);
    double wall_offset = clock_seconds(CLOCK_REALTIME) - tick;
    struct usb_slice slice[CAMERAS] = {0};
    int64_t bucket = 0;
    int failed = 0;
    while (running) {
        struct mon_fetch fetch = {.offsets = offsets, .count = BATCH, .flush = flush};
        if (ioctl(fd, MON_FETCH, &fetch) < 0) {
            if (errno != EAGAIN && errno != EINTR) {
                perror("fetch usbmon");
                failed = 1;
                break;
            }
            flush = 0;
            poll(&poll_fd, 1, 50);
        } else {
            flush = fetch.count;
            for (uint32_t i = 0; i < fetch.count; ++i) {
                if (offsets[i] > RING_BYTES - sizeof(struct mon_header))
                    continue;
                const unsigned char *record = ring + offsets[i];
                int video = record[9] == 3 && record[10] == 0x84 &&
                            (record[8] == 'C' || record[8] == 'S' || record[8] == 'E');
                int control = record[8] == 'S' && record[9] == 2 && record[10] == 0;
                if (!video && !control)
                    continue;
                struct mon_header usb;
                memcpy(&usb, record, sizeof usb);
                for (int n = 0; n < CAMERAS; ++n) {
                    struct camera_stats *cam = &cameras[n];
                    if (usb.device != cam->address)
                        continue;
                    double stamp = (double)usb.seconds + (double)usb.microseconds / 1e6;
                    const unsigned char *data = record + sizeof usb;
                    size_t remaining = RING_BYTES - offsets[i] - sizeof usb;
                    if (control) {
                        if (remaining >= usb.captured)
                            observe_commit(cam, &usb, data, stamp, wall_offset, n);
                        break;
                    }
                    int64_t sample_bucket = usb.seconds * 100 + usb.microseconds / 10000;
                    if (bucket && bucket != sample_bucket)
                        write_slice(bucket, wall_offset, slice);
                    bucket = sample_bucket;
                    if (usb.event == 'S')
                        submit(cam, &slice[n], &usb, stamp, wall_offset, n);
                    else
                        complete(cam, &slice[n], &usb, data,
                                 !usb.data_flag && usb.captured <= remaining ? usb.captured : 0,
                                 stamp, wall_offset, n);
                    break;
                }
            }
        }
        double now = clock_seconds(CLOCK_MONOTONIC);
        if (now - tick >= 1) {
            double next_offset = clock_seconds(CLOCK_REALTIME) - now;
            if (next_offset - wall_offset > .05 || wall_offset - next_offset > .05)
                for (int n = 0; n < CAMERAS; ++n)
                    reset_tracking(&cameras[n]);
            wall_offset = next_offset;
            write_tick(fd, cameras, now, now - tick, wall_offset);
            tick = now;
        }
    }
    munmap((void *)ring, RING_BYTES);
    close(fd);
    return failed;
}
