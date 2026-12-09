/* Measure UVC queue-to-worker and worker execution time using perf tracepoints. */
#define _GNU_SOURCE
#include <inttypes.h>
#include <linux/perf_event.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

enum { QUEUE, ACTIVATE, START, END, WAKING, WAKEUP, SWITCH, TRACE_TYPES,
       MAX_CPUS = 64, RING_PAGES = 16, MAX_EVENTS = 32768, MAX_WORK = 256,
       MAX_HISTORY = 16384, MAX_CONTEXT = 128 };
static const char *names[] = {"workqueue/workqueue_queue_work", "workqueue/workqueue_activate_work",
    "workqueue/workqueue_execute_start", "workqueue/workqueue_execute_end",
    "sched/sched_waking", "sched/sched_wakeup", "sched/sched_switch"};
static volatile sig_atomic_t stopping;
static uint64_t lost, incomplete, count[TRACE_TYPES], completed;
static uint64_t max_wait, max_run, uvc_function, piper_uvc_function;
static bool verify, verified;

struct Ring {
    struct perf_event_mmap_page *head;
    int fd, kind;
    size_t mapped;
};

struct Event {
    uint64_t ns, worker, state;
    uint32_t tid, cpu, from, to;
    int32_t scheduled_cpu;
    int kind;
    bool uvc;
    char prev_comm[16], next_comm[16];
};

struct Work {
    uint64_t address, queued, activation, start, enqueued, activated, used;
    uint32_t queue_cpu, run_cpu, tid;
    int32_t scheduled_cpu;
};

static struct Work works[MAX_WORK];
static struct Event events[MAX_EVENTS];
static size_t used;
static struct Event history[MAX_HISTORY];
static uint64_t history_end;

static uint64_t now_ns(void)
{
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec*UINT64_C(1000000000) + now.tv_nsec;
}

static int read_id(const char *name)
{
    char path[160];
    snprintf(path, sizeof(path), "/sys/kernel/tracing/events/%s/id", name);
    FILE *file = fopen(path, "r");
    if (!file) return -1;
    int number = -1;
    if (fscanf(file, "%d", &number) != 1) number = -1;
    fclose(file);
    return number;
}

static void find_uvc_functions(void)
{
    FILE *file = fopen("/proc/kallsyms", "r");
    if (!file) return;
    char line[512], name[160], module[80];
    while (fgets(line, sizeof(line), file)) {
        uint64_t address;
        int fields = sscanf(line, "%" SCNx64 " %*c %159s %79s", &address, name, module);
        if (fields < 2 || strcmp(name,"uvc_video_copy_data_work") != 0)
            continue;
        if (fields == 3 && strcmp(module,"[piper_uvc]") == 0)
            piper_uvc_function = address;
        if (fields == 2 || strcmp(module,"[uvcvideo]") == 0)
            uvc_function = address;
    }
    fclose(file);
}

