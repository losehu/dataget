"""Tell whether a camera JPEG lost data, from its restart markers.

The MPP decoder codes most damaged pictures without a word, so nothing after it
can report them. DCXIN cameras restart the entropy coding after every row of
blocks: 89 numbered markers in a 720p picture. A piece that is missing or
overwritten across a marker breaks their count or order. Smaller damage stays
within one strip of 8 lines and is not reported. Decoding every picture would
find it too, but takes most of a CPU core. This takes about 0.4 ms.
"""
import re
import struct

# ff 00 is a coded ff, not a marker. The search must start with a plain byte: that is
# 20 times faster, and it holds the GIL, which the camera threads need.
MARKER = re.compile(rb'\xff([^\x00])')
FILLED = re.compile(rb'\xff+([^\x00\xff])')     # also allows fill bytes before a marker


def sound(jpeg, size=(1280, 720)):
    """False for a picture that is certainly damaged."""
    try:
        pos, interval, blocks = 2, 0, None
        while True:
            fill, kind, length = struct.unpack_from('>BBH', jpeg, pos)
            if fill != 0xff:
                return False
            if kind == 0xdd:
                interval, = struct.unpack_from('>H', jpeg, pos + 4)
            elif 0xc0 <= kind <= 0xc2:
                height, width, _, _, sampling = struct.unpack_from('>HHBBB', jpeg, pos + 5)
                if (width, height) != size:
                    return False
                wide, high = 8 * (sampling >> 4), 8 * (sampling & 15)
                blocks = -(-width // wide) * -(-height // high)
            pos += 2 + length
            if kind == 0xda:
                break
        expected = -(-blocks // interval) - 1 if interval else 0
    except (struct.error, TypeError, ZeroDivisionError):
        return False
    return any(_in_order(pattern.findall(jpeg, pos, len(jpeg) - 2), expected) for pattern in (MARKER, FILLED))


def _in_order(found, expected):
    return len(found) == expected and all(m[0] == 0xd0 + (i & 7) for i, m in enumerate(found))
