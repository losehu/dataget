"""Additive MIT support for the ARM<->LubanCat bridge.

usage: python3 patch_bridge_mit.py <dir>    (dir holds wired_common.py and optionally wired_node.py)

wired_common.validate_frames: also accept the MOVE M mode frame [1,4,100,0xAD,0..] and complete
  atomic batches of JointMitCtrl 0x15A-0x15F (+ optional 0x159), CRC checked, kp<=300, 0<=kd<=5,
  |t_ref|<=8 Nm, |pos|<=2*pi. Everything the original program sends stays valid and unchanged.
wired_node: treat an MIT batch as a follow target, allow refresh_follow_mode='mit' (inserts the
  MOVE M mode frame), forward 0x251-0x256 (current feedback, ~100 Hz each), advertise mit_follow.
"""
import shutil
import sys
import time
from pathlib import Path

d = Path(sys.argv[1])
stamp = time.strftime('%Y%m%d_%H%M%S')


def patch(name, pairs):
    p = d / name
    text = p.read_text()
    if 'MIT_MODE_BYTES' in text or 'mit_follow=True' in text:
        print(name, 'already patched'); return
    for old, new in pairs:
        assert text.count(old) == 1, (name, old[:70], text.count(old))
        text = text.replace(old, new)
    shutil.copy2(p, p.with_name(p.name + '.bak_premit_' + stamp))
    p.write_text(text)
    print(name, 'patched; backup', p.name + '.bak_premit_' + stamp)


patch('wired_common.py', [
    ("    if not 1 <= len(frames) <= 6:\n        raise ValueError('Invalid batch length')\n",
     "    if not 1 <= len(frames) <= 7:   # 7 = six JointMitCtrl + gripper\n        raise ValueError('Invalid batch length')\n"),
    ("STOP_FRAME = (0x150, b'\\x01' + bytes(7))\n",
     "STOP_FRAME = (0x150, b'\\x01' + bytes(7))\n"
     "MIT_MODE_BYTES = bytes([1, 6, 0, 0xAD, 0, 0, 0, 0])  # CAN ctrl, MOVE M (V3: 0x06), MIT\n"
     "MIT_IDS = list(range(0x15A, 0x160))\n"
     "\n\n"
     "def mit_frame_ok(data):\n"
     "    \"\"\"JointMitCtrl payload (piper_sdk V3 layout): gains/torque inside the bridge limits.\"\"\"\n"
     "    b = data\n"
     "    pos = ((b[0] << 8) | b[1]) * 25.0 / 65535 - 12.5\n"
     "    kp = (((b[3] & 0xF) << 8) | b[4]) * 500.0 / 4095\n"
     "    kd = ((b[5] << 4) | (b[6] >> 4)) * 10.0 / 4095 - 5.0\n"
     "    torque = (((b[6] & 0xF) << 8) | b[7]) * 32.0 / 4095 - 16.0\n"
     "    return abs(pos) <= 6.2832 and kp <= 300.0 and -0.01 <= kd <= 5.0 and abs(torque) <= 8.0\n"),
    ("""            valid = (data[0:2] == b'\\x01\\x01' and 0 < data[2] <= 100
                     and data[3] in (0, 0xAD) and not any(data[4:]))
""", """            valid = ((data[0:2] == b'\\x01\\x01' and 0 < data[2] <= 100
                      and data[3] in (0, 0xAD) and not any(data[4:])) or data == MIT_MODE_BYTES)
        elif 0x15A <= cid <= 0x15F:
            valid = mit_frame_ok(data)
"""),
    ("""            raise ValueError('Joint targets require a complete atomic batch')
""", """            raise ValueError('Joint targets require a complete atomic batch')
    if any(0x15A <= cid <= 0x15F for cid, _ in decoded):
        if [cid for cid, _ in decoded] not in [MIT_IDS, MIT_IDS + [0x159]]:
            raise ValueError('MIT targets require a complete atomic batch')
"""),
])

if (d / 'wired_node.py').exists():
    patch('wired_node.py', [
        ("FOLLOW_MODE_FRAME = (0x151, bytes([1, 1, 100, 0xAD, 0, 0, 0, 0]))\n",
         "FOLLOW_MODE_FRAME = (0x151, bytes([1, 1, 100, 0xAD, 0, 0, 0, 0]))\n"
         "MIT_MODE_FRAME = (0x151, bytes([1, 6, 0, 0xAD, 0, 0, 0, 0]))  # V3 MOVE M\n"
         "MIT_IDS = list(range(0x15A, 0x160))\n"),
        ("""    follow_target = (message.get('follow') is True and
                     [cid for cid, _ in frames[:3]] == [0x155, 0x156, 0x157])
    follow_mode = message.get('follow') is True and frames == [FOLLOW_MODE_FRAME]
    refresh_mode = message.get('refresh_follow_mode', False)
    if refresh_mode is not False and (refresh_mode is not True or not follow_target or len(frames) != 4):
        raise ValueError('Mode refresh requires a complete follow target')
""", """    ids = [cid for cid, _ in frames]
    mit_target = message.get('follow') is True and ids[:6] == MIT_IDS
    follow_target = (message.get('follow') is True and ids[:3] == [0x155, 0x156, 0x157]) or mit_target
    follow_mode = message.get('follow') is True and frames in ([FOLLOW_MODE_FRAME], [MIT_MODE_FRAME])
    refresh_mode = message.get('refresh_follow_mode', False)
    if refresh_mode is True:
        if mit_target or not follow_target or len(frames) != 4:
            raise ValueError('Mode refresh requires a complete follow target')
    elif refresh_mode == 'mit':
        if not mit_target or len(frames) != 7:
            raise ValueError('MIT mode refresh requires a complete MIT target')
    elif refresh_mode is not False:
        raise ValueError('Invalid mode refresh')
"""),
        ("""        if refresh_mode:
            frames.insert(0, FOLLOW_MODE_FRAME)
""", """        if refresh_mode:
            frames.insert(0, MIT_MODE_FRAME if refresh_mode == 'mit' else FOLLOW_MODE_FRAME)
"""),
        ("""                    if (cid in (0x2A1, 0x2A5, 0x2A6, 0x2A7, 0x2A8, 0x4AF)
                            or 0x261 <= cid <= 0x266 or 0x150 <= cid <= 0x15F):
                        pending.append([cid, data[:length].hex(), stamp])
""", """                    if (cid in (0x2A1, 0x2A5, 0x2A6, 0x2A7, 0x2A8, 0x4AF)
                            or 0x261 <= cid <= 0x266 or 0x150 <= cid <= 0x15F):
                        pending.append([cid, data[:length].hex(), stamp])
                    elif 0x251 <= cid <= 0x256 and stamp - high_speed_sent.get(cid, 0.0) >= .009:
                        high_speed_sent[cid] = stamp   # joint current feedback, ~100 Hz each
                        pending.append([cid, data[:length].hex(), stamp])
"""),
        ("""    pending = []
""", """    pending = []
    high_speed_sent = {}
"""),
        ("""                                 follow_mode_with_target=True))
""", """                                 follow_mode_with_target=True, mit_follow=True,
                                 high_speed_feedback=True))
"""),
    ])
