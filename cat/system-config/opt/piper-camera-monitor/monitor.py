"""Low-priority diagnostic monitor. No control or camera commands are sent."""
import argparse
from collections import deque
from datetime import datetime, timezone
import gzip
import ipaddress
import json
import os
from pathlib import Path
import re
import selectors
import signal
import struct
import subprocess
import time


MINORS = {}
CAMERA_IDS = ('cam0', 'cam1', 'cam2')
CAMERA_STATE = Path('/opt/piper-cat-rgb-uvc/cameras.json')
USB_DEVICES = Path('/sys/bus/usb/devices')
TRIGGER = Path('/run/piper-camera-monitor/trigger.json')
LOG_ROOT = Path('/var/log/piper-camera-monitor')
CAT_DATA = Path('/home/cat/Piper网线遥操数据')
ARM_APP = Path('/home/arm/piper_teleop_cat')
PREVIEW_PORT = 45441
KEEP_SECONDS = 86400
LOG_LIMIT = 64 << 20
TRACE_WINDOW = 24
CONTINUOUS_WINDOW = 30
CONTINUOUS_KEEP_SECONDS = 3600
USB_SLICE_FIELDS = ['completions', 'bytes', 'errors', 'short_completions',
                    'submissions', 'matched_completions', 'max_pending', 'max_request_wait_ms']
ARM_WIRE_FIELDS = ['arm_rx_unix', 'cat_send_mono', 'cat_health_mono', 'camera_error',
                   'cameras[sequence,cat_arrival_mono,cat_capture_mono]', 'status_sequence', 'arm_rx_mono']
TCP_FIELDS = {'rtt', 'rcv_rtt', 'retrans', 'bytes_retrans', 'bytes_received', 'bytes_acked',
              'bytes_sent', 'dsack_dups', 'delivery_rate', 'rwnd_limited', 'sndbuf_limited'}
TRACE_DQ = re.compile(r'(?P<t>\d+\.\d+): v4l2_dqbuf: minor = (?P<minor>\d+).*'
                      r'bytesused = (?P<bytes>\d+), flags = (?P<flags>[^,]+).*'
                      r'timestamp = (?P<frame>\d+),.*sequence = (?P<seq>\d+)')
JOURNAL_HITS = re.compile(r'V4L2 capture discontinuity|Rejected frame|Camera frame timeout|'
                          r'uvcvideo.*(?:status|error)|xhci.*(?:error|timeout)|'
                          r'reset SuperSpeed|USB disconnect|over.current', re.I)
STOPPING = False
CHECKPOINT = False


def stop(*args):
    global STOPPING
    STOPPING = True


def checkpoint(*args):
    global CHECKPOINT
    CHECKPOINT = True


def consume_checkpoint():
    global CHECKPOINT
    requested, CHECKPOINT = CHECKPOINT, False
    return requested


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def stamp():
    return datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S.%fZ')


def publish(path, payload):
    tmp = path.with_name('.' + path.name + '.tmp')
    with tmp.open('wb') as f:
        f.write(payload)
    tmp.replace(path)


def camera_ports():
    """Resolve camera IDs by USB serial after a port or video minor change."""
    try:
        rows = json.loads(CAMERA_STATE.read_text())['cameras']
        role = {r['serial']: r['role'] for r in rows}
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if len(role) != 3 or set(role.values()) != set(CAMERA_IDS):
        return {}
    found = {}
    for device in USB_DEVICES.glob('*-*'):
        if ':' in device.name:
            continue
        try:
            name = role.get((device/'serial').read_text().strip())
        except OSError:
            continue
        if name:
            if name in found:
                return {}
            found[name] = device.name
    return found


def usb_hubs(ports):
    return {port.rsplit('.', 1)[0] for port in ports if '.' in port}


def camera_minors():
    ports = {f'{port}:1.3': name for name, port in camera_ports().items()}
    found = {}
    for device in Path('/sys/class/video4linux').glob('video*'):
        try:
            name = ports.get((device/'device').resolve().name)
            if name and (device/'index').read_text().strip() == '0':
                found[int((device/'dev').read_text().split(':')[1])] = name
        except (OSError, ValueError):
            continue
    return found


