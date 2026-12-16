"""Local, one-way tap of the Cat endpoint's received and applied CAN data."""
import math
import os
from pathlib import Path
import select
import socket
import struct


FEED_PATH = Path(__file__).resolve().with_name('recorder-feed.sock')
HEADER = struct.Struct('!dH')  # Cat monotonic seconds, first CAN ID
PAYLOAD_SIZES = {0x2A5: 8, 0x2A6: 8, 0x2A7: 8, 0x2A8: 8, 0x155: 32, 0x15A: 56}
TARGETS = ((0x155, 0x156, 0x157, 0x159),
           (0x15A, 0x15B, 0x15C, 0x15D, 0x15E, 0x15F, 0x159))
SEND_BUFFER = 256 * 1024


def connect_feed(timeout=1.0):
    """Connect to the endpoint. An EOF always invalidates the recording stream."""
    client = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        client.settimeout(timeout)
        client.connect(str(FEED_PATH))
        client.setblocking(True)
        return client
    except BaseException:
        client.close()
        raise


def decode_packet(packet):
    if len(packet) < HEADER.size:
        raise ValueError('Truncated CAN recording packet')
    stamp, kind = HEADER.unpack_from(packet)
    payload = packet[HEADER.size:]
    if not math.isfinite(stamp) or stamp < 0 or len(payload) != PAYLOAD_SIZES.get(kind):
        raise ValueError('Invalid CAN recording packet')
    return stamp, kind, payload


def _close(sock):
    if sock is not None:
        try:
            sock.close()
        except OSError:
            pass


class RecorderFeed:
    """Best effort for control, all-or-disconnect for the recorder.

    The endpoint appends references only while subscribed. Its two bounded
    receive loops cap a batch at 128 feedback frames and 64 commands. Nothing
    is retried or carried into the next control cycle.
    """
    def __init__(self, path=FEED_PATH):
        self.path = path
        self.peer = self.batch = self.listener = None
        self.next_accept = 0.
        listener = None
        try:
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            listener.setblocking(False)
            if path.is_socket():  # The endpoint already owns the exclusive CAN lock.
                path.unlink()
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen(1)
            self.listener = listener
        except OSError:
            _close(listener)
            self.next_accept = math.inf

    def _disconnect(self):
        _close(self.peer)
        self.peer = self.batch = None

    def accept(self, now):
        # Bound even connection churn. Never read anything from a subscriber.
        self.next_accept = now + .025
        client = None
        try:
            client, _ = self.listener.accept()
            client.setblocking(False)
            if hasattr(socket, 'SO_PEERCRED'):
                creds = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                if struct.unpack('=iII', creds)[1] != os.geteuid():
                    return
            if self.peer is not None:
                # EOF (or an invalid inbound packet) is readable. A second
                # connection cannot displace a live, receive-only subscriber.
                if not select.select([self.peer], [], [], 0)[0]:
                    return
                self._disconnect()
            client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)
            self.peer, self.batch = client, []
            client = None
        except (OSError, ValueError, struct.error):
            pass
        finally:
            _close(client)

    def flush(self):
        try:
            for stamp, kind, payload in self.batch:
                if kind is None:
                    # Validated wire frames, before apply_command inserted any
                    # optional mode refresh. Omit incomplete or mode-only writes.
                    ids = tuple(cid for cid, _ in payload)
                    if ids not in TARGETS:
                        continue
                    kind = ids[0]
                    payload = b''.join(bytes.fromhex(data) for _, data in payload)
                packet = HEADER.pack(stamp, kind) + payload
                if self.peer.send(packet) != len(packet):
                    self._disconnect()
                    return
            self.batch.clear()
        except Exception:
            # Includes EAGAIN/ENOBUFS. Fail this stream instead of silently
            # losing a packet or propagating a recording fault to control.
            self._disconnect()

    def close(self):
        self._disconnect()
        if self.listener is not None:
            _close(self.listener)
            self.listener = None
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
