"""Negotiated bandwidth reductions for the existing authenticated controller."""
import hmac
import math
import struct

TARGET_V1 = "binary_target_v1"
STATUS_V1 = "compact_status_v1"
EFFORT_V1 = "effort_subscription_v1"
TARGET_MAGIC = b"PIPERT1"
TARGET_HEADER = struct.Struct("!BQII16s16s16s5d")
POSITION_IDS = (0x155, 0x156, 0x157, 0x159)
MIT_IDS = (*range(0x15A, 0x160), 0x159)
HAS_MIT, REFRESH, RESUME = 1, 2, 4
SIGNATURE_LEN = 32
ZERO_TOKEN = bytes(16)
MODE_FIELDS = ("profile", "width", "height", "fps", "local_record_v1")
CAMERA_METADATA = ("factory_serial", "usb_speed_mbps")
CAMERA_TIMING = ("t", "arrival_t", "number")
RECORD_LIVE = ("frames", "done", "stopping")


def _token(value):
    if not isinstance(value, str) or len(value) != 32:
        raise ValueError("Invalid TARGET identifier")
    raw = bytes.fromhex(value)
    if len(raw) != 16 or raw.hex() != value:
        raise ValueError("Invalid TARGET identifier")
    return raw


def _target_context(client, boot):
    return _token(client) + _token(boot)


def encode_target(message, key):
    if (message["type"] != "TARGET" or message["follow"] is not True
            or message["clock_domain"] != "raw_v1" or "history" in message):
        raise ValueError("Invalid binary TARGET")
    frames = message["frames"]
    ids = tuple(cid for cid, _ in frames)
    if ids not in (POSITION_IDS, MIT_IDS):
        raise ValueError("Invalid TARGET frame layout")
    mit = ids == MIT_IDS
    flags = HAS_MIT if mit else 0
    refresh = message.get("refresh_follow_mode", False)
    if refresh is not False:
        if (mit and refresh != "mit") or (not mit and refresh is not True):
            raise ValueError("Invalid TARGET mode refresh")
        flags |= REFRESH
    resume = message.get("resume_token")
    if resume is not None:
        flags |= RESUME
    seq, target_seq, ack = (message["seq"], message["target_seq"], message.get("ack_through", 0))
    if (not all(type(v) is int for v in (seq, target_seq, ack))
            or not 0 < seq < 2**64 or not 0 <= ack < target_seq < 2**31):
        raise ValueError("Invalid binary TARGET sequence")
    stamps = tuple(message[field] for field in ("sent","raw_sent","offset","raw_offset"))
    uncertainty = message["uncertainty"]
    if (not all(type(v) in (int,float) and math.isfinite(v) for v in (*stamps,uncertainty))
            or not 0 <= uncertainty <= 1):
        raise ValueError("Invalid TARGET time")
    payloads = tuple(bytes.fromhex(data) for _, data in frames)
    if any(len(payload) != 8 for payload in payloads):
        raise ValueError("Invalid TARGET CAN length")
    body = TARGET_MAGIC + TARGET_HEADER.pack(
        flags, seq, target_seq, ack, _token(message["operation"]), _token(message["request"]),
        _token(resume) if resume is not None else ZERO_TOKEN, *stamps, uncertainty)
    body += b"".join(payloads)
    return body + hmac.digest(key, body + _target_context(message["client"], message["boot"]), "sha256")