class Archive:
    def __init__(self, directory, kind, fields=None):
        self.dir = directory
        self.kind = kind
        self.fields = fields
        self.rows = []
        self.opened = time.monotonic()

    def flush(self):
        if self.rows:
            data = {'fields': self.fields, 'rows': self.rows} if self.fields else self.rows
            publish(self.dir / f'{self.kind}-{stamp()}.json.gz', gzip.compress(compact(data).encode(), compresslevel=2))
            self.rows.clear()
        self.opened = time.monotonic()
        self.prune()

    def prune(self):
        files = []
        for f in self.dir.iterdir():
            if re.fullmatch(r'(incident|timeline|status|preview-link|continuous)-\d{8}T\d{6}\.\d{6}Z\.json\.gz', f.name):
                stat = f.stat()
                files.append((stat.st_mtime, stat.st_size, f))
        total = sum(size for _, size, _ in files)
        now = time.time()
        for written, size, f in sorted(files):
            keep = CONTINUOUS_KEEP_SECONDS if f.name.startswith('continuous-') else KEEP_SECONDS
            if now - written > keep or total > LOG_LIMIT:
                f.unlink()
                total -= size

    def flush_if_due(self):
        if time.monotonic() - self.opened >= 30 or len(self.rows) >= 4000:
            self.flush()

    def health(self, **data):
        publish(self.dir / 'health.json', (compact(dict(time_utc=stamp(), **data)) + '\n').encode())


class Sources:
    def __init__(self):
        self.selector = selectors.DefaultSelector()
        self.buffers = {}
        self.children = {}

    def add(self, name, fd):
        os.set_blocking(fd, False)
        self.selector.register(fd, selectors.EVENT_READ, name)
        self.buffers[name] = b''

    def start(self, name, args):
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        self.children[name] = proc
        self.add(name, proc.stdout.fileno())

    def stop_child(self, name):
        proc = self.children.pop(name, None)
        if proc is None:
            return
        if proc.stdout.fileno() in self.selector.get_map():
            self.selector.unregister(proc.stdout.fileno())
        self.buffers.pop(name, None)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        proc.stdout.close()

    def chunks(self):
        for item, _ in self.selector.select(.15):
            try:
                data = os.read(item.fd, 65536)
            except BlockingIOError:
                continue
            yield item.data, data

    def lines(self, name, chunk):
        *lines, self.buffers[name] = (self.buffers[name] + chunk).split(b'\n')
        return (line.decode(errors='replace') for line in lines)

    def close(self):
        for name in tuple(self.children):
            self.stop_child(name)
        self.selector.close()


def setup_trace(root):
    (root / 'tracing_on').write_text('0')
    (root / 'trace_clock').write_text('mono')
    (root / 'buffer_size_kb').write_text('256')
    camera_filter = ' || '.join(f'minor == {minor}' for minor in MINORS) or 'minor == -1'
    points = (
        ('v4l2/v4l2_dqbuf', camera_filter), ('v4l2/v4l2_qbuf', camera_filter),
        ('vb2/vb2_buf_done', 'type == 1'), ('vb2/vb2_qbuf', 'type == 1'),
    )
    for name, condition in points:
        event = root / 'events' / name
        (event / 'filter').write_text(condition)
        (event / 'enable').write_text('1')
    return os.open(root / 'trace_pipe', os.O_RDONLY | os.O_NONBLOCK)


