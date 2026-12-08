"""Offline checks for the door MIT variant (no CAN, no motion). Run from ~/piper_teleop_cat_door."""
import importlib
import math
import struct
import sys
import types

import can
import numpy as np

sys.path.insert(0, '.')
import mit_assist as M
import wired_common as WC
from piper_sdk.protocol.protocol_v3.piper_protocol_v3 import C_PiperParserV3
from piper_sdk.piper_msgs.msg_v3.arm_messages import PiperMessage_V3 as PiperMessage
from piper_sdk.piper_msgs.msg_v3 import ArmMsgJointMitCtrl, ArmMsgType
from piper_sdk.kinematics.piper_fk import C_PiperForwardKinematics

rng = np.random.default_rng(0)
ok = lambda name: print('PASS', name)

# 1. encoder byte-identical to piper_sdk V3 (firmware V1.8-8+)
parser = C_PiperParserV3()
for n in range(2000):
    j = int(rng.integers(1, 7))
    pos, vel = rng.uniform(-3.2, 3.2), rng.uniform(-6, 6)
    kp, kd, t = rng.uniform(0, 300), rng.uniform(0, 5), rng.uniform(-8, 8)
    msg = PiperMessage()
    msg.type_ = getattr(ArmMsgType, 'PiperMsgJointMitCtrl_%d' % j)
    msg.arm_joint_mit_ctrl = ArmMsgJointMitCtrl(
        pos_ref=parser.FloatToUint(pos, -12.5, 12.5, 16), vel_ref=parser.FloatToUint(vel, -45, 45, 12),
        kp=parser.FloatToUint(kp, 0, 500, 12), kd=parser.FloatToUint(kd, -5, 5, 12),
        t_ref=parser.FloatToUint(t, -16, 16, 12))
    frame = can.Message()
    parser.EncodeMessage(msg, frame)
    assert frame.arbitration_id == 0x159 + j, hex(frame.arbitration_id)
    mine = M.encode_mit(pos, vel, kp, kd, t)
    assert bytes(frame.data) == mine, (j, pos, vel, kp, kd, t, bytes(frame.data).hex(), mine.hex())
    p2, v2, kp2, kd2, t2 = M.decode_mit(mine)
    assert abs(p2-pos) < 4e-4 and abs(v2-vel) < .03 and abs(kp2-kp) < .15 and abs(kd2-kd) < .003 and abs(t2-t) < .01
ok('encode_mit == piper_sdk V3 EncodeMessage (2000 random frames), decode round trip')

# 2. bridge validator
good = M.encode_mit(.5, 0, 100, 3, 2)
assert WC.mit_frame_ok(good)
assert not WC.mit_frame_ok(M.encode_mit(.5, 0, 100, 3, 12))      # |t_ref| > 8 Nm
assert not WC.mit_frame_ok(M.encode_mit(.5, 0, 400, 3, 2))       # kp > 300
assert not WC.mit_frame_ok(M.encode_mit(7.0, 0, 100, 3, 2))      # |pos| > 2pi
assert not WC.mit_frame_ok(M.encode_mit(.5, 0, 100, -1, 2))      # kd < 0
hexf = lambda frames: [[cid, bytes(d).hex()] for cid, d in frames]
mit_batch = [(0x15A+j, M.encode_mit(0, 0, 50, 1, 0)) for j in range(6)]
grip = (0x159, struct.pack('>iHBB', 50000, 500, 1, 0))
pos_batch = [(0x155, struct.pack('>ii', 0, 0)), (0x156, struct.pack('>ii', 0, 0)), (0x157, struct.pack('>ii', 0, 0))]
WC.validate_frames(hexf(pos_batch)); WC.validate_frames(hexf(pos_batch + [grip]))       # original still valid
WC.validate_frames(hexf([(0x151, bytes([1, 1, 100, 0xAD, 0, 0, 0, 0]))]))
WC.validate_frames(hexf([(0x151, bytes([1, 6, 0, 0xAD, 0, 0, 0, 0]))]))
WC.validate_frames(hexf(mit_batch)); WC.validate_frames(hexf(mit_batch + [grip]))
for bad in (mit_batch[:5], mit_batch[1:] + mit_batch[:1], pos_batch + mit_batch, mit_batch + pos_batch,
            [(0x151, bytes([1, 4, 100, 0xAD, 0, 0, 0, 0]))], [(0x151, bytes([1, 6, 0, 0, 0, 0, 0, 0]))]):
    try:
        WC.validate_frames(hexf(bad)); raise AssertionError('accepted bad batch %s' % [hex(c) for c, _ in bad])
    except ValueError:
        pass
ok('validate_frames: original batches valid; MIT batch valid; partial/mixed/bad mode rejected')

# 3. FK identical to piper_sdk CalFK (dh_is_offset=1)
fk = C_PiperForwardKinematics(1)
for _ in range(200):
    q = rng.uniform(-1.5, 1.5, 6)
    ref = np.array(fk.CalFK(list(q))[-1][:3]) / 1000
    assert np.allclose(M.fk_position(q), ref, atol=1e-9), (M.fk_position(q), ref)
