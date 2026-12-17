"""NVIDIA-local capture/record; bounded latest-frame preview is disposable."""
import gc
import hmac
import io
from itertools import product
import json
import os
from contextlib import contextmanager
from pathlib import Path
import secrets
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


def exact(conn,count):
    data=bytearray()
    while len(data)<count:
        block=conn.recv(count-len(data))
        if not block:raise EOFError('Viewer disconnected')
        data.extend(block)
    return bytes(data)


def send_preview(conn,packet,stopped,shutdown,byte_rate=None):
    # A slow receiver may hold a partial TCP packet. Keep that one packet, while
    # the independent capture/record threads continue; never queue old previews.
    view=memoryview(packet);offset=0
    chunk_size=8192 if byte_rate else 65536
    while offset<len(view) and not stopped.is_set() and not shutdown.is_set():
        try:
            written=conn.send(view[offset:offset+chunk_size])
            if not written:raise EOFError('Preview receiver disconnected')
            offset+=written
            if byte_rate:
                # Never send an accumulated burst when ARM resumes reading.
                stopped.wait(written/byte_rate)
        except socket.timeout:continue


def preview_image(frame, profile):
    raw = frame['jpeg']
    width, height = frame['width'], frame['height']
    if profile not in PREVIEW_RATES:
        quality = None if frame.get('capture_pixel_format') == 'MJPG' else 95
        return raw, width, height, quality
    # Only the disposable preview is downsized. LocalCameras retains the
    # original JPEG byte-for-byte for the writer.
    from PIL import Image
    size = (480, height * 480 // width)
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
        preview.save(output, format='JPEG', quality=75)
    return output.getvalue(), *size, 75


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


def session(conn,address,profiles,key,shutdown):
    local_ip=conn.getsockname()[0]
    selected=next((p for p in profiles if p['local_ip']==local_ip and p['peer_ip']==address[0]),None)
    if selected is None:raise ValueError('Viewer is not on an allowlisted direct link')
    assert_wired(selected)
    profile=selected.get('connection_profile','ethernet')
    preview_rate=PREVIEW_RATES.get(profile)
    conn.settimeout(2);conn.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
    conn.setsockopt(socket.SOL_SOCKET,socket.SO_SNDBUF,32768 if preview_rate else 262144)
    conn.setsockopt(socket.IPPROTO_IP,socket.IP_TOS,0x20)
    nonce=secrets.token_bytes(32);conn.sendall(nonce)
    if not hmac.compare_digest(hmac.digest(key,b'video-auth'+nonce,'sha256'),exact(conn,32)):
        raise ValueError('Invalid viewer authentication')
    length=struct.unpack('!I',exact(conn,4))[0]
    if not 1<=length<=1024:raise ValueError('Invalid mode negotiation')
    body=exact(conn,length)
    # Bind this session's preview and writer to the same authenticated mapping.
    # A reconnect starts again from the hardware inventory registered on Cat.
    registered = json.loads((ROOT/'config.json').read_text())
    negotiated = verify_mode(body, exact(conn,32), key, nonce, registered)
    cameras_cfg = dict(registered, **negotiated)
    with camera_memory():
        stream(conn,shutdown,key,nonce,profile,preview_rate,cameras_cfg)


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


def stream(conn,shutdown,key,nonce,profile,preview_rate,cameras_cfg):
    try:
        cameras=LocalCameras(cameras_cfg)
    except CameraFailure as error:
        if not shutdown.is_set():
            send_camera_failure(conn, key, error)
        raise
    recorder=LocalRecorder(cameras,profile)
    stopped=threading.Event();threads=[]
    last_command=time.monotonic()
    def receive_commands():
        nonlocal last_command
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
                if message['type']!='KEEPALIVE':
                    recorder.command(message)
        except Exception as error:
            if not stopped.is_set():
                print('Recording control disconnected: '+str(error),flush=True)
                recorder.fail(error);stopped.set()
    def publish_health():
        while not stopped.wait(.025):
            try:
                error=detail=None
                try:frames=cameras.latest()
                except RuntimeError as caught:
                    frames={};error=str(caught)
                    detail=getattr(caught, 'camera_detail', None)
                status=dict(type='ACQUISITION',t=time.monotonic(),profile=profile,
                    width=cameras_cfg['width'],height=cameras_cfg['height'],fps=cameras_cfg['fps'],error=error,
                    cameras={name:{k:f.get(k) for k in ['t','arrival_t','number','usb_speed_mbps','factory_serial']} for name,f in frames.items()},
                    record=recorder.status())
                if detail:
                    status['camera_detail'] = detail
                local_event(status)
            except OSError:pass
            except Exception as error:
                recorder.fail(error)
    for function in (receive_commands,publish_health):
        worker=threading.Thread(target=function,daemon=True);worker.start();threads.append(worker)
    names = [camera['name'] for camera in cameras_cfg['cameras']]
    max_skew = cameras_cfg.get('max_camera_skew_ms', 25) / 1000
    previous={};preview_drops={};deadline=time.monotonic()
    closed_reason = 'Preview session closed'
    try:
        while not stopped.is_set() and not shutdown.is_set():
            # Ten display updates per second; capture and disk writing stay at 30.
            delay=deadline-time.monotonic()
            if delay>0 and stopped.wait(delay):break
            deadline=time.monotonic()+.1
            try:cameras.latest()
            except CameraFailure as error:
                # This thread is the sole writer, at a packet boundary. Never
                # append a diagnostic to an interrupted JPEG or failed send.
                closed_reason = str(error)
                if not stopped.is_set() and not shutdown.is_set():
                    stopped.set()
                    send_camera_failure(conn, key, error)
                raise
            except CameraNotReady:
                continue
            frames = synchronized_preview_set(cameras, names, previous, max_skew, time.monotonic())
            if frames is None:
                continue
            for camera, frame in zip(cameras_cfg['cameras'], frames):
                name=camera['name']
                previous[name]=frame['number']
                # Only this disposable thumbnail can be skipped. Never catch a
                # socket failure here: the receiver may have a partial packet.
                try:
                    raw,width,height,quality=preview_image(frame,profile)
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
                             stopped,shutdown,preview_rate)
    finally:
        stopped.set()
        try:conn.shutdown(socket.SHUT_RDWR)
        except OSError:pass
        conn.close()
        for worker in threads:worker.join(.3)
        recorder.close();cameras.close()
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
            try:session(conn,address,profiles,key,shutdown)
            except Exception as error:print('Viewer stopped: '+str(error),flush=True);conn.close()
            finally:current[0]=None
    finally:server.close()