def decode_target(packet, key, *, client, boot):
    head_len = len(TARGET_MAGIC) + TARGET_HEADER.size
    if not packet.startswith(TARGET_MAGIC) or len(packet) not in (
            head_len + 32 + SIGNATURE_LEN, head_len + 56 + SIGNATURE_LEN):
        raise ValueError("Invalid binary TARGET length")
    body, signature = packet[:-SIGNATURE_LEN], packet[-SIGNATURE_LEN:]
    expected = hmac.digest(key, body + _target_context(client, boot), "sha256")
    if not hmac.compare_digest(signature, expected):
        raise ValueError("Invalid binary TARGET authentication")
    flags, seq, target_seq, ack, operation, request, resume, *stamps = (
        TARGET_HEADER.unpack_from(body, len(TARGET_MAGIC)))
    ids = MIT_IDS if flags & HAS_MIT else POSITION_IDS
    payload = body[head_len:]
    if (flags & ~(HAS_MIT | REFRESH | RESUME) or len(payload) != len(ids) * 8
            or not 0 <= ack < target_seq < 2**31 or seq < 1
            or (not flags & RESUME and resume != ZERO_TOKEN)
            or not all(math.isfinite(stamp) for stamp in stamps)):
        raise ValueError("Invalid binary TARGET fields")
    sent, raw_sent, offset, raw_offset, uncertainty = stamps
    if not 0 <= uncertainty <= 1:
        raise ValueError("Invalid binary TARGET uncertainty")
    message = dict(type="TARGET", follow=True, clock_domain="raw_v1", client=client, boot=boot,
                   seq=seq, target_seq=target_seq, operation=operation.hex(), request=request.hex(),
                   sent=sent, raw_sent=raw_sent, offset=offset, raw_offset=raw_offset,
                   uncertainty=uncertainty,
                   frames=[[cid, payload[i:i+8].hex()] for cid, i in zip(ids, range(0,len(payload),8))])
    if ack:
        message["ack_through"] = ack
    if flags & REFRESH:
        message["refresh_follow_mode"] = "mit" if flags & HAS_MIT else True
    if flags & RESUME:
        message["resume_token"] = resume.hex()
    return message


class AcquisitionStatusEncoder:
    """Send fast per-frame health and repeat a self-contained metadata packet."""
    def __init__(self):
        self.static = None
        self.revision = 0
        self.repeat_until = 0.
        self.next_full = 0.

    def encode(self, acquisition, now):
        if not acquisition or acquisition.get("error") or not acquisition.get("cameras"):
            # Errors and recording context retain their legacy representation.
            return {"acquisition": acquisition}
        cameras = sorted(acquisition["cameras"].items())
        record = acquisition.get("record")
        if record is not None and not all(k in record for k in RECORD_LIVE):
            return {"acquisition": acquisition}
        static = [[acquisition[k] for k in MODE_FIELDS],
                  [[name, *(frame.get(k) for k in CAMERA_METADATA)] for name, frame in cameras],
                  {k:v for k,v in record.items() if k not in RECORD_LIVE} if record is not None else None]
        if static != self.static:
            self.static = static
            self.revision += 1
            self.repeat_until = now + .25
            self.next_full = now
        payload = dict(r=self.revision, t=acquisition["t"],
                       c=[[frame.get(k) for k in CAMERA_TIMING] for _, frame in cameras])
        if record is not None:
            payload["p"] = [record[k] for k in RECORD_LIVE]
        if now < self.repeat_until or now >= self.next_full:
            payload["m"] = static
            self.next_full = now + .2
        return {"acquisition_compact": payload}


class AcquisitionStatusDecoder:
    """Restore the UI/recorder view from current timestamps and matching metadata."""
    def __init__(self):
        self.static = None
        self.revision = 0

    def expand(self, message):
        if "acquisition_compact" not in message:
            return
        compact = message.pop("acquisition_compact")
        message["acquisition"] = None
        try:
            version = compact["r"]
            if type(version) is not int or version <= 0:
                return
            if "m" in compact:
                mode, cameras, record_constants = compact["m"]
                names = [camera[0] for camera in cameras]
                if (len(mode) != len(MODE_FIELDS) or not names or len(names) != len(set(names))
                        or any(len(camera) != 1 + len(CAMERA_METADATA) for camera in cameras)):
                    return
                self.static = mode, cameras, record_constants
                self.revision = version
            if self.static is None or version != self.revision:
                return
            mode, cameras, record_constants = self.static
            times = compact["c"]
            if len(times) != len(cameras) or any(len(sample) != len(CAMERA_TIMING) for sample in times):
                return
            frames = {name: dict(zip(CAMERA_METADATA + CAMERA_TIMING, (*info, *sample)))
                      for (name, *info), sample in zip(cameras, times)}
            record = None
            if record_constants is not None:
                live = compact["p"]
                if len(live) != len(RECORD_LIVE):
                    return
                record = dict(record_constants, **dict(zip(RECORD_LIVE, live)))
            message["acquisition"] = dict(zip(MODE_FIELDS, mode), type="ACQUISITION",
                                          t=compact["t"], error=None, cameras=frames, record=record)
        except (KeyError, IndexError, TypeError, ValueError):
            # Preserve the authenticated latch/driver fields, but never invent
            # camera health from an incomplete update.
            return
