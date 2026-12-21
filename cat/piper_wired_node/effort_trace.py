"""Board-local rolling raw joint-current trace with a consistent reader."""
import math
import mmap
import os
from pathlib import Path
import stat
import struct
import tempfile

MAGIC = b"PIPEREF1"
HEADER = struct.Struct("!8sI")
ROW = struct.Struct("!QdH8sQ")
CAPACITY = 65536
FILENAME = "joint-current.bin"


class EffortTrace:
    @classmethod
    def open(cls, directory):
        try:
            return cls(directory)
        except (OSError, ValueError) as error:
            # Keep sending original feedback when local retention is unavailable.
            print("板端电流留存不可用", str(error), flush=True)
            return None

    def __init__(self, directory, capacity=CAPACITY):
        directory = Path(directory)
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("unsafe effort trace directory")
        if not 1 <= capacity <= CAPACITY:
            raise ValueError("invalid effort trace capacity")
        self.number = 0
        self.capacity = capacity
        path = directory / FILENAME
        fd, temp = tempfile.mkstemp(dir=directory)
        try:
            length = HEADER.size + capacity * ROW.size
            os.posix_fallocate(fd, 0, length)
            self.buffer = mmap.mmap(fd, length)
            HEADER.pack_into(self.buffer, 0, MAGIC, capacity)
            try:
                os.replace(temp, path)
            except OSError:
                self.buffer.close()
                raise
        finally:
            os.close(fd)
            Path(temp).unlink(missing_ok=True)

    def append(self, stamp, cid, payload):
        self.number += 1
        slot = (self.number - 1) % self.capacity
        ROW.pack_into(self.buffer, HEADER.size + slot * ROW.size,
                      self.number, stamp, cid, payload, self.number)

    def close(self):
        self.buffer.close()


def read_effort(directory, start=0., end=math.inf):
    """Read intact samples overlapping a monotonic time window."""
    path = Path(directory) / FILENAME
    try:
        with path.open("rb") as f:
            magic, capacity = HEADER.unpack(f.read(HEADER.size))
            if magic != MAGIC or not 1 <= capacity <= CAPACITY:
                return []
            data = f.read(ROW.size * capacity + 1)
        if len(data) != ROW.size * capacity:
            return []
    except (OSError, struct.error):
        return []
    result = []
    for i, (number, stamp, cid, payload, check) in enumerate(ROW.iter_unpack(data)):
        if not number or number != check or (number - 1) % capacity != i or not start <= stamp <= end:
            continue
        result.append((number, stamp, cid, int.from_bytes(payload[2:4], "big", signed=True), payload.hex()))
    result.sort()
    return [row[1:] for row in result]
