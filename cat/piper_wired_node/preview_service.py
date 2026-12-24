"""NVIDIA-local capture/record; bounded latest-frame preview is disposable."""
import gc
import queue
import follow_gate
from catalog_service import Catalog
import hmac
import io
from itertools import product
import json
import os
from contextlib import contextmanager
from pathlib import Path
import secrets
import select
import signal
import socket
import struct
import threading
import time

from wired_common import ROOT,assert_wired,config,key_bytes
from transport_profiles import endpoint_profiles
from camera_modes import verify_mode
from local_capture import CameraFailure, CameraNotReady, LocalCameras, local_event
from local_recorder import LocalRecorder

# Preview and control share the direct link. This cap covers all cameras together.
PREVIEW_RATES = dict.fromkeys(('usb_rndis', 'ethernet', 'wifi'), 1024 * 1024)
SPLIT_MAGIC = b'PIPER2PV'
WIFI_PREVIEW_RATE = 320 * 1024
# The host measures bag sway in the wrist view, which needs about 15 pictures a
# second. The other views only need to look alive, so the total stays the same.
WRIST_STEP = 2       # every second 30 fps frame
OTHER_EVERY = 4      # one picture of each other view per four of the wrist
WRIST_PACE = 640 * 1024      # while one picture is on its way
WRIST_CREDIT = 32 * 1024     # the average stays below WIFI_PREVIEW_RATE


def exact(conn,count):
    data=bytearray()
    while len(data)<count:
        block=conn.recv(count-len(data))
        if not block:raise EOFError('Viewer disconnected')
        data.extend(block)
    return bytes(data)


def send_preview(conn,packet,stopped,shutdown,byte_rate=None, *, split=False):
    # A slow receiver may hold a partial TCP packet. Keep that one packet, while
    # the independent capture/record threads continue; never queue old previews.
    view=memoryview(packet);offset=0
    chunk_size=3072 if split and byte_rate in (WIFI_PREVIEW_RATE, WRIST_PACE) else (8192 if byte_rate else 65536)
    deadline = time.monotonic() + 1.0 if split else None
    while offset<len(view) and not stopped.is_set() and not shutdown.is_set():
        # A partial frame must never be followed by a different header on the
        # same TCP stream. Retire just this preview socket if it stops draining.
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError('Preview receiver stalled')
        try:
            written=conn.send(view[offset:offset+chunk_size])
            if not written:raise EOFError('Preview receiver disconnected')
            offset+=written
            if byte_rate:
                # Never send an accumulated burst when ARM resumes reading.
                stopped.wait(written/byte_rate)
        except socket.timeout:continue