class CatMonitor:
    def __init__(self, archive):
        self.archive = archive
        self.trace = deque(maxlen=20_000)
        self.usb = deque(maxlen=16_000)
        self.journal = deque(maxlen=600)
        self.continuous_trace = []
        self.continuous_usb = []
        self.continuous_since = time.monotonic()
        self.continuous_files = 0
        self.sequence = {}
        self.usb_latest = None
        self.trace_lines = 0
        self.usb_slices = 0
        self.payload_boundaries = 0
        self.urb_timing_records = 0
        self.trace_loss = 0
        self.usb_loss = 0
        self.triggers = []
        self.save_at = 0
        self.last_saved = 0
        self.saved = 0
        self.armed_at = time.monotonic()
        self.episodes = {}
        for path in self.episode_files():
            try:
                self.episodes[path] = path.stat().st_mtime_ns
            except FileNotFoundError:
                continue

    @staticmethod
    def episode_files():
        for subdir in ('raw', 'discarded'):
            with os.scandir(CAT_DATA / subdir) as entries:
                for e in entries:
                    if (e.name.startswith('episode_') and e.name.endswith(('.quality.json', '.status.json'))
                            and e.is_file(follow_symlinks=False)):
                        yield Path(e.path)

    def trigger(self, kind, **info):
        now = time.monotonic()
        details = dict(kind=kind, detected_mono=now, **info)
        self.archive.rows.append(details)
        if not self.triggers:
            self.save_at = max(now + 3, self.last_saved + 7)
        first_gap = kind == 'v4l2_frame_gap' and not any(
            event['kind'] == kind for event in self.triggers)
        if (not self.triggers or first_gap) and TRIGGER.parent.is_dir():
            publish(TRIGGER, (compact(details) + '\n').encode())
        if len(self.triggers) < 160:
            self.triggers.append(details)

    def camera_trace(self, line):
        now = time.monotonic()
        self.trace.append((now, line))
        self.continuous_trace.append(line)
        self.trace_lines += 1
        if 'LOST ' in line:
            self.trace_loss += 1
            self.archive.rows.append(dict(kind='trace_loss', mono=now, line=line))
        match = TRACE_DQ.search(line)
        if match is None:
            return
        name = MINORS.get(int(match['minor']))
        if name is None:
            return
        current = (int(match['seq']), int(match['frame']))
        previous = self.sequence.get(name)
        self.sequence[name] = current
        if previous and current[0] > previous[0] and current[1] > previous[1]:
            interval_ms = (current[1] - previous[1]) / 1e6
            # Discard trace startup and camera reopens. Record explicit
            # sequence jumps and large gaps from streams at 30 FPS.
            if now - self.armed_at >= 2 and (current[0] - previous[0] > 1 or interval_ms > 60):
                self.trigger('v4l2_frame_gap', camera=name, event_mono=float(match['t']),
                             sequence=[previous[0], current[0]], capture_gap_ms=round(interval_ms, 3))
        if 'ERROR' in match['flags'] and current[0] > 0:
            self.trigger('v4l2_bad_buffer', camera=name, event_mono=float(match['t']),
                         sequence=current[0], bytes=int(match['bytes']))

    def usb_record(self, line):
        data = json.loads(line)
        now = time.monotonic()
        self.usb.append((now, data))
        self.continuous_usb.append(data)
        if data['kind'] == 'usb_slice':
            self.usb_slices += 1
            return
        if data['kind'] == 'uvc_payload_boundary':
            self.payload_boundaries += 1
            return
        if data['kind'] in ('usb_urb_timing', 'usb_resubmit_delay'):
            self.urb_timing_records += 1
            return
        if data['kind'] == 'uvc_commit':
            self.archive.rows.append(data)
            return
        if data['kind'] == 'usb_tick':
            self.usb_latest = data
            self.usb_loss += data['monitor_dropped']
            self.archive.rows.append(data)
        elif data['kind'] == 'usb_completion_error':
            self.trigger('usb_error', completion=data)

    def kernel_message(self, line):
        if not JOURNAL_HITS.search(line):
            return
        if line.endswith('sequence=0'):
            return
        now = time.monotonic()
        self.journal.append((now, line))
        self.trigger('system_log', line=line)

    def scan_episodes(self):
        for p in self.episode_files():
            try:
                revised = p.stat().st_mtime_ns
                if self.episodes.get(p) == revised:
                    continue
                data = json.loads(p.read_text())
            except (FileNotFoundError, ValueError):
                continue
            self.episodes[p] = revised
            quality = data.get('quality') or data
            issues = quality.get('issues') or []
            warnings = quality.get('warnings') or []
            error = data.get('error') or quality.get('fatal_error')
            note = dict(file=p.name, frames=data.get('frames'), issues=issues, warnings=warnings, error=error)
            if (error or (issues and not all('Backspace' in i for i in issues)) or warnings):
                self.trigger('episode_quality', **note)
            else:
                self.archive.rows.append(dict(kind='episode_ok', mono=time.monotonic(), **note))

    def save_incident(self):
        now = time.monotonic()
        history = now - TRACE_WINDOW
        payload = dict(schema=2, captured_at_utc=stamp(), cat_mono=now,
                       coverage=dict(requested_seconds=TRACE_WINDOW, trace_lost_markers=self.trace_loss,
                                     usb_monitor_dropped=self.usb_loss),
                       triggers=self.triggers,
                       v4l2_trace=[line for at, line in self.trace if at >= history],
                       usb_slice_fields=USB_SLICE_FIELDS,
                       usb_slice_ms=10,
                       uvc_boundaries='confirmed by short completion or observed COMMIT size',
                       usb=[data for at, data in self.usb if at >= history],
                       journal=[line for at, line in self.journal if at >= history])
        name = f'incident-{stamp()}.json.gz'
        publish(self.archive.dir / name, gzip.compress(compact(payload).encode(), compresslevel=2))
        print(f'Saved {name} ({len(self.triggers)} signals, {len(payload["v4l2_trace"])} frame events, '
              f'{len(payload["usb"])} USB records)', flush=True)
        self.last_saved = now
        self.saved += 1
        self.triggers.clear()

    def save_continuous(self, *, closing=False):
        now = time.monotonic()
        if not closing and now - self.continuous_since < CONTINUOUS_WINDOW:
            return
        if self.continuous_trace or self.continuous_usb:
            window = dict(schema=2, start_mono=self.continuous_since, end_mono=now,
                          trace_lost_markers=self.trace_loss, usb_monitor_dropped=self.usb_loss,
                          usb_slice_ms=10, usb_slice_fields=USB_SLICE_FIELDS,
                          v4l2_trace=self.continuous_trace, usb=self.continuous_usb)
            name = f'continuous-{stamp()}.json.gz'
            publish(self.archive.dir / name, gzip.compress(compact(window).encode(), compresslevel=2))
            self.continuous_files += 1
            self.continuous_trace.clear()
            self.continuous_usb.clear()
            self.archive.prune()
        self.continuous_since = now

    def update_health(self):
        self.archive.health(mode='cat', since_mono=self.armed_at, cat_mono=time.monotonic(),
                            frame_sequences={k:v[0] for k,v in self.sequence.items()},
                            trace_lines=self.trace_lines, usb_slices=self.usb_slices,
                            payload_boundaries=self.payload_boundaries, urb_timing_records=self.urb_timing_records,
                            continuous_files=self.continuous_files,
                            trace_lost_markers=self.trace_loss, usb_monitor_dropped=self.usb_loss,
                            incidents_saved=self.saved, latest_usb_tick=self.usb_latest)


