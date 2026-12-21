"""Offline test of planner="standby" (智能回零): the real Controller.plan_follower_home (-> standby_planner) + home_arms
against simulated arms (no CAN, no motion). usage: python test_standby_offline.py"""
import json, math, struct, sys, threading, time, types
from pathlib import Path
import numpy as np
import control
from control import Controller, HOME_PLAN_DEFAULTS
from hardware import startup_joint_target

HOME = startup_joint_target()


class SimArm:
    """Fake bus + reader: enables on 0x471, follows the commanded joints with a lag (and MOVE J speed)."""
    def __init__(self, channel, q0, follow_mode_speed=None):
        self.channel, self.q = channel, np.array(q0, float)
        self.target, self.enabled, self.mode = self.q.copy(), False, None
        self.t = time.monotonic()
        self.lock = threading.Lock()
        self.sent = []          # (time, cid)
        self.modes = []
        self.trace = []         # (time, q)
        self.collide_at = None  # simulated obstacle: freeze joint 2 after this time

    def send(self, msg, timeout=None):
        cid, d = msg.arbitration_id, bytes(msg.data)
        with self.lock:
            self.step()
            self.sent.append((time.monotonic(), cid))
            if cid == 0x471:
                self.enabled = True
            elif cid == 0x151:
                self.mode = d
                self.modes.append(d)
            elif 0x155 <= cid <= 0x157:
                a, b = struct.unpack('>ii', d)
                k = 2 * (cid - 0x155)
                self.target[k:k + 2] = np.array([a, b]) * math.pi / 180000

    def step(self):
        now = time.monotonic()
        dt, self.t = now - self.t, now
        if not self.enabled or self.mode is None:
            return
        if self.mode[3] == 0xAD:          # follow mode: first-order lag 40 ms
            new = self.q + (self.target - self.q) * min(1, dt / .04)
        else:                             # MOVE J at mode[2] %: ~1.8 deg/s per %
            v = math.radians(1.8 * self.mode[2]) * dt
            new = self.q + np.clip(self.target - self.q, -v, v)
        if self.collide_at is not None and now > self.collide_at:
            new[1] = self.q[1]
        self.q = new
        self.trace.append((now, self.q.copy()))

    # reader API
    def vector(self, leader=False, max_age=.15):
        with self.lock:
            self.step()
            now = time.monotonic()
            return np.r_[self.q, .01], np.full(4, now - .002)

    def status(self, require_enabled=False, allow_estop=False):
        with self.lock:
            self.step()
            st = bytes([1, 0, 1, 0, 0, 0, 0, 0])
            return st, [self.enabled] * 6


class Probe:
    def check(self):
        return time.monotonic()


def make_controller(follower_q, leader_q, cfg_home):
    c = Controller.__new__(Controller)
    c.cfg = dict(max_joint_speed_deg_s=[180, 195, 180, 225, 225, 225], max_tracking_error_deg=15.0,
                 tracking_response_window_s=.12, leader='can0', follower='can1')
    own = json.loads((Path(__file__).resolve().parent / 'home_plan.json').read_text())
    c.home_cfg = dict(HOME_PLAN_DEFAULTS, **dict(own, planner="standby", **cfg_home))
    c.home_cfg['leader_first'] = cfg_home.get('leader_first', False)
    c.home_request, c.home_plan, c.home_approved = None, None, False
    c.home_decision = threading.Event()
    c.stop = threading.Event()
    c.heartbeat = types.SimpleNamespace(value=0.0)
    c.command_lock = threading.RLock()
    c.cameras = None
    c.phase = ''
    c.leader = SimArm('can0', leader_q)
    c.follower = SimArm('can1', follower_q)
    return c


control.require_capture = lambda cameras: None
ok = True


def check(name, cond, detail=''):
    global ok
    ok &= bool(cond)
    print('%s %s %s' % ('PASS' if cond else 'FAIL', name, detail))


def run(c, approve=True, ui_delay=.5, collide=None):
    out = {}

    def body():
        try:
            if not control.leader_first(c.home_cfg):
                c.home_plan = c.plan_follower_home(Probe())
            if collide is not None:
                c.follower.collide_at = time.monotonic() + collide
            t0 = time.monotonic()
            c.home_arms(c.follower, c.leader, Probe())
            out['t'] = time.monotonic() - t0
        except Exception as e:
            out['error'] = str(e)
    th = threading.Thread(target=body)
    th.start()
    while c.home_request is None and th.is_alive():
        time.sleep(.02)
    req = c.home_request
    if req is not None:
        out['sent_before_confirm'] = len(c.follower.sent) + len(c.leader.sent)
        out['request'] = req
        time.sleep(ui_delay)
        out['before'] = (len(c.leader.sent),len(c.follower.sent),c.leader.q.copy())
        c.approve_home(req, approve)
    th.join(300)
    return out


