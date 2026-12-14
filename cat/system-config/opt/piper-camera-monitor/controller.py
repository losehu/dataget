"""Capture xHCI controller events in a private trace instance."""
from collections import Counter, deque
import gzip
import json
import os
from pathlib import Path
import re
import signal
import time

from monitor import Sources, compact, publish, stamp, camera_ports, usb_hubs

TRACE = Path('/sys/kernel/tracing')
OUTPUT = Path('/var/log/piper-camera-monitor/usb-controller')
UVC = Path('/var/log/piper-camera-monitor/uvc-history')
XHCI = Path('/sys/kernel/debug/usb/xhci/xhci-hcd.8.auto')
USB_ROOTS = {port.split('.')[0] for port in camera_ports().values()}
RPM_FILTER = ' || '.join([f'name ~ "{port}*"' for port in sorted(USB_ROOTS)] +
                         ['name ~ "xhci-hcd*"', 'name == "fc400000.usb"'])
RULES = {
    # xhci_handle_event takes the event ring TRB containing the real completion code.
    # xhci_handle_transfer logs the endpoint ring TRB and carries different fields.
    'xhci-hcd/xhci_handle_event': 'field2 > 16777216',
    'xhci-hcd/xhci_urb_giveback': (
        '(type == 2 && dir_in == 1 && length == 32768 && actual < 32768)'
        ' || (type == 3 && dir_in == 1)'
    ),
    'xhci-hcd/xhci_urb_dequeue': 'type == 2 || type == 3',
    'xhci-hcd/xhci_handle_port_status': '',
    'xhci-hcd/xhci_hub_status_data': '',
    'xhci-hcd/xhci_get_port_status': '',
    'xhci-hcd/xhci_handle_cmd_reset_ep': '',
    'xhci-hcd/xhci_handle_cmd_reset_dev': '',
    'xhci-hcd/xhci_handle_cmd_stop_ep': '',
    'xhci-hcd/xhci_dbg_cancel_urb': '',
    'rpm/rpm_suspend': RPM_FILTER,
    'rpm/rpm_resume': RPM_FILTER,
}
LINE = re.compile(r'\[(\d+)\]\s+\S+\s+(\d+\.\d+):\s+(\w+):\s+(.*)')
GIVEBACK = re.compile(r'^ep(\d+)(in|out)-(\w+): urb \S+ pipe \d+ slot (\d+) length (\d+)/(\d+)')
ADDR = re.compile(r'\b(?:[0-9a-f]{16}|0x[0-9a-f]{12,})\b', re.I)
STOP = False


def stop(*unused):
    global STOP
    STOP = True


def topology():
    slots, ports = {}, {}
    cameras = {port: name for name, port in camera_ports().items()}
    cameras.update(dict.fromkeys(usb_hubs(cameras), 'hub'))
    for f in (XHCI / 'devices').glob('*/name'):
        try:
            path = f.read_text().strip()
        except FileNotFoundError:
            continue
        slots[int(f.parent.name, 16)] = [path, cameras.get(path)]
    for f in (XHCI / 'ports').glob('*/portsc'):
        try:
            ports[f.parent.name] = f.read_text().strip()
        except FileNotFoundError:
            pass
    return {'slots': slots, 'root_ports': ports}


def retain(pattern, maximum, age):
    files = []
    for p in OUTPUT.glob(pattern):
        s = p.stat()
        files.append((s.st_mtime, s.st_size, p))
    total = sum(size for _, size, _ in files)
    deadline = time.time() - age
    for modified, size, p in sorted(files):
        if modified < deadline or total > maximum:
            p.unlink()
            total -= size