def preview_image(frame, profile, *, wireless=False):
    raw = frame['jpeg']
    width, height = frame['width'], frame['height']
    if profile not in PREVIEW_RATES:
        quality = None if frame.get('capture_pixel_format') == 'MJPG' else 95
        return raw, width, height, quality
    # Only the disposable preview is downsized. LocalCameras retains the
    # original JPEG byte-for-byte for the writer.
    from PIL import Image
    edge, quality = (384, 60) if wireless else (480, 75)
    size = (edge, height * edge // width)
    try:
        source = Image.open(io.BytesIO(raw))
    except Image.DecompressionBombError as error:
        raise ValueError('Invalid preview JPEG dimensions') from error
    with source:
        if source.format != 'JPEG' or source.size != (width, height):
            raise ValueError('Invalid preview JPEG format or dimensions')
        source.draft('RGB', size)
        preview = source.resize(size, getattr(Image,'Resampling',Image).BILINEAR)
        output = io.BytesIO()
        preview.save(output, format='JPEG', quality=quality)
    return output.getvalue(), *size, quality


def synchronized_preview_set(cameras, names, previous, max_skew, now):
    """Pick the freshest complete set from the capture buffers without consuming them."""
    with cameras.lock:
        tracks = [
            [frame for frame in cameras.buffers[name]
             if frame['clock_valid'] and now-frame['t'] <= .2
             and now-frame['arrival_t'] <= .2
             and frame['number'] > previous.get(name, -1)]
            for name in names
        ]
    best = None
    best_key = (-float('inf'), 0.)
    for group in product(*tracks):
        times = [frame['t'] for frame in group]
        earliest = min(times)
        skew = max(times)-earliest
        key = (earliest, -skew)
        if skew <= max_skew and key > best_key:
            best, best_key = group, key
    return best


def next_preview(cameras, name, previous, step, now):
    """The next evenly spaced frame, or the newest one after falling behind."""
    with cameras.lock:
        frames = [frame for frame in cameras.buffers[name]
                  if frame['clock_valid'] and now-frame['t'] <= .2 and now-frame['arrival_t'] <= .2]
    if name in previous:
        frames = [frame for frame in frames if frame['number'] >= previous[name]+step]
    if not frames:
        return None
    oldest = min(frames, key=lambda frame: frame['number'])
    if name in previous and now-oldest['t'] <= .15:
        return oldest
    return max(frames, key=lambda frame: frame['number'])


def wrist_schedule(cameras, configured, previous, state, now):
    """Pictures due now as (camera, frame). The wrist view sets the pace."""
    wrist = next(camera for camera in configured if camera.get('role') == 'wrist')
    others = [camera for camera in configured if camera is not wrist]
    frame = next_preview(cameras, wrist['name'], previous, WRIST_STEP, now)
    # A silent wrist camera must not freeze the other views.
    if frame is None and now-state['at'] < .15:
        return []
    due = [(wrist, frame)] if frame is not None else []
    for index, camera in enumerate(others):
        # Spread them out, so two never delay the same wrist picture.
        if state['credit'] > 0 and state['tick'] % OTHER_EVERY == index*OTHER_EVERY//len(others):
            other = next_preview(cameras, camera['name'], previous, 1, now)
            if other is not None:
                due.append((camera, other))
    state.update(at=now, tick=state['tick']+1)
    return due


@contextmanager
def camera_memory():
    if os.environ.get('PIPER_CAMERA_MEMORY')!='1':
        yield
        return
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as lease:
        lease.settimeout(3)
        lease.connect('/run/piper-camera-memory.sock')
        if lease.recv(1)!=b'1':
            raise RuntimeError('相机内存频率准备失败')
        yield


def session(conn,address,profiles,key,shutdown,server=None):
    local_ip=conn.getsockname()[0]
    selected=next((p for p in profiles if p['local_ip']==local_ip and p['peer_ip']==address[0]),None)
    if selected is None:raise ValueError('Viewer is not on an allowlisted direct link')
    assert_wired(selected)
    profile=selected.get('connection_profile','ethernet')
    preview_rate=PREVIEW_RATES.get(profile)
    conn.settimeout(2);conn.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
    conn.setsockopt(socket.SOL_SOCKET,socket.SO_SNDBUF,32768 if preview_rate else 262144)
    # Existing viewers treat this as a random challenge. An upgraded viewer
    # proves its choice of protocol with a separate authenticated domain.
    nonce = SPLIT_MAGIC + secrets.token_bytes(24) if server is not None else secrets.token_bytes(32)
    conn.sendall(nonce)
    proof = exact(conn,32)
    split = server is not None and hmac.compare_digest(
        hmac.digest(key,b'video-split-v1'+nonce,'sha256'), proof)
    if not split and not hmac.compare_digest(hmac.digest(key,b'video-auth'+nonce,'sha256'),proof):
        raise ValueError('Invalid viewer authentication')
    if not split:
        conn.setsockopt(socket.IPPROTO_IP,socket.IP_TOS,0x20)
    length=struct.unpack('!I',exact(conn,4))[0]
    if not 1<=length<=1024:raise ValueError('Invalid mode negotiation')
    body=exact(conn,length)
    # Bind this session's preview and writer to the same authenticated mapping.
    # A reconnect starts again from the hardware inventory registered on Cat.
    registered = json.loads((ROOT/'config.json').read_text())
    negotiated = verify_mode(body, exact(conn,32), key, nonce, registered)
    cameras_cfg = dict(registered, **negotiated)
    with camera_memory():
        listener = (server, local_ip, address[0]) if split else None
        stream(conn,shutdown,key,nonce,profile,preview_rate,cameras_cfg,listener=listener)


def send_camera_failure(conn, key, error):
    """Terminal, signed header only. Never wait for a slow or disconnected viewer."""
    body = json.dumps({'error': str(error)[:300]}, separators=(',', ':')).encode()
    packet = struct.pack('!I', len(body)) + body + hmac.digest(key, body, 'sha256')
    try:
        conn.setblocking(False)
        conn.sendall(packet)
        conn.shutdown(socket.SHUT_WR)
    except OSError:
        # The link may be full or already closed. No second write on this stream.
        pass


def preview_loop(conn, key, cameras, cameras_cfg, profile, preview_rate, stopped, shutdown, *, split=False):
    names = [camera['name'] for camera in cameras_cfg['cameras']]
    max_skew = cameras_cfg.get('max_camera_skew_ms', 25) / 1000
    wireless = split and profile == 'wifi'
    wrist = wireless and sum(camera.get('role') == 'wrist' for camera in cameras_cfg['cameras']) == 1
    if wireless:
        preview_rate = WRIST_PACE if wrist else WIFI_PREVIEW_RATE
    period = .01 if wrist else .125 if wireless else .1
    previous = {}
    preview_drops = {}
    deadline = last_sent = time.monotonic()
    state = dict(at=last_sent, tick=0, credit=0)
    refilled = last_sent
    while not stopped.is_set() and not shutdown.is_set():
        delay = deadline - time.monotonic()
        if delay > 0 and stopped.wait(delay):
            break
        now = time.monotonic()
        deadline = now + period
        if split:
            # No upstream data is legal after the proof. Detect EOF even if
            # no complete image set is available. Bound half-open idle sockets.
            if select.select([conn], [], [], 0)[0]:
                raise EOFError('Preview socket closed or unexpected input')
            if now - last_sent > 2.5:
                raise TimeoutError('No fresh preview images')
        else:
            try:
                cameras.latest()
            except CameraNotReady:
                continue
        if wrist:
            state['credit'] = min(WRIST_CREDIT, state['credit'] + (now-refilled)*WIFI_PREVIEW_RATE)
            refilled = now
            pictures = wrist_schedule(cameras, cameras_cfg['cameras'], previous, state, now)
        else:
            frames = synchronized_preview_set(cameras, names, previous, max_skew, time.monotonic())
            if frames is None:
                continue
            pictures = zip(cameras_cfg['cameras'], frames)
        for camera, frame in pictures:
            if stopped.is_set() or shutdown.is_set():
                return
            name=camera['name']
            previous[name]=frame['number']
            # Only this disposable thumbnail can be skipped. Never catch a
            # socket failure here: the receiver may have a partial packet.
            try:
                raw,width,height,quality=preview_image(frame,profile,wireless=wireless)
            except (OSError, ValueError, SyntaxError, struct.error, OverflowError, IndexError) as error:
                count=preview_drops[name]=preview_drops.get(name,0)+1
                if count == 1 or count % 30 == 0:
                    print('Dropped preview JPEG camera=%s frame=%d total=%d error=%s: %s' %
                          (name,frame['number'],count,type(error).__name__,str(error)[:160]),flush=True)
                continue
            header=dict(name=name,serial=camera['serial'],factory_serial=camera.get('factory_serial',''),
                t=frame['t'],number=frame['number'],flags=frame['flags'],size=len(raw),
                width=width,height=height,format='JPEG',jpeg_quality=quality,preview_only=True,
                capture_width=frame['width'],capture_height=frame['height'],capture_fps=cameras_cfg['fps'])
            header.update({k:frame.get(k) for k in ['usb_speed_mbps','usb_path','usb_serial']})
            if camera.get('pixel_format') == 'MJPG':
                header['capture_pixel_format'] = frame['capture_pixel_format']
            body=json.dumps(header,separators=(',',':'),allow_nan=False).encode()
            send_preview(conn,struct.pack('!I',len(body))+body+raw+hmac.digest(key,body+raw,'sha256'),
                         stopped,shutdown,preview_rate,split=split)
            state['credit'] -= len(raw)
            last_sent = time.monotonic()


def preview_auth(conn, key, nonce):
    # A proof from an old recording or a previous preview connection cannot
    # be used to subscribe again. Bound total handshake time, even for drips.
    deadline = time.monotonic() + .8
    conn.settimeout(.8)
    challenge = secrets.token_bytes(32)
    conn.sendall(challenge)
    proof = bytearray()
    while len(proof) < 32:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Preview authentication timed out')
        conn.settimeout(remaining)
        block = conn.recv(32-len(proof))
        if not block:
            raise EOFError('Preview authentication closed')
        proof.extend(block)
    expected = hmac.digest(key, b'preview-auth-v1'+nonce+challenge, 'sha256')
    if not hmac.compare_digest(expected, proof):
        raise ValueError('Invalid preview authentication')
    return hmac.digest(key, b'preview-key-v1'+nonce+challenge, 'sha256')


def preview_listener(listener, key, nonce, cameras, cfg, profile, rate, stopped, shutdown):
    server, local_ip, peer_ip = listener
    while not stopped.is_set() and not shutdown.is_set():
        try:
            if not select.select([server], [], [], .1)[0]:
                continue
            if stopped.is_set() or shutdown.is_set():
                return
            conn, address = server.accept()
            with conn:
                if address[0] != peer_ip or conn.getsockname()[0] != local_ip:
                    raise ValueError('Preview peer does not match recording connection')
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0x20)
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384 if profile == 'wifi' else 32768)
                frame_key = preview_auth(conn, key, nonce)
                conn.settimeout(.2)
                preview_loop(conn, frame_key, cameras, cfg, profile, rate, stopped, shutdown, split=True)
        except Exception as error:
            # Never call recorder.fail() or close cameras for a viewer fault.
            if not stopped.is_set() and not shutdown.is_set():
                print('Preview only disconnected (%s): %s: %s' %
                      (profile, type(error).__name__, str(error)[:160]), flush=True)
                stopped.wait(.05)