fallen = np.radians([-83, 164, -103, -72, 6, 68])       # real 15:41 stop pose, on the ground
leader = np.radians([-80, 150, -95, -60, 5, 60])
if '--early' in sys.argv:
    for case in ('success', 'decline', 'timeout', 'escape', 'blocked', 'dialog_timeout'):
        c = make_controller(fallen, leader, dict(enabled=True, leader_first=True, leader_speed_pct=5))
        if case == 'escape':
            threading.Timer(.35, c.stop.set).start()
        if case == 'timeout':
            c.home_cfg['planning_timeout_s'] = .25
        if case == 'dialog_timeout':
            c.home_cfg['confirm_timeout_s'] = .15
        if case == 'blocked':
            c.leader.collide_at = time.monotonic()
        r = run(c, approve=case != 'decline', ui_delay=5.5 if case == 'blocked' else .5)
        check(case + ' leader only 5%', c.leader.modes and all(x[2:4] == bytes([5,0]) for x in c.leader.modes))
        if case in ('success', 'decline'):
            n, f, q = r['before']
            check(case + ' leader moved before confirmation, follower untouched',
                  n > 5 and f == 0 and q[1] < leader[1] and r['request']['leader_first'])
        if case == 'success':
            check('both finish', 't' in r and all(np.max(abs(a.q-HOME)) < .01 for a in (c.leader,c.follower)), r.get('error',r.get('t')))
        else:
            expected = dict(decline='取消',timeout='规划超时',escape='中止',blocked='无进展',dialog_timeout='确认超时')
            check(case + ' abort without follower motion', expected[case] in r.get('error','') and not c.follower.sent, r.get('error'))
    sys.exit(0 if ok else 1)

from standby_planner import StandbyModel
m = StandbyModel()
for name, q0 in (('basket (touching right panel)', np.radians([145, 147, -27, -17, -20, 57])),
                 ('fallen on the ground', fallen)):
    c = make_controller(q0, leader, dict(enabled=True, leader_speed_pct=15))
    r = run(c)
    req = r.get('request') or {}
    check(name + ': plan shown before any CAN frame', r.get('sent_before_confirm') == 0, str(r.get('sent_before_confirm')))
    check(name + ': home completes', 'error' not in r and 't' in r,
          str(r.get('error', '%s, %.1f s' % (req.get('plan') and req['plan'].method, r.get('t', -1)))))
    tr = np.array([q for _, q in c.follower.trace])
    check(name + ': follower ends at home', np.max(np.abs(np.degrees(c.follower.q - HOME))) < .6)
    parts = [n.split('#')[0] for n in m.names()]
    groups = [i for i in range(len(parts)) if i == 0 or parts[i] != parts[i - 1]]
    V = np.maximum.reduceat(m.violations(tr[::3], .01, 0.0, 0.0), groups, axis=1)
    worst = float(np.max(V - np.maximum(V[0], 0)[None]))
    check(name + ': no part gets closer than at start (dense model, margin 0)', worst <= .003, '%.1f mm' % (worst * 1000))

c = make_controller(fallen, leader, dict(enabled=True, leader_speed_pct=15))
r = run(c)
check('plan shown before any CAN frame', r.get('sent_before_confirm') == 0, str(r.get('sent_before_confirm')))
req = r.get('request') or {}
check('request has dialog frames', len(req.get('prims', {}).get('frames', [])) > 10)
check('home completes', 'error' not in r and 't' in r, str(r.get('error', '%.1f s' % r.get('t', -1))))
tr = np.array([q for _, q in c.follower.trace]); tt = np.array([t for t, _ in c.follower.trace])
check('follower ends at home', np.max(np.abs(np.degrees(c.follower.q - HOME))) < .6,
      str(np.round(np.degrees(c.follower.q), 2)))
check('leader ends at home', np.max(np.abs(np.degrees(c.leader.q - HOME))) < .6)
v = np.degrees(np.max(np.abs(np.diff(tr, axis=0)) / np.maximum(np.diff(tt), 1e-3)[:, None]))
check('follower speed <= ~20 deg/s', v < 24, '%.1f deg/s' % v)
check('follower 0xAD then MOVE J 5%, leader MOVE J 15%',
      c.follower.modes[0][3] == 0xAD and c.follower.mode == bytes(control.FINAL_MOVEJ_MODE)
      and c.leader.mode[2] == 15)
P, _ = m.world_points(tr[::5])
zmin = P[..., 2].min(axis=1)
check('lowest arm point never below start', zmin.min() >= zmin[0] - .005,
      'start %.0f mm, min %.0f mm above ground' % (1000*(zmin[0]-m.ground_z), 1000*(zmin.min()-m.ground_z)))

c = make_controller(fallen, leader, dict(enabled=True, leader_speed_pct=15))
r = run(c, approve=False)
check('decline -> error, no frames sent', 'error' in r and len(c.follower.sent) == 0 and len(c.leader.sent) == 0, r.get('error', ''))

c = make_controller(fallen, leader, dict(enabled=True, leader_speed_pct=15))
r = run(c, collide=2.0)
check('blocked joint -> tracking stop', 'error' in r and '跟踪' in r['error'], r.get('error', ''))

c = make_controller(fallen, leader, dict(enabled=True, leader_speed_pct=15))
t = threading.Timer(1.0, c.stop.set); t.start()
r = run(c, ui_delay=3)
check('Esc while dialog open -> stops before motion', 'error' in r and len(c.follower.sent) == 0, r.get('error', ''))

c = make_controller(fallen, leader, dict(enabled=False))
th = threading.Thread(target=lambda: c.home_arms(c.follower, c.leader, Probe())); t0 = time.monotonic(); th.start(); th.join(150)
check('disabled -> original MOVE J 5%% both arms', c.follower.mode[2] == 5 and c.follower.mode[3] == 0 and c.home_request is None,
      '%.1f s' % (time.monotonic() - t0))
print('ALL HOME CHECKS PASSED' if ok else 'SOME CHECKS FAILED')
sys.exit(0 if ok else 1)