def _monitor_usb(sources, ports):
    sources.stop_child('usb')
    buses = {p.split('-', 1)[0] for p in ports.values()}
    # The usb_status helper is bound to one bus. Keep V4L2 diagnostics
    # running independently if one camera disconnects or changes buses.
    if len(ports) != 3 or len(buses) != 1:
        return
    device = Path('/dev') / f'usbmon{buses.pop()}'
    for _ in range(20):
        if device.exists():
            sources.start('usb', [str(Path(__file__).with_name('usb_status')), str(device),
                                  *(ports[name] for name in CAMERA_IDS)])
            break
        time.sleep(.05)


def run_cat(directory):
    archive = Archive(directory, 'timeline')
    monitor = CatMonitor(archive)
    sources = Sources()
    root = Path('/sys/kernel/tracing/instances') / f'piper-camera-watch-{os.getpid()}'
    usb_module = Path('/sys/module/usbmon')
    loaded_before = usb_module.exists()
    trace_fd = None
    try:
        if not loaded_before:
            subprocess.run(['/sbin/modprobe', 'usbmon'], check=True)
        ports = camera_ports()
        MINORS.clear()
        MINORS.update(camera_minors())
        root.mkdir()
        trace_fd = setup_trace(root)
        sources.add('trace', trace_fd)
        _monitor_usb(sources, ports)
        sources.start('journal', ['journalctl', '-b', '-f', '-n', '0', '-q', '--no-pager', '-o', 'short-monotonic',
                                  '_SYSTEMD_UNIT=piper-cat-video.service', '+', '_TRANSPORT=kernel'])
        (root / 'tracing_on').write_text('1')
        scan_at = health_at = time.monotonic()
        while not STOPPING:
            for source, chunk in sources.chunks():
                if not chunk and source != 'trace':
                    raise RuntimeError(source + ' reader stopped')
                for line in sources.lines(source, chunk):
                    if source == 'trace':
                        monitor.camera_trace(line)
                    elif source == 'usb':
                        monitor.usb_record(line)
                    else:
                        monitor.kernel_message(line)
            now = time.monotonic()
            if consume_checkpoint():
                monitor.trigger('requested_diagnostic_snapshot')
            if now >= scan_at:
                updated = camera_ports()
                if ports != updated:
                    ports = updated
                    _monitor_usb(sources, ports)
                current = camera_minors()
                if current != MINORS:
                    condition = ' || '.join(f'minor == {minor}' for minor in current) or 'minor == -1'
                    for name in ('v4l2_dqbuf', 'v4l2_qbuf'):
                        (root/'events/v4l2'/name/'filter').write_text(condition)
                    MINORS.clear()
                    MINORS.update(current)
                    monitor.sequence.clear()
                    monitor.armed_at = now
                monitor.scan_episodes()
                scan_at = now + 2
            if monitor.triggers and now >= monitor.save_at:
                monitor.save_incident()
            monitor.save_continuous()
            if now >= health_at:
                monitor.update_health()
                health_at = now + 5
            archive.flush_if_due()
    finally:
        try:
            if monitor.triggers:
                monitor.save_incident()
            monitor.save_continuous(closing=True)
            archive.flush()
        finally:
            sources.close()
            if trace_fd is not None:
                os.close(trace_fd)
            if root.exists():
                (root / 'tracing_on').write_text('0')
                root.rmdir()
            if not loaded_before and usb_module.exists():
                subprocess.run(['/sbin/modprobe', '-r', 'usbmon'], check=False)