def base_status_packet(key, nonce, status):
    body = json.dumps(status, separators=(',', ':'), allow_nan=False).encode()
    if not 1 <= len(body) <= 4096:
        raise ValueError('Invalid local joystick status size')
    return (struct.pack('!I', len(body)) + body +
            hmac.digest(key, b'base-status-v1'+nonce+body, 'sha256'))


def stream(conn,shutdown,key,nonce,profile,preview_rate,cameras_cfg,*,listener=None):
    try:
        cameras=LocalCameras(cameras_cfg)
    except CameraFailure as error:
        if not shutdown.is_set():
            send_camera_failure(conn, key, error)
        raise
    try:
        recorder=LocalRecorder(cameras,profile)
    except BaseException:
        cameras.close()
        raise
    stopped=threading.Event();threads=[]
    base_requested = threading.Event()
    pending_status = b''
    catalog = Catalog(recorder, stopped)
    gate = None
    last_command=time.monotonic()
    def receive_commands():
        nonlocal last_command, gate
        try:
            while not stopped.is_set():
                try:prefix=conn.recv(4)
                except socket.timeout:
                    if time.monotonic()-last_command>2:raise TimeoutError('Recording control heartbeat expired')
                    continue
                if not prefix:raise EOFError('Recording control connection closed')
                prefix+=exact(conn,4-len(prefix))
                size=struct.unpack('!I',prefix)[0]
                if not 1<=size<=1048576:raise ValueError('Invalid record command size')
                body=exact(conn,size);signature=exact(conn,32)
                if not hmac.compare_digest(hmac.digest(key,b'video-command'+nonce+body,'sha256'),signature):
                    raise ValueError('Invalid recording command authentication')
                message=json.loads(body)
                last_command=time.monotonic()
                if message['type']=='KEEPALIVE':
                    if message.get('following') is True and gate is None:
                        gate = follow_gate.hold()
                    elif gate is not None and message.get('following') is False:
                        gate.close()
                        gate = None
                    if listener is not None and message.get('base_status_v1') is True:
                        base_requested.set()
                else:
                    if listener is not None and message['type']=='CATALOG':
                        catalog.requests.put_nowait(message)
                    else:
                        recorder.command(message)
        except Exception as error:
            if not stopped.is_set():
                print('Recording control disconnected: '+str(error),flush=True)
                try:
                    recorder.fail(error)
                finally:
                    stopped.set()
    # status() shares the recorder command lock and commits the report to
    # disk. Only immutable, completed snapshots cross into camera health.
    record_snapshot = None
    def publish_record():
        nonlocal record_snapshot
        while not stopped.is_set():
            try:
                record_snapshot = recorder.status()
            except OSError:
                # status() already notifies the safety endpoint on write failure.
                record_snapshot = None
                stopped.wait(.2)
            except Exception as error:
                record_snapshot = None
                recorder.fail(error)
            stopped.wait(.025)

    def publish_health():
        while not stopped.wait(.025):
            try:
                error=detail=None
                try:frames=cameras.latest()
                except RuntimeError as caught:
                    frames={};error=str(caught)
                    detail=getattr(caught, 'camera_detail', None)
                status=dict(type='ACQUISITION',local_record_v1=True,t=time.monotonic(),profile=profile,
                    width=cameras_cfg['width'],height=cameras_cfg['height'],fps=cameras_cfg['fps'],error=error,
                    cameras={name:{k:f.get(k) for k in ['t','arrival_t','number','usb_speed_mbps','factory_serial']} for name,f in frames.items()},
                    record=record_snapshot)
                if detail:
                    status['camera_detail'] = detail
                local_event(status)
            except OSError:pass
            except Exception as error:
                recorder.fail(error)
    closed_reason = 'Preview session closed'
    preview_thread = None
    try:
        for function in (receive_commands,publish_health,publish_record,catalog.run):
            worker=threading.Thread(target=function,daemon=True);worker.start();threads.append(worker)
        if listener is None:
            preview_loop(conn, key, cameras, cameras_cfg, profile, preview_rate, stopped, shutdown)
        else:
            preview_thread = threading.Thread(
                target=preview_listener, name='preview-only', daemon=True,
                args=(listener, key, nonce, cameras, cameras_cfg, profile, preview_rate, stopped, shutdown))
            preview_thread.start()
            # Capture health belongs to the main session, even while a viewer
            # is absent, waiting for authentication, or blocked in a send.
            while not stopped.is_set() and not shutdown.is_set():
                try:
                    cameras.latest()
                except CameraNotReady:
                    pass
                # The split connection has one response writer. Never block
                # capture health on a slow GUI or queue old joystick statuses.
                if not pending_status:
                    try:
                        body = catalog.responses.get_nowait()
                    except queue.Empty:
                        pass
                    else:
                        pending_status = (struct.pack('!I',len(body))+body+
                            hmac.digest(key,b'catalog-v1'+nonce+body,'sha256'))
                if base_requested.is_set() and not pending_status:
                    base_requested.clear()
                    info = recorder.base_status()
                    if info is not None:
                        pending_status = base_status_packet(key, nonce, info)
                if pending_status and select.select([], [conn], [], 0)[1]:
                    try:
                        count = conn.send(pending_status, socket.MSG_DONTWAIT)
                        pending_status = pending_status[count:]
                    except (BlockingIOError, socket.timeout):
                        pass
                stopped.wait(.05)
    except CameraFailure as error:
        # Only write a terminal diagnostic at a packet boundary. In split mode
        # the primary connection never carries images, including partial ones.
        closed_reason = str(error)
        if not stopped.is_set() and not shutdown.is_set():
            stopped.set()
            if not pending_status:  # A partially written frame cannot precede an error header.
                send_camera_failure(conn, key, error)
        raise
    finally:
        stopped.set()
        try:conn.shutdown(socket.SHUT_RDWR)
        except OSError:pass
        conn.close()
        # The outer accept loop must have sole ownership of the listener
        # before a new recording session can begin.
        if preview_thread is not None and preview_thread.ident is not None:
            preview_thread.join()
        for worker in threads:worker.join(.3)
        if gate is not None:
            gate.close()
        # A failed report write must not strand the V4L2 devices in use.
        try:
            recorder.close()
        finally:
            cameras.close()
            try:local_event(dict(type='ACQUISITION',t=time.monotonic(),profile=profile,error=closed_reason,cameras={},record=None))
            except OSError:pass