static int open_ring(struct Ring *ring, int cpu, int kind, int id, const char *filter)
{
    struct perf_event_attr settings = {
        .type = PERF_TYPE_TRACEPOINT,
        .size = sizeof(settings),
        .config = id,
        .sample_period = 1,
        .sample_type = PERF_SAMPLE_TID | PERF_SAMPLE_TIME | PERF_SAMPLE_CPU | PERF_SAMPLE_RAW,
        .disabled = 1,
        .use_clockid = 1,
        .clockid = CLOCK_MONOTONIC,
    };
    int fd = syscall(SYS_perf_event_open, &settings, -1, cpu, -1, PERF_FLAG_FD_CLOEXEC);
    if (fd < 0) return -1;
    if (filter && ioctl(fd, PERF_EVENT_IOC_SET_FILTER, filter) < 0) {
        perror("tracepoint perf filter");
        close(fd);
        return -1;
    }
    size_t length = (RING_PAGES + 1) * sysconf(_SC_PAGESIZE);
    void *mapping = mmap(NULL, length, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (mapping == MAP_FAILED) {
        close(fd);
        return -1;
    }
    *ring = (struct Ring){.head=mapping, .fd=fd, .kind=kind, .mapped=length};
    return 0;
}

static void ring_read(const struct Ring *ring, uint64_t pos, void *out, size_t n)
{
    const void *buffer = (const char *)ring->head + ring->head->data_offset;
    size_t capacity = ring->head->data_size;
    size_t offset = pos % capacity;
    size_t available = capacity - offset;
    size_t first = n < available ? n : available;
    memcpy(out, (const char *)buffer + offset, first);
    if (first < n) memcpy((char *)out+first, buffer, n-first);
}

static uint64_t u64(const char *data, size_t offset)
{
    uint64_t value;
    memcpy(&value, data+offset, sizeof(value));
    return value;
}

static uint32_t u32(const char *data, size_t offset)
{
    uint32_t value;
    memcpy(&value, data+offset, sizeof(value));
    return value;
}

static void add_sample(const char *data, size_t size, int kind)
{
    size_t raw_size = u32(data,32);
    const size_t minimum[] = {36,16,24,24,36,36,64};
    if (used == MAX_EVENTS || raw_size < minimum[kind] || raw_size > size-36) {
        lost++;
        return;
    }
    struct Event event = {.ns=u64(data,16), .tid=u32(data,12),
                          .cpu=u32(data,24), .kind=kind, .scheduled_cpu=-1};
    if (kind == SWITCH) {
        event.from = u32(data,60);
        event.state = u64(data,68);
        event.to = u32(data,92);
        memcpy(event.prev_comm,data+44,sizeof(event.prev_comm));
        memcpy(event.next_comm,data+76,sizeof(event.next_comm));
    } else if (kind == WAKING || kind == WAKEUP) {
        event.to = u32(data,60);
        event.scheduled_cpu = (int32_t)u32(data,68);
    } else {
        event.worker = u64(data,44);
        if (kind == QUEUE) event.scheduled_cpu = (int32_t)u32(data,68);
        if (kind == START || kind == END) {
            uint64_t callback = u64(data,52);
            event.uvc = callback && (callback == uvc_function || callback == piper_uvc_function);
        }
    }
    events[used++] = event;
}

static void drain(const struct Ring *ring)
{
    uint64_t head = __atomic_load_n(&ring->head->data_head, __ATOMIC_ACQUIRE);
    uint64_t tail = ring->head->data_tail;
    while (tail < head) {
        struct perf_event_header header;
        ring_read(ring, tail, &header, sizeof(header));
        if (header.size < sizeof(header) || header.size > head-tail) {
            lost++;
            tail = head;
            break;
        }
        char data[192];
        if (header.size <= sizeof(data)) {
            ring_read(ring, tail, data, header.size);
            if (header.type == PERF_RECORD_LOST && header.size >= 24) {
                lost += u64(data,16);
            } else if (header.type == PERF_RECORD_SAMPLE && header.size >= 52) {
                add_sample(data,header.size,ring->kind);
            }
        } else {
            lost++;
        }
        tail += header.size;
    }
    __atomic_store_n(&ring->head->data_tail, tail, __ATOMIC_RELEASE);
}

static int by_time(const void *a, const void *b)
{
    const struct Event *first = a, *second = b;
    return (first->ns>second->ns)-(first->ns<second->ns);
}

static struct Work *work_for(const struct Event *event)
{
    struct Work *oldest = &works[0];
    for (size_t i=0; i<MAX_WORK; i++) {
        if (works[i].address == event->worker) return &works[i];
        if (works[i].used < oldest->used) oldest = &works[i];
    }
    *oldest = (struct Work){.address=event->worker};
    return oldest;
}

static void print_comm(const char comm[16])
{
    putchar('"');
    for (size_t i=0; i<16 && comm[i]; i++) {
        unsigned char ch = (unsigned char)comm[i];
        if (ch == '"' || ch == '\\') printf("\\%c",ch);
        else if (ch < 32 || ch > 126) printf("\\u%04x",ch);
        else putchar(ch);
    }
    putchar('"');
}

static void print_context_event(const struct Event *event, bool *first)
{
    if (!*first) putchar(',');
    *first = false;
    if (event->kind == SWITCH) {
        printf("[%llu,\"switch\",%u,%u,%u,%llu,",
               (unsigned long long)event->ns,event->cpu,event->from,event->to,
               (unsigned long long)event->state);
        print_comm(event->prev_comm);
        putchar(',');
        print_comm(event->next_comm);
        putchar(']');
    } else if (event->kind == WAKING || event->kind == WAKEUP) {
        printf("[%" PRIu64 ",\"%s\",%u,%u,%u,%d]",event->ns,
               event->kind==WAKING ? "waking" : "wakeup",
               event->cpu,event->tid,event->to,event->scheduled_cpu);
    } else {
        printf("[%" PRIu64 ",\"%s\",%u,%u]",event->ns,
               event->uvc ? (event->kind==START ? "uvc_start" : "uvc_end")
                          : (event->kind==START ? "callback_start" : "callback_end"),
               event->cpu,event->tid);
    }
}

static void print_context(const struct Work *work)
{
    uint64_t oldest = history_end > MAX_HISTORY ? history_end-MAX_HISTORY : 0;
    uint64_t before = work->enqueued-UINT64_C(1000000);
    const struct Event *last_switch = NULL, *last_callback = NULL, *last_wakeup = NULL;
    uint64_t target_cpus = UINT64_C(1) << work->run_cpu;
    for (uint64_t i=history_end; i>oldest;) {
        const struct Event *e = &history[--i%MAX_HISTORY];
        if (e->ns>work->start) continue;
        if (e->ns>=before && (e->kind==WAKEUP || e->kind==WAKING) && e->to==work->tid &&
            e->scheduled_cpu>=0 && e->scheduled_cpu<MAX_CPUS)
            target_cpus |= UINT64_C(1) << e->scheduled_cpu;
        if (e->ns<before && !last_switch && e->kind==SWITCH &&
            (e->from==work->tid || e->to==work->tid))
            last_switch = e;
        if (e->ns<before && !last_callback && (e->kind==START || e->kind==END) &&
            e->tid==work->tid)
            last_callback = e;
        if (e->ns<before && !last_wakeup && e->kind==WAKEUP && e->to==work->tid)
            last_wakeup = e;
        if (e->ns<before && last_switch && last_callback && last_wakeup) break;
    }
    fputs(",\"scheduler_scope\":\"unbound_workers\",\"scheduler\":[",stdout);
    bool first = true;
    if (last_switch) print_context_event(last_switch,&first);
    if (last_callback) print_context_event(last_callback,&first);
    if (last_wakeup) print_context_event(last_wakeup,&first);
    uint64_t preceding_cpus = target_cpus;
    for (uint64_t i=history_end; preceding_cpus && i>oldest;) {
        const struct Event *e = &history[--i%MAX_HISTORY];
        if (e->ns<before && e->kind==SWITCH && (preceding_cpus>>e->cpu & 1)) {
            if (e != last_switch) print_context_event(e,&first);
            preceding_cpus &= ~(UINT64_C(1) << e->cpu);
        }
    }
    unsigned included = 0;
    bool truncated = false;
    for (uint64_t i=oldest; i<history_end; i++) {
        const struct Event *e = &history[i%MAX_HISTORY];
        if (e->ns<before || e->ns>work->start) continue;
        bool relevant = e->kind==SWITCH
            ? e->from==work->tid || e->to==work->tid || (target_cpus>>e->cpu & 1)
            : (e->kind==WAKING || e->kind==WAKEUP) ? e->to==work->tid : e->tid==work->tid;
        if (!relevant) continue;
        if (included==MAX_CONTEXT) {
            truncated = true;
            break;
        }
        print_context_event(e,&first);
        included++;
    }
    printf("],\"scheduler_truncated\":%s",truncated ? "true" : "false");
}

static void consume(const struct Event *event)
{
    if (event->kind>=WAKING || event->kind==START || event->kind==END)
        history[history_end++%MAX_HISTORY] = *event;
    if (event->kind>=WAKING) {
        count[event->kind]++;
        return;
    }
    if ((event->kind==START || event->kind==END) && !event->uvc) return;
    if (event->kind == ACTIVATE) {
        for (size_t i=0; i<MAX_WORK; i++) {
            if (works[i].address == event->worker && works[i].queued) {
                works[i].activation = event->ns;
                count[ACTIVATE]++;
                break;
            }
        }
        return;
    }
    count[event->kind]++;
    struct Work *work = work_for(event);
    work->used = event->ns;
    if (event->kind == QUEUE) {
        work->queued = event->ns;
        work->activation = 0;
        work->queue_cpu = event->cpu;
        work->scheduled_cpu = event->scheduled_cpu;
    } else if (event->kind == START) {
        work->start = event->ns;
        work->enqueued = work->queued;
        work->activated = work->activation;
        work->queued = 0;
        work->tid = event->tid;
        work->run_cpu = event->cpu;
    } else if (work->start && work->enqueued && event->ns >= work->start &&
               work->start >= work->enqueued && event->tid == work->tid) {
        uint64_t wait = (work->start-work->enqueued)/1000;
        uint64_t run = (event->ns-work->start)/1000;
        completed++;
        if (wait > max_wait) max_wait = wait;
        if (run > max_run) max_run = run;
        bool sample = verify && !verified && completed>=100;
        if (wait >= 750 || run >= 500 || sample) {
            printf("{\"kind\":\"%s\",\"mono_ns\":%" PRIu64 ",\"queue_ns\":%" PRIu64
                   ",\"activate_ns\":%" PRIu64 ",\"start_ns\":%" PRIu64 ",\"wait_us\":%" PRIu64
                   ",\"run_us\":%" PRIu64 ",\"tid\":%u,\"queue_cpu\":%u"
                   ",\"scheduled_cpu\":%d,\"run_cpu\":%u,\"end_cpu\":%u",
                   sample ? "verification" : "delay",event->ns,work->enqueued,work->activated,work->start,wait,run,work->tid,
                   work->queue_cpu,work->scheduled_cpu,work->run_cpu,event->cpu);
            print_context(work);
            fputs("}\n",stdout);
            if (sample) verified = true;
        }
        work->start = 0;
        work->enqueued = 0;
    } else {
        incomplete++;
    }
}

static void summarize(uint64_t now)
{
    printf("{\"kind\":\"summary\",\"mono_ns\":%" PRIu64
           ",\"queued\":%" PRIu64 ",\"activated\":%" PRIu64 ",\"started\":%" PRIu64 ",\"ended\":%" PRIu64
           ",\"matched\":%" PRIu64 ",\"incomplete\":%" PRIu64 ",\"lost\":%" PRIu64
           ",\"max_wait_us\":%" PRIu64 ",\"max_run_us\":%" PRIu64
           ",\"waking_events\":%" PRIu64 ",\"wakeup_events\":%" PRIu64 ",\"switch_events\":%" PRIu64 "}\n",
           now,count[QUEUE],count[ACTIVATE],count[START],count[END],completed,incomplete,lost,max_wait,max_run,
           count[WAKING],count[WAKEUP],count[SWITCH]);
    max_wait = max_run = 0;
}

static void stop(int sig)
{
    (void)sig;
    stopping = 1;
}

int main(int argc, char **argv)
{
    if (argc==2 && !strcmp(argv[1],"--verify")) verify = true;
    else if (argc!=1) return 2;
    find_uvc_functions();
    long cpus = sysconf(_SC_NPROCESSORS_CONF);
    if (!uvc_function || cpus<=0 || cpus>MAX_CPUS) {
        fputs("Cannot identify UVC worker or CPUs\n",stderr);
        return 1;
    }
    char filter[96];
    if (piper_uvc_function)
        snprintf(filter,sizeof(filter),"function == 0x%" PRIx64 " || function == 0x%" PRIx64,
                 uvc_function,piper_uvc_function);
    else
        snprintf(filter,sizeof(filter),"function == 0x%" PRIx64,uvc_function);
    struct Ring rings[MAX_CPUS*TRACE_TYPES];
    size_t total = 0;
    for (int kind=0; kind<TRACE_TYPES; kind++) {
        int id = read_id(names[kind]);
        if (id<0) {
            fprintf(stderr,"Missing tracepoint %s\n",names[kind]);
            return 1;
        }
        for (int cpu=0; cpu<cpus; cpu++) {
            const char *selected = kind==QUEUE ? filter : NULL;
            if (kind==WAKING || kind==WAKEUP)
                selected = "comm ~ \"kworker/u*\"";
            if (kind==SWITCH)
                selected = "prev_comm ~ \"kworker/u*\" || next_comm ~ \"kworker/u*\"";
            if (open_ring(&rings[total],cpu,kind,id,selected)<0) {
                perror(names[kind]);
                return 1;
            }
            total++;
        }
    }
    signal(SIGTERM,stop);
    signal(SIGINT,stop);
    setvbuf(stdout,NULL,_IOLBF,0);
    for (size_t i=0; i<total; i++)
        if (ioctl(rings[i].fd,PERF_EVENT_IOC_ENABLE,0) < 0) {
            perror("perf enable");
            return 1;
        }
    uint64_t summary_at = now_ns()+UINT64_C(1000000000);
    const struct timespec sleep_time = {.tv_nsec=20000000};
    while (!stopping) {
        uint64_t restore = now_ns()-UINT64_C(2000000);
        for (size_t i=0; i<total; i++) drain(&rings[i]);
        qsort(events,used,sizeof(*events),by_time);
        size_t consumed = 0;
        while (consumed<used && events[consumed].ns<=restore) consume(&events[consumed++]);
        memmove(events,events+consumed,(used-consumed)*sizeof(*events));
        used -= consumed;
        uint64_t now = now_ns();
        if (now>=summary_at) {
            summarize(now);
            summary_at = now+UINT64_C(5000000000);
        }
        nanosleep(&sleep_time,NULL);
    }
    for (size_t i=0; i<total; i++) {
        munmap(rings[i].head,rings[i].mapped);
        close(rings[i].fd);
    }
    return 0;
}