class StatusCapture:
    header = b'{"type":"STATUS"'

    def __init__(self):
        self.pending = bytearray()
        self.packet_header = None
        self.stamp_scale = None

    @classmethod
    def command(cls, route):
        gate = ' and '.join(f'udp[{16+i}:4] = {int.from_bytes(cls.header[i:i+4], "big"):#010x}'
                            for i in range(0, 16, 4))
        interface, local, peer, port, _ = route
        selector = f'udp and src host {peer} and dst host {local} and src port {port} and ' + gate
        return ['tcpdump', '-i', interface, '-p', '-Q', 'in', '-s', '2048', '-B', '2048', '-U', '-w', '-', selector]

    def read(self, chunk):
        self.pending.extend(chunk)
        cursor = 0
        if self.packet_header is None:
            if len(self.pending) < 24:
                return
            magic = self.pending[:4]
            endian = '<' if magic in (b'\xd4\xc3\xb2\xa1', b'\x4d\x3c\xb2\xa1') else '>'
            self.stamp_scale = 1e9 if magic in (b'\x4d\x3c\xb2\xa1', b'\xa1\xb2\x3c\x4d') else 1e6
            if struct.unpack_from(endian + 'I', self.pending, 20)[0] != 1:
                raise ValueError('Expected Ethernet capture framing')
            self.packet_header = struct.Struct(endian + 'IIII')
            cursor = 24
        while len(self.pending) - cursor >= 16:
            seconds, fraction, size, _ = self.packet_header.unpack_from(self.pending, cursor)
            if size > 2048:
                raise ValueError('Invalid captured packet length')
            if len(self.pending) - cursor < 16 + size:
                break
            start = cursor + 16
            cursor = start + size
            pkt = self.pending[start:cursor]
            if len(pkt) < 50 or pkt[12:14] != b'\x08\x00':
                continue
            udp = 14 + (pkt[14] & 15) * 4
            end = udp + int.from_bytes(pkt[udp+4:udp+6], 'big')
            start = udp + 16
            if pkt[start:start+16] != self.header or end > len(pkt):
                continue
            try:
                msg = json.loads(pkt[start:end-32])
                acquisition = msg.get('acquisition') or {}
                cameras = {k:[v.get('number'),v.get('arrival_t'),v.get('t')]
                           for k,v in acquisition.get('cameras', {}).items()
                           if k in CAMERA_IDS}
                arm_wall = seconds + fraction/self.stamp_scale
                arm_mono = arm_wall - time.time() + time.monotonic()
                yield [arm_wall, msg.get('remote_time'), acquisition.get('t'), acquisition.get('error'),
                       cameras, msg.get('seq'), arm_mono]
            except (ValueError, AttributeError, TypeError):
                continue
        del self.pending[:cursor]


