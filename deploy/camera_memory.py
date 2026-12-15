"""Reserve the vendor DDR operating point only during an authenticated camera session."""
from contextlib import contextmanager
from pathlib import Path
import os
import re
import signal
import socket

DMC = Path('/sys/class/devfreq/dmc')
MODEL = Path('/proc/device-tree/model')
RATE = 1_848_000_000
SOCKET = 'piper-camera-memory.socket'
PROGRAM = '/usr/local/libexec/piper-camera-memory.py'


def supported():
    try:
        return (MODEL.read_bytes().rstrip(b'\0') == b'Embedfire LubanCat-5 V2'
                and (DMC/'governor').read_text().strip() == 'dmc_ondemand'
                and RATE in map(int,(DMC/'available_frequencies').read_text().split())
                and int((DMC/'max_freq').read_text()) == RATE)
    except (OSError,ValueError):
        return False


@contextmanager
def reserve():
    if not supported():
        yield
        return
    floor = DMC/'min_freq'
    prior = int(floor.read_text())
    if prior <= 0 or prior >= RATE:
        yield
        return
    try:
        floor.write_text(str(RATE)+'\n')
        if int(floor.read_text())!=RATE:
            raise RuntimeError('Cannot confirm camera DDR reservation')
        print('Camera DDR floor',prior,'->',RATE,flush=True)
        yield
    finally:
        # An administrator may have selected a different floor in the meantime.
        if int(floor.read_text())==RATE:
            floor.write_text(str(prior)+'\n')
            print('Restored DDR floor',prior,flush=True)


def main():
    if os.environ.get('LISTEN_PID')!=str(os.getpid()) or os.environ.get('LISTEN_FDS')!='1':
        raise RuntimeError('Expected one systemd socket')
    def stop(*_):
        raise SystemExit
    signal.signal(signal.SIGTERM,stop)
    with socket.socket(fileno=3) as listener:
        connection,_=listener.accept()
        with connection,reserve():
            connection.sendall(b'1')
            connection.recv(1)  # EOF releases the reservation, including after a viewer crash.


def files(user):
    if not re.fullmatch('[a-z_][a-z0-9_-]{0,30}',user):
        raise ValueError('无效相机服务账户')
    root='/etc/systemd/system/'
    yield PROGRAM,Path(__file__).read_text(),0o644
    yield root+SOCKET,f"""[Unit]
Description=PiPER camera session memory request

[Socket]
ListenStream=/run/piper-camera-memory.sock
SocketUser={user}
SocketMode=0600
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
""",0o644
    yield root+'piper-camera-memory.service',f"""[Unit]
Description=PiPER camera DDR reservation
StartLimitIntervalSec=0
PartOf={SOCKET}

[Service]
ExecStart=/usr/bin/python3 -I -S -B {PROGRAM}
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
PrivateTmp=yes
RestrictAddressFamilies=AF_UNIX
CapabilityBoundingSet=
""",0o644
    yield root+'piper-cat-video.service.d/93-camera-memory.conf',f"""[Unit]
Requires={SOCKET}
After={SOCKET}

[Service]
Environment=PIPER_CAMERA_MEMORY=1
""",0o644


if __name__=='__main__':
    main()