ok('fk_position == piper_sdk CalFK flange position (200 poses)')

# 4. assist law
cfg = {'dh_is_offset': 1, 'mit_assist': {
    'kp': 100, 'kd': 3, 'deadband_deg': 1.5, 'gain_nm_per_deg': [.4, .4, .4, .2, .2, .2],
    'max_torque_nm': [4, 4, 4, 2, 2, 2], 'slew_nm_per_s': 15, 'space': 'joint'}}
A = M.MitAssist(cfg)
q = np.radians([-90, 30, -40, 0, 20, 0, 0])
tgt = q.copy(); tgt[3] += math.radians(6); tgt[4] -= math.radians(11); tgt[0] += math.radians(1)
tau, _ = A.desired_torque(tgt, q)
assert tau[0] == 0                                             # inside deadband
assert abs(tau[3] - .2*4.5) < 1e-9 and tau[3] > 0              # +6 deg -> +0.9 Nm
assert abs(tau[4] + 1.9) < 1e-9                                # -11 deg -> -1.9 Nm
tgt2 = q.copy(); tgt2[4] -= math.radians(40)
assert abs(A.desired_torque(tgt2, q)[0][4] + 2.0) < 1e-9       # capped at 2 Nm
# slew: 15 Nm/s at 120 Hz -> 0.125 Nm per cycle
A.reset(); t0 = 10.0
A.step(q, q, t0)
A.step(q, q, t0 + .6)                     # past the 0.5 s engage window
for i in range(1, 30):
    tau, vel = A.step(tgt2, q, t0 + .6 + i/120)
    if i == 1:
        assert abs(tau[4] + .125) < 1e-6, tau
assert abs(tau[4] + 2.0) < 1e-6
# engage check
A.reset()
lag = q.copy(); lag[1] += math.radians(3.5)            # pre-existing steady lag (J2 ~3.5 deg) is allowed
A.step(lag, q, 0.0); A.step(lag, q, .1)
try:
    A.step(tgt2, q, .2); raise AssertionError('engage check missed')   # J5 error grows by 40 deg
except RuntimeError as e:
    assert 'MIT 接管' in str(e) and 'J5' in str(e)
# mask
cfg_mask = {**cfg, 'mit_assist': {**cfg['mit_assist'], 'assist_joints': [0, 0, 0, 1, 1, 0]}}
tm, _ = M.MitAssist(cfg_mask).desired_torque(tgt, q)
assert tm[0] == 0 and tm[5] == 0 and tm[3] != 0
ok('joint-space pull-back: sign, deadband, cap, slew, engage check, mask')

# 4b. velocity feed-forward low-pass: noisy 120 Hz steps -> smooth vel_ref
F = M.MitAssist({**cfg, 'mit_assist': {**cfg['mit_assist'], 'velocity_filter_s': .04}})
R = M.MitAssist({**cfg, 'mit_assist': {**cfg['mit_assist'], 'velocity_filter_s': 0}})
base = np.radians([-90, 30, -40, 0, 20, 0, 0]); vf, vr = [], []
for i in range(240):
    tg = base.copy(); tg[4] += 1.0 * i/120 + rng.normal(0, math.radians(.15))   # 1 rad/s ramp + jitter
    vf.append(F.step(tg, tg, 50 + i/120)[1][4]); vr.append(R.step(tg, tg, 50 + i/120)[1][4])
vf, vr = np.array(vf[60:]), np.array(vr[60:])
assert abs(vf.mean() - 1.0) < .05 and vf.std() < vr.std() / 3, (vf.mean(), vf.std(), vr.std())
ok('velocity filter: keeps 1 rad/s mean, noise std %.2f -> %.2f rad/s' % (vr.std(), vf.std()))

# 4c. position-target filter: smooths jitter, bounded lag, no jump at start, J1-3 untouched
P = M.MitAssist({**cfg, 'mit_assist': {**cfg['mit_assist'], 'position_filter_s': [0, 0, 0, .03, .03, .03]}})
base = np.radians([-90, 30, -40, 0, 20, 0, 0]); outs, ins = [], []
for i in range(360):
    tg = base.copy(); tg[[1, 4]] += .5 * i/120; tg[4] += rng.normal(0, math.radians(.2))
    r = P.smooth_target(tg, 70 + i/120)
    if i == 0:
        assert np.allclose(r, tg)                                  # starts on the target: no jump
    outs.append(r); ins.append(tg)
outs, ins = np.array(outs), np.array(ins)
assert np.allclose(outs[:, 1], ins[:, 1])                          # J2 filter 0 -> untouched
jit_in, jit_out = np.std(np.diff(ins[120:, 4], 2)), np.std(np.diff(outs[120:, 4], 2))
lag = np.degrees(np.mean(ins[120:, 4] - outs[120:, 4]))
assert jit_out < jit_in / 2 and 0 < lag < 1.2, (jit_in, jit_out, lag)
ok('position filter 30 ms: jitter %.1fx lower, lag %.2f deg at 29 deg/s, no start jump, J1-3 untouched' % (jit_in/jit_out, lag))