class History:
    def __init__(self, enabled):
        self.enabled = enabled
        self.started = time.monotonic()
        self.events = deque(maxlen=14000)
        self.batch = []
        self.topology = topology()
        self.loss = 0
        self.stats = Counter()
        self.archived = 0
        self.saved_windows = 0
        self.cursor = time.time_ns()

    def consume(self, line):
        if 'EVENTS DROPPED' in line or 'EVENTS LOST' in line:
            self.loss += 1
            return
        m = LINE.search(line)
        if not m:
            return
        cpu, instant, event, body = m.groups()
        uart = GIVEBACK.match(body) if event == 'xhci_urb_giveback' else None
        if uart:
            ep, direction, transfer, slot, actual, length = uart.groups()
            if transfer == 'intr' and self.topology['slots'].get(int(slot), [None, None])[1] != 'hub':
                return
            body = [int(slot), int(ep), direction, transfer, int(actual), int(length)]
        else:
            body = ADDR.sub('<address>', body)
        row = [float(instant), int(cpu), event, body]
        self.events.append(row)
        self.batch.append(row)
        self.stats[event] += 1

    def archive(self, now):
        for file in sorted(UVC.glob('incident-*.json.gz')):
            try:
                modified = file.stat().st_mtime_ns
                if modified <= self.cursor:
                    continue
                with gzip.open(file, 'rt') as stream:
                    report = json.load(stream)
            except FileNotFoundError:
                continue
            # Keep a small interval after the device-side frame gap as well.
            if now - report['cat_mono'] < 2:
                break
            self.cursor = modified
            triggers = [t for t in report.get('triggers', ()) if t['kind'] == 'v4l2_frame_gap']
            if not triggers:
                continue
            event = min(t['event_mono'] for t in triggers)
            if event < self.started:
                continue
            rows = [row for row in self.events if event - 2 <= row[0] <= event + 2]
            if not rows:
                continue
            data = self.record(rows, event_mono=event, uvc_archive=file.name, triggers=triggers)
            path = OUTPUT / f'incident-{stamp()}.json.gz'
            publish(path, gzip.compress(compact(data).encode(), compresslevel=1))
            self.archived += 1
            retain('incident-*.json.gz', 24 << 20, 7 * 86400)

    def record(self, rows, **fields):
        return dict(schema=1, fields=['mono', 'cpu', 'event', 'data'],
                    giveback_fields=['slot', 'endpoint', 'direction', 'type', 'actual_bytes', 'requested_bytes'],
                    topology=self.topology, trace_lost=self.loss, rows=rows, **fields)

    def flush(self, now):
        if self.batch:
            data = self.record(self.batch, start_mono=self.batch[0][0], end_mono=self.batch[-1][0])
            publish(OUTPUT / f'controller-{stamp()}.json.gz',
                    gzip.compress(compact(data).encode(), compresslevel=1))
            self.batch.clear()
            self.saved_windows += 1
            retain('controller-*.json.gz', 40 << 20, 3600)
        publish(OUTPUT/'health.json', compact(dict(mono=now, started=self.started, topology=self.topology,
                trace_lost=self.loss, events=dict(self.stats), archives=self.archived,
                windows=self.saved_windows, enabled=self.enabled)).encode())


def main():
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    OUTPUT.mkdir(parents=True, exist_ok=True, mode=0o700)
    instance = TRACE/'instances'/f'piper-usb-controller-{os.getpid()}'
    instance.mkdir()
    sources = Sources()
    fd = None
    try:
        (instance/'tracing_on').write_text('0')
        (instance/'trace_clock').write_text('mono')
        (instance/'buffer_size_kb').write_text('256')
        enabled = []
        for name, rule in RULES.items():
            target = instance/'events'/name
            if not target.is_dir():
                raise RuntimeError(f'Missing tracepoint {name}')
            if rule:
                (target/'filter').write_text(rule)
            (target/'enable').write_text('1')
            enabled.append(name)
        history = History(enabled)
        fd = os.open(instance/'trace_pipe', os.O_RDONLY | os.O_NONBLOCK)
        sources.add('xhci', fd)
        (instance/'tracing_on').write_text('1')
        flush_at = scan_at = time.monotonic() + 2
        while not STOP:
            for name, chunk in sources.chunks():
                if chunk:
                    for line in sources.lines(name, chunk):
                        history.consume(line)
            now = time.monotonic()
            if now >= scan_at:
                history.topology = topology()
                history.archive(now)
                scan_at = now + 2
            if now >= flush_at or len(history.batch) >= 2500:
                history.flush(now)
                flush_at = now + 10
    finally:
        sources.close()
        if fd is not None:
            os.close(fd)
        (instance/'tracing_on').write_text('0')
        instance.rmdir()


if __name__ == '__main__':
    main()