_LOCKED_FILES=[]


def lock_process_memory():
    """Keep this process's code and heap resident (pages are locked as they are touched).

    Recording churns the page cache; without this, interpreter/library pages get evicted and
    a later major fault, taken while holding the GIL, waits behind eMMC writes and stalls
    every camera reader.  Needs LimitMEMLOCK=infinity on the service; failure is non-fatal.
    """
    import ctypes,os,subprocess
    MCL_CURRENT,MCL_FUTURE,MCL_ONFAULT=1,2,4
    libc=ctypes.CDLL(None,use_errno=True)
    if libc.mlockall(MCL_CURRENT|MCL_FUTURE|MCL_ONFAULT)!=0:
        print('mlockall unavailable: '+os.strerror(ctypes.get_errno()),flush=True)
        return
    # The three v4l2_capture encoders share these file pages through the page cache;
    # locking one mapping here keeps their code (libjpeg, libc, loader) resident for all.
    libc.mmap.restype=ctypes.c_void_p
    libc.mmap.argtypes=[ctypes.c_void_p,ctypes.c_size_t,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_long]
    libc.mlock.argtypes=[ctypes.c_void_p,ctypes.c_size_t]
    binary=str(ROOT/'v4l2_capture');paths=[binary]
    try:
        for row in subprocess.run(['ldd',binary],capture_output=True,text=True,timeout=5).stdout.splitlines():
            path=next((x for x in row.split() if x.startswith('/')),None)
            if path:paths.append(path)
    except (OSError,subprocess.SubprocessError):pass
    locked=0
    for path in paths:
        try:
            size=os.path.getsize(path);fd=os.open(path,os.O_RDONLY)
            try:address=libc.mmap(None,size,1,1,fd,0)   # PROT_READ, MAP_SHARED
            finally:os.close(fd)
            if address not in (None,ctypes.c_void_p(-1).value) and libc.mlock(address,size)==0:
                _LOCKED_FILES.append((address,size));locked+=size
        except OSError:pass
    print('Process memory locked; capture code pages locked: %d files, %d KiB'%(len(_LOCKED_FILES),locked>>10),flush=True)