# 5. Cartesian: tau = Jv^T F; F along (p_target - p); pulls toward the target in every pose
cfgc = {**cfg, 'mit_assist': {**cfg['mit_assist'], 'space': 'cartesian', 'max_torque_nm': 8,
                              'cartesian': {'stiffness_n_per_mm': 1.0, 'deadband_mm': 2, 'max_force_n': 20}}}
C = M.MitAssist(cfgc)
for _ in range(300):
    q = np.r_[rng.uniform([-2, 0, -2.5, -1.5, -1.2, -1.5], [2, 2.5, 0, 1.5, 1.2, 1.5]), 0]
    dq = rng.normal(0, math.radians(6), 6)
    tgt = q.copy(); tgt[:6] += dq
    tau, F = C.desired_torque(tgt, q)
    dx = M.fk_position(tgt) - M.fk_position(q)
    if np.linalg.norm(dx) <= .002:
        assert not tau.any(); continue
    assert np.dot(F, dx) > 0                                         # force points at the target
    J = M.position_jacobian(q)
    assert np.allclose(tau, np.clip(J.T @ F, -8, 8), atol=1e-9)
    # virtual work of tau along a small motion toward the target is positive
    assert np.dot(tau, np.linalg.pinv(J) @ dx) > 0 or np.linalg.norm(J.T @ F) < 1e-6
# numeric Jacobian vs finite difference sanity
q = np.radians([-90, 40, -50, 10, 30, 5])
J = M.position_jacobian(q); h = 1e-4
for j in range(6):
    e = np.zeros(6); e[j] = h
    assert np.allclose(J[:, j], (M.fk_position(q+e)-M.fk_position(q))/h, atol=1e-3)
ok('Cartesian pull-back: F toward target, tau = J(q)^T F, positive virtual work (300 poses)')

# 6. command(): MIT batch + gripper, labels = quantized pos
class FakeBus:
    def send_batch(self, frames, follow=False, refresh_mode=False):
        self.frames, self.refresh = frames, refresh_mode
        WC.validate_frames(hexf(frames))
        return True
bus = FakeBus(); A.reset()
q = np.radians([-90, 30, -40, 0, 20, 0]); tgt = np.r_[q + np.radians([0, 0, 0, 3, -3, 0]), .05]
applied = A.command(bus, tgt, np.r_[q, 0], 5.0, {'gripper_effort': 500}, follow=True, refresh_mode=True)
assert [c for c, _ in bus.frames] == list(M.MIT_IDS) + [0x159]
assert bus.refresh == 'mit'
assert np.max(np.abs(applied[:6] - tgt[:6])) < 4e-4 and applied[6] == .05
ok('MitAssist.command: atomic 6xMIT + 0x159 batch, refresh flag "mit", labels = sent pos')

# 7. LubanCat node apply_command (staged copy in cat_side/)
sys.path.insert(0, 'cat_side'); sys.modules.pop('wired_common')
N = importlib.import_module('wired_node')
assert 'cat_side' in sys.modules['wired_common'].__file__
sent = []
N.send_can = lambda bus, frames: sent.append(list(frames))
N.age_rejection = lambda *a: None
import multiprocessing as mp
st = N.GuardState(mp.get_context('spawn'))
import time as _t
for v in (st.peer_until, st.control_until, st.ui_until):
    v.value = _t.monotonic() + 100
rec = N.FollowClockRecovery()
base = dict(operation='op', sent=0, offset=0, uncertainty=0, follow=True)
N.apply_command(None, st, rec, 'op', dict(base, frames=hexf(mit_batch + [grip]), refresh_follow_mode='mit'))
assert sent[-1][0] == N.MIT_MODE_FRAME and [c for c, _ in sent[-1][1:]] == list(M.MIT_IDS) + [0x159]
N.apply_command(None, st, rec, 'op', dict(base, frames=hexf(pos_batch + [grip]), refresh_follow_mode=True))
assert sent[-1][0] == N.FOLLOW_MODE_FRAME                                                  # original path
N.apply_command(None, st, rec, 'op', dict(base, frames=hexf(mit_batch + [grip])))
assert [c for c, _ in sent[-1]] == list(M.MIT_IDS) + [0x159]
for bad in (dict(base, frames=hexf(mit_batch + [grip]), refresh_follow_mode=True),
            dict(base, frames=hexf(pos_batch + [grip]), refresh_follow_mode='mit'),
            dict(base, frames=hexf(mit_batch + [grip]), refresh_follow_mode='x')):
    try:
        N.apply_command(None, st, rec, 'op', bad); raise AssertionError('node accepted bad refresh')
    except ValueError:
        pass
ok('wired_node.apply_command: MIT refresh inserts MOVE M frame; position path unchanged; bad combos rejected')
print('ALL OFFLINE CHECKS PASSED')
