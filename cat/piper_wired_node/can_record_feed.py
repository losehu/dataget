"""Local, one-way tap of the Cat endpoint's received and applied CAN data."""
import errno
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
# A full socket buffer (EAGAIN) or a transient kernel allocation failure
# (ENOBUFS) queued nothing. Keep the unsent tail in order and retry it on the
# next cycle (the node loop runs at least every 2 ms). The reader realigns late
# but ordered packets. Losing one silently would corrupt the recording.
TRANSIENT_ERRORS = frozenset({errno.EAGAIN, errno.EWOULDBLOCK, errno.ENOBUFS})
# Roughly 2 s of 0x2A5-0x2A8 feedback plus commands. A reader that falls this
# far behind is stuck. Disconnect, so it sees EOF and aborts the episode.
MAX_PENDING = 2048
# Bound the time one flush can take from the CAN loop. Above the per-cycle
# inflow (128 feedback frames and 64 commands), so a backlog always drains.
MAX_FLUSH = 512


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
    receive loops cap a batch at 128 feedback frames and 64 commands. On a
    transient send failure the unsent tail stays queued, in order, for the
    next cycle. A real failure, a short send or an overlong backlog
    disconnects the subscriber. Control never waits for the recorder.
    """
    congested = 0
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
        batch, done = self.batch, 0
        try:
            while done < len(batch) and done < MAX_FLUSH:
                stamp, kind, payload = batch[done]
                if kind is None:
                    # Validated wire frames, before apply_command inserted any
                    # optional mode refresh. Omit incomplete or mode-only writes.
                    ids = tuple(cid for cid, _ in payload)
                    if ids not in TARGETS:
                        done += 1
                        continue
                    kind = ids[0]
                    payload = b''.join(bytes.fromhex(data) for _, data in payload)
                    # A retry sends identical bytes without converting again.
                    batch[done] = stamp, kind, payload
                packet = HEADER.pack(stamp, kind) + payload
                if self.peer.send(packet) != len(packet):
                    self._disconnect()
                    return
                done += 1
        except OSError as error:
            if error.errno not in TRANSIENT_ERRORS:
                # EPIPE, ECONNRESET etc.: the reader is gone.
                self._disconnect()
                return
            self.congested += 1
        except Exception:
            # Never propagate a recording fault to control.
            self._disconnect()
            return
        del batch[:done]
        if len(batch) > MAX_PENDING:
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