def run():
    cfg=config();key=key_bytes(cfg);profiles=endpoint_profiles(cfg)
    server=socket.socket(socket.AF_INET,socket.SOCK_STREAM);server.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
    server.bind(('0.0.0.0',cfg['video_port']));server.listen(2);server.settimeout(.5)
    shutdown=threading.Event();current=[None]
    def terminate(*unused):
        shutdown.set()
        if current[0]:
            try:current[0].shutdown(socket.SHUT_RDWR)
            except OSError:pass
    signal.signal(signal.SIGTERM,terminate);signal.signal(signal.SIGINT,terminate)
    # A full cyclic GC walks every tracked object while holding the GIL; with the
    # ~26k module/import objects that took ~43 ms on an A55 core and stalled all three
    # camera pipe readers at once (arrival gaps at episode start).  Freeze the
    # long-lived startup objects so later collections only walk session objects (~3 ms).
    # Load the modules the session imports lazily first, so they are frozen too.
    from PIL import Image;Image.init()
    import wired_video_node  # noqa: F401 (local_capture imports it per session)
    gc.collect();gc.freeze()
    # Three camera pipe readers, the recorder and the preview senders share one GIL.
    # With the default 5 ms switch interval each re-acquisition after a pipe read
    # could wait up to 5 ms, and a 720p frame took several reads: frames arrived
    # 15-30 ms late and the encoder blocked on a full pipe (arrival gaps > 60 ms).
    import sys;sys.setswitchinterval(.0005)
    lock_process_memory()
    print('Local recording endpoint ready; preview consumes only latest frames (gc frozen %d)'%gc.get_freeze_count(),flush=True)
    try:
        while not shutdown.is_set():
            try:conn,address=server.accept()
            except socket.timeout:continue
            current[0]=conn
            try:session(conn,address,profiles,key,shutdown,server=server)
            except Exception as error:print('Viewer stopped: '+str(error),flush=True);conn.close()
            finally:current[0]=None
    finally:server.close()
