"""Switch MIT to the piper_sdk V3 protocol (firmware V1.8-8+, follower reports V1.9):
MOVE M = move_mode 0x06 (0x04 is not MIT on V3), frame t_ref 12-bit over +-16 Nm, no CRC.

usage: python3 fix_v3.py <dir> [<dir> ...]   patches whichever of mit_assist.py, control.py,
       wired_common.py, wired_node.py, patch_bridge_mit.py exist there (backup *.bak_v2_<time>)."""
import shutil
import sys
import time
from pathlib import Path

stamp = time.strftime('%Y%m%d_%H%M%S')

FIXES = {
    'mit_assist.py': [
        ("MIT_MODE_FRAME = (0x151, bytes([1, 4, 100, 0xAD, 0, 0, 0, 0]))   # CAN ctrl, MOVE M, 100 %, MIT\n",
         "MIT_MODE_FRAME = (0x151, bytes([1, 6, 0, 0xAD, 0, 0, 0, 0]))   # CAN ctrl, MOVE M (V3: 0x06), MIT; = SDK V3 demo\n"),
        ("P_RANGE, V_RANGE, KP_RANGE, KD_RANGE, T_RANGE = (-12.5, 12.5), (-45.0, 45.0), (0.0, 500.0), (-5.0, 5.0), (-8.0, 8.0)\n",
         "# piper_sdk V3 (firmware V1.8-8+): t_ref 12 bit over +-16 Nm, no CRC\n"
         "P_RANGE, V_RANGE, KP_RANGE, KD_RANGE, T_RANGE = (-12.5, 12.5), (-45.0, 45.0), (0.0, 500.0), (-5.0, 5.0), (-16.0, 16.0)\n"),
        ("    t = _f2u(t_ref, T_RANGE, 8)\n", "    t = _f2u(t_ref, T_RANGE, 12)\n"),
        ("""         k & 0xFF, (d >> 4) & 0xFF, ((d & 0xF) << 4) | ((t >> 4) & 0xF)]
    crc = (b[0] ^ b[1] ^ b[2] ^ b[3] ^ b[4] ^ b[5] ^ b[6]) & 0x0F
    b.append(((t << 4) & 0xF0) | crc)
    return bytes(b)
""", """         k & 0xFF, (d >> 4) & 0xFF, ((d & 0xF) << 4) | ((t >> 8) & 0xF), t & 0xFF]
    return bytes(b)
"""),
        ("""    \"\"\"Return (pos, vel, kp, kd, t_ref); raises ValueError on CRC mismatch.\"\"\"
    b = bytes(data)
    if len(b) != 8:
        raise ValueError('MIT frame length')
    if (b[0] ^ b[1] ^ b[2] ^ b[3] ^ b[4] ^ b[5] ^ b[6]) & 0x0F != b[7] & 0x0F:
        raise ValueError('MIT frame CRC')
""", """    \"\"\"Return (pos, vel, kp, kd, t_ref) from a V3 JointMitCtrl payload.\"\"\"
    b = bytes(data)
    if len(b) != 8:
        raise ValueError('MIT frame length')
"""),
        ("    t = ((b[6] & 0xF) << 4) | (b[7] >> 4)\n", "    t = ((b[6] & 0xF) << 8) | b[7]\n"),
        ("            _u2f(d, KD_RANGE, 12), _u2f(t, T_RANGE, 8))\n", "            _u2f(d, KD_RANGE, 12), _u2f(t, T_RANGE, 12))\n"),
    ],
    'control.py': [
        ("status[2] not in ((1, 4) if self.mit is not None else (1,))",
         "status[2] not in ((1, 6) if self.mit is not None else (1,))"),
    ],
    'wired_common.py': [
        ("MIT_MODE_BYTES = bytes([1, 4, 100, 0xAD, 0, 0, 0, 0])  # CAN ctrl, MOVE M, 100 %, MIT\n",
         "MIT_MODE_BYTES = bytes([1, 6, 0, 0xAD, 0, 0, 0, 0])  # CAN ctrl, MOVE M (V3: 0x06), MIT\n"),
        ("""    \"\"\"JointMitCtrl payload: CRC valid and gains/torque inside the bridge limits.\"\"\"
    b = data
    if (b[0] ^ b[1] ^ b[2] ^ b[3] ^ b[4] ^ b[5] ^ b[6]) & 0x0F != b[7] & 0x0F:
        return False
""", """    \"\"\"JointMitCtrl payload (piper_sdk V3 layout): gains/torque inside the bridge limits.\"\"\"
    b = data
"""),
        ("    torque = (((b[6] & 0xF) << 4) | (b[7] >> 4)) * 16.0 / 255 - 8.0\n",
         "    torque = (((b[6] & 0xF) << 8) | b[7]) * 32.0 / 4095 - 16.0\n"),
    ],
    'wired_node.py': [
        ("MIT_MODE_FRAME = (0x151, bytes([1, 4, 100, 0xAD, 0, 0, 0, 0]))\n",
         "MIT_MODE_FRAME = (0x151, bytes([1, 6, 0, 0xAD, 0, 0, 0, 0]))  # V3 MOVE M\n"),
    ],
    'patch_bridge_mit.py': [
        ('"MIT_MODE_BYTES = bytes([1, 4, 100, 0xAD, 0, 0, 0, 0])  # CAN ctrl, MOVE M, 100 %, MIT\\n"',
         '"MIT_MODE_BYTES = bytes([1, 6, 0, 0xAD, 0, 0, 0, 0])  # CAN ctrl, MOVE M (V3: 0x06), MIT\\n"'),
        ('     "    \\"\\"\\"JointMitCtrl payload: CRC valid and gains/torque inside the bridge limits.\\"\\"\\"\\n"\n'
         '     "    b = data\\n"\n'
         '     "    if (b[0] ^ b[1] ^ b[2] ^ b[3] ^ b[4] ^ b[5] ^ b[6]) & 0x0F != b[7] & 0x0F:\\n"\n'
         '     "        return False\\n"\n',
         '     "    \\"\\"\\"JointMitCtrl payload (piper_sdk V3 layout): gains/torque inside the bridge limits.\\"\\"\\"\\n"\n'
         '     "    b = data\\n"\n'),
        ('     "    torque = (((b[6] & 0xF) << 4) | (b[7] >> 4)) * 16.0 / 255 - 8.0\\n"',
         '     "    torque = (((b[6] & 0xF) << 8) | b[7]) * 32.0 / 4095 - 16.0\\n"'),
        ('         "MIT_MODE_FRAME = (0x151, bytes([1, 4, 100, 0xAD, 0, 0, 0, 0]))\\n"',
         '         "MIT_MODE_FRAME = (0x151, bytes([1, 6, 0, 0xAD, 0, 0, 0, 0]))  # V3 MOVE M\\n"'),
    ],
}

for folder in map(Path, sys.argv[1:]):
    for name, pairs in FIXES.items():
        p = folder / name
        if not p.exists():
            continue
        text = p.read_text()
        if 'V3' in text and ('MOVE M (V3' in text or 'V3 MOVE M' in text or 'status[2] not in ((1, 6)' in text):
            print(p, 'already V3'); continue
        for old, new in pairs:
            assert text.count(old) == 1, (str(p), old[:80], text.count(old))
            text = text.replace(old, new)
        shutil.copy2(p, p.with_name(p.name + '.bak_v2_' + stamp))
        p.write_text(text)
        print(p, 'patched to V3')
