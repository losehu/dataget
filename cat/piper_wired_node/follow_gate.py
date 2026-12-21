"""Process-lifetime advisory lock. A crashed controller cannot leave a stale pause."""
import fcntl
import time
from pathlib import Path

LOCK = Path.home()/'.cache'/'piper-follow.lock'

def hold():
    LOCK.parent.mkdir(exist_ok=True)
    stream = LOCK.open('a')
    for _ in range(5):
        try:
            fcntl.flock(stream,fcntl.LOCK_EX | fcntl.LOCK_NB)
            return stream
        except BlockingIOError:
            time.sleep(.002)
    stream.close()
    raise RuntimeError("归档暂停锁忙，请稍后重试")

def active():
    try:
        with LOCK.open("r") as stream:
            fcntl.flock(stream,fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False