def selected_route():
    config = json.loads((ARM_APP / 'network.json').read_text())
    interface, local, peer, port, profile = (config[key] for key in (
        'interface', 'local_ip', 'peer_ip', 'control_port', 'connection_profile'))
    if (profile not in ('usb_rndis', 'ethernet') or not re.fullmatch(r'[a-zA-Z0-9_.-]{1,15}', interface)
            or type(port) is not int or not 1 <= port <= 65535):
        raise ValueError('Invalid direct camera status route')
    return interface, str(ipaddress.IPv4Address(local)), str(ipaddress.IPv4Address(peer)), port, profile


def net_counters(interface):
    root = Path('/sys/class/net') / interface
    keys = ('operstate', 'carrier', 'statistics/rx_bytes', 'statistics/tx_bytes',
            'statistics/rx_dropped', 'statistics/tx_dropped', 'statistics/rx_errors', 'statistics/tx_errors')
    stats = {}
    for key in keys:
        try:
            stats[key] = (root / key).read_text().strip()
        except OSError:
            stats[key] = None
    return stats


def preview_tcp(port_side):
    command = ['ss', '-Htin', 'state', 'established', '(', f'{port_side} = :{PREVIEW_PORT}', ')']
    try:
        output = subprocess.run(command, capture_output=True, text=True, timeout=.4, check=True).stdout
    except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError):
        return None
    flows = []
    for line in output.splitlines():
        if line[:1].isspace() and flows:
            for token in line.split():
                key, _, value = token.partition(':')
                if key in TCP_FIELDS:
                    flows[-1][key] = value
        else:
            fields = line.split()
            if len(fields) >= 4 and all(value.isdecimal() for value in fields[:2]):
                flows.append(dict(rx_queue_bytes=int(fields[0]), tx_queue_bytes=int(fields[1])))
    return flows


def run_arm(directory):
    archive = Archive(directory, 'status', ARM_WIRE_FIELDS)
    network = Archive(directory, 'preview-link')
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    sources = Sources()
    total = 0
    last = None
    route = None
    monitor = None
    health_at = route_at = time.monotonic()
    try:
        while not STOPPING:
            now = time.monotonic()
            if now >= route_at:
                route_at = now + 3
                try:
                    wanted = selected_route()
                except (OSError, ValueError, KeyError) as error:
                    print('Unable to read direct route:', error, flush=True)
                else:
                    if wanted != route or 'status' not in sources.children:
                        sources.stop_child('status')
                        route = wanted
                        monitor = StatusCapture()
                        sources.start('status', monitor.command(route))
            for name, chunk in sources.chunks():
                if not chunk:
                    sources.stop_child(name)
                    continue
                for row in monitor.read(chunk):
                    archive.rows.append(row)
                    total += 1
                    last = row
            if now >= health_at or consume_checkpoint():
                preview = dict(arm_mono=now, arm_unix=time.time(), boot_id=boot,
                               profile=route[-1] if route else None, tcp=preview_tcp('dport'),
                               interface=route[0] if route else None,
                               network=net_counters(route[0]) if route else {})
                network.rows.append(preview)
                archive.health(mode='arm', profile=route[-1] if route else None,
                               interface=route[0] if route else None, status_packets=total, latest=last,
                               preview=preview)
                health_at = now + 5
            archive.flush_if_due()
            network.flush_if_due()
    finally:
        sources.close()
        archive.flush()
        network.flush()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=('cat', 'arm'))
    parser.add_argument('--log-dir', type=Path, default=LOG_ROOT)
    args = parser.parse_args()
    args.log_dir.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGUSR1, checkpoint)
    (run_cat if args.mode == 'cat' else run_arm)(args.log_dir)


if __name__ == '__main__':
    main()
