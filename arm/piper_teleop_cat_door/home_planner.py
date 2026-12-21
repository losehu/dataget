"""Collision-aware return-to-home planning for the follower PiPER-L on the X1W wedge mount.

Pure numpy (the ARM venv has no scipy / collision libraries).

Model  : the URDF in robot_model/ (legs at cad_pose.yaml, ground = lowest wheel point).
Check  : surface points sampled on every moving arm body (links, flange, gripper, wrist camera)
         against the ground plane, every static collision primitive of the vehicle (boxes,
         cylinders, mesh bounding boxes) and the proximal arm links (self collision), each
         inflated by a margin.
Rule   : "never deeper than at the start" -- a pose is allowed when, for every obstacle, its
         penetration into the inflated obstacle is not larger than it was at the start pose.
         Ground: the lowest arm point may never go below min(start lowest point, ground + 15 cm),
         so a wrong leg posture in the model (ground actually higher) cannot make the arm probe
         downward; and once lifted it may not sink back (monotone within that band).
Plan   : direct joint line -> structured two-stage candidates -> RRT-Connect; shortcut; the
         path is re-checked at 0.5 deg resolution before it is accepted.
Timing : straight joint segments, stop at each corner, synchronized trapezoid per segment.
"""
import math
import re
import struct
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np

HOME = np.radians([-90.0, 0.0, 0.0, 0.0, 0.0, 0.0])
ARM_JOINTS = ['link%d_joint' % i for i in range(1, 7)]
MODEL_DIR = Path(__file__).resolve().parent / 'robot_model' / 'x1w_piper_l_model'

# Fixed parts of the arm mount that link1/link2 legitimately touch.
MOUNT = ('piperL_base_link', 'arm_mount_wedge_link', 'arm_support_link')
# Bodies checked against the proximal arm (self collision): wrist and hand.
DISTAL = ('link4', 'link5', 'link6', 'piperL_flange_link', 'piperL_gripper_base',
          'piperL_gripper_link1', 'piperL_gripper_link2', 'd435i_wrist_mount_link', 'd435i_wrist_link')
PROXIMAL = ('piperL_base_link', 'link1', 'link2')


# ----------------------------------------------------------------------------- geometry helpers
def rot_rpy(r, p, y):
    cr, sr, cp, sp, cy, sy = math.cos(r), math.sin(r), math.cos(p), math.sin(p), math.cos(y), math.sin(y)
    return np.array([[cy*cp, cy*sp*sr - sy*cr, cy*sp*cr + sy*sr],
                     [sy*cp, sy*sp*sr + cy*cr, sy*sp*cr - cy*sr],
                     [-sp, cp*sr, cp*cr]])


def tf(xyz=(0, 0, 0), rpy=(0, 0, 0)):
    T = np.eye(4)
    T[:3, :3] = rot_rpy(*rpy)
    T[:3, 3] = xyz
    return T


def axis_rot(axis, a):
    """Batch rotation about a unit axis: a (K,) -> (K,4,4)."""
    a = np.asarray(a, float)
    x, y, z = axis
    c, s = np.cos(a), np.sin(a)
    C = 1 - c
    T = np.zeros(a.shape + (4, 4))
    T[..., 0, 0] = c + x*x*C
    T[..., 0, 1] = x*y*C - z*s
    T[..., 0, 2] = x*z*C + y*s
    T[..., 1, 0] = y*x*C + z*s
    T[..., 1, 1] = c + y*y*C
    T[..., 1, 2] = y*z*C - x*s
    T[..., 2, 0] = z*x*C - y*s
    T[..., 2, 1] = z*y*C + x*s
    T[..., 2, 2] = c + z*z*C
    T[..., 3, 3] = 1
    return T


def load_mesh(path):
    """Triangles (n,3,3) from a binary/ASCII STL or an OBJ."""
    path = Path(path)
    data = path.read_bytes()
    if path.suffix.lower() == '.obj':
        v, f = [], []
        for line in data.decode('utf8', 'replace').splitlines():
            if line.startswith('v '):
                v.append([float(x) for x in line.split()[1:4]])
            elif line.startswith('f '):
                idx = [int(t.split('/')[0]) for t in line.split()[1:]]
                for k in range(1, len(idx) - 1):
                    f.append([idx[0], idx[k], idx[k + 1]])
        v = np.array(v)
        f = np.array(f)
        f = np.where(f < 0, len(v) + f, f - 1)
        return v[f]
    if len(data) >= 84:
        n = struct.unpack('<I', data[80:84])[0]
        if 84 + 50 * n == len(data):
            rec = np.frombuffer(data, dtype=np.dtype([('n', '<f4', 3), ('v', '<f4', (3, 3)), ('a', '<u2')]),
                                count=n, offset=84)
            return rec['v'].astype(float)
    nums = re.findall(rb'vertex\s+(\S+)\s+(\S+)\s+(\S+)', data)
    return np.array(nums, dtype=float).reshape(-1, 3, 3)


def surface_points(tris, n, rng):
    """Area-weighted surface samples plus the extreme vertices (the hull is never missed)."""
    a = 0.5 * np.linalg.norm(np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]), axis=1)
    pick = rng.choice(len(tris), size=n, p=a / a.sum())
    u, v = rng.random(n), rng.random(n)
    flip = u + v > 1
    u[flip], v[flip] = 1 - u[flip], 1 - v[flip]
    t = tris[pick]
    pts = t[:, 0] + u[:, None] * (t[:, 1] - t[:, 0]) + v[:, None] * (t[:, 2] - t[:, 0])
    verts = tris.reshape(-1, 3)
    extremes = [verts[np.argmax(verts @ d)] for d in
                np.vstack([np.eye(3), -np.eye(3), np.array([[1, 1, 1], [1, 1, -1], [1, -1, 1], [-1, 1, 1],
                                                            [-1, -1, -1], [-1, -1, 1], [-1, 1, -1], [1, -1, -1]])])]
    return np.vstack([pts, extremes])


def box_points(size, n_per_edge=4):
    h = np.asarray(size) / 2
    g = np.linspace(-1, 1, n_per_edge)
    pts = np.array([[x, y, z] for x in g for y in g for z in g])
    pts = pts[np.max(np.abs(pts), axis=1) >= 1 - 1e-9]       # surface only
    return pts * h


def hull2d(p):
    """Monotone-chain convex hull of 2-D points."""
    p = np.unique(np.round(p, 6), axis=0)
    if len(p) < 3:
        return p
    p = p[np.lexsort((p[:, 1], p[:, 0]))]

    def half(points):
        h = []
        # Equivalent 2D determinant, avoiding one NumPy dispatch per turn.
        for q in points.tolist():
            while len(h) >= 2:
                a, b = h[-2], h[-1]
                if (b[0]-a[0])*(q[1]-a[1]) - (b[1]-a[1])*(q[0]-a[0]) > 0:
                    break
                h.pop()
            h.append(q)
        return h
    lower, upper = half(p), half(p[::-1])
    return np.array(lower[:-1] + upper[:-1])


# ----------------------------------------------------------------------------- robot model
class Obstacle:
    """Static primitive in the vehicle frame: 'box' (half extents) or 'cyl' (radius, half length on z)."""
    def __init__(self, name, link, kind, T, dims):
        self.name, self.link, self.kind = name, link, kind
        self.T = T
        self.Tinv = np.linalg.inv(T)
        self.dims = np.asarray(dims, float)
        r = np.linalg.norm(self.dims) if kind == 'box' else math.hypot(self.dims[0], self.dims[1])
        self.center, self.radius = T[:3, 3].copy(), r

    def depth(self, pts, margin):
        """Penetration depth of each point into the obstacle inflated by `margin` (<=0: outside)."""
        p = pts @ self.Tinv[:3, :3].T + self.Tinv[:3, 3]
        if self.kind == 'box':
            return np.min(self.dims + margin - np.abs(p), axis=-1)
        radial = np.hypot(p[..., 0], p[..., 1])
        return np.minimum(self.dims[0] + margin - radial, self.dims[1] + margin - np.abs(p[..., 2]))

    def outline_points(self):
        if self.kind == 'box':
            c = np.array([[x, y, z] for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)]) * self.dims
        else:
            a = np.linspace(0, 2 * math.pi, 16, endpoint=False)
            ring = np.c_[np.cos(a), np.sin(a)] * self.dims[0]
            c = np.vstack([np.c_[ring, np.full(16, z)] for z in (-self.dims[1], self.dims[1])])
        return c @ self.T[:3, :3].T + self.T[:3, 3]


class RobotModel:
    def __init__(self, folder=MODEL_DIR, points_per_link=160, seed=7):
        folder = Path(folder)
        self.folder = folder
        root = ET.parse(folder / 'delivery_robot.urdf').getroot()
        self.joints, self.child_joint = {}, {}
        for j in root.findall('joint'):
            o = j.find('origin')
            ax = j.find('axis')
            lim = j.find('limit')
            info = dict(name=j.get('name'), type=j.get('type'), parent=j.find('parent').get('link'),
                        child=j.find('child').get('link'),
                        T=tf([float(v) for v in o.get('xyz', '0 0 0').split()],
                             [float(v) for v in o.get('rpy', '0 0 0').split()]) if o is not None else np.eye(4),
                        axis=np.array([float(v) for v in ax.get('xyz').split()]) if ax is not None else np.array([0, 0, 1.]),
                        lower=float(lim.get('lower')) if lim is not None else 0.0,
                        upper=float(lim.get('upper')) if lim is not None else 0.0)
            info['axis'] = info['axis'] / np.linalg.norm(info['axis'])
            self.joints[info['name']] = info
            self.child_joint[info['child']] = info
        self.links = {}
        for l in root.findall('link'):
            cols = []
            for c in l.findall('collision'):
                o = c.find('origin')
                T = tf([float(v) for v in o.get('xyz', '0 0 0').split()],
                       [float(v) for v in o.get('rpy', '0 0 0').split()]) if o is not None else np.eye(4)
                g = c.find('geometry')[0]
                cols.append((g.tag, dict(g.attrib), T))
            self.links[l.get('name')] = cols
        self.fixed_q = self._cad_pose(folder / 'cad_pose.yaml')
        self.limits = np.array([[self.joints[n]['lower'], self.joints[n]['upper']] for n in ARM_JOINTS])
        # moving links = descendants of link1_joint
        self.moving = []
        frontier = [self.joints['link1_joint']['child']]
        while frontier:
            link = frontier.pop(0)
            self.moving.append(link)
            frontier += [j['child'] for j in self.joints.values() if j['parent'] == link]
        self.chain = {link: self._chain_to(link) for link in self.moving}
        self.static_T = self._static_transforms()
        rng = np.random.default_rng(seed)
        self._build_obstacles()
        self._build_points(points_per_link, rng)
        self._build_proximal_boxes()
        self.ground_z = self._ground()

    # --- kinematics
    @staticmethod
    def _cad_pose(path):
        q = {}
        for line in path.read_text().splitlines():
            m = re.match(r'\s*([A-Za-z0-9_]+_joint)\s*:\s*([-+0-9.eE]+)\s*$', line)
            if m:
                q[m.group(1)] = float(m.group(2))
        return q

    def _chain_to(self, link):
        chain = []
        while link in self.child_joint:
            j = self.child_joint[link]
            chain.append(j)
            link = j['parent']
        return chain[::-1]

    def _joint_tf(self, j, value):
        """Batch joint transform for value (K,)."""
        value = np.atleast_1d(np.asarray(value, float))
        if j['type'] in ('revolute', 'continuous'):
            return j['T'] @ axis_rot(j['axis'], value)
        if j['type'] == 'prismatic':
            M = np.tile(np.eye(4), value.shape + (1, 1))
            M[..., :3, 3] = value[..., None] * j['axis']
            return j['T'] @ M
        return np.broadcast_to(j['T'], value.shape + (4, 4))

    def _static_transforms(self):
        out = {'base_link': np.eye(4)}
        for name in self.links:
            if name in self.moving or name == 'base_link':
                continue
            T = np.eye(4)
            for j in self._chain_to(name):
                T = T @ self._joint_tf(j, [self.fixed_q.get(j['name'], 0.0)])[0]
            out[name] = T
        return out

    def link_transforms(self, Q, gripper=0.0):
        """Q (K,6) firmware joint angles -> {link: (K,4,4)} in the vehicle frame."""
        Q = np.atleast_2d(np.asarray(Q, float))
        K = len(Q)
        values = {n: Q[:, i] for i, n in enumerate(ARM_JOINTS)}
        values['piperL_gripper_joint1'] = np.full(K, gripper / 2)
        values['piperL_gripper_joint2'] = np.full(K, -gripper / 2)
        values['gripper_joint'] = np.full(K, gripper)
        base = self.static_T[self.joints['link1_joint']['parent']]
        out = {}
        for link in self.moving:      # parents come first (BFS order)
            j = self.child_joint[link]
            parent = out[j['parent']] if j['parent'] in out else np.broadcast_to(base, (K, 4, 4))
            out[link] = parent @ self._joint_tf(j, values.get(j['name'], np.zeros(K)))
        return out

    def arm_base(self):
        return self.static_T[self.joints['link1_joint']['parent']]

    # --- collision model
    def _mesh(self, attrs):
        tris = load_mesh(self.folder / attrs['filename'])
        if 'scale' in attrs:
            tris = tris * np.array([float(v) for v in attrs['scale'].split()])
        return tris

    def _build_obstacles(self):
        self.obstacles = []
        for link, cols in self.links.items():
            if link in self.moving:
                continue
            for k, (kind, attrs, T) in enumerate(cols):
                W = self.static_T[link] @ T
                name = '%s#%d' % (link, k)
                if kind == 'box':
                    self.obstacles.append(Obstacle(name, link, 'box', W, np.array(attrs['size'].split(), float) / 2))
                elif kind == 'cylinder':
                    self.obstacles.append(Obstacle(name, link, 'cyl', W,
                                                   [float(attrs['radius']), float(attrs['length']) / 2]))
                elif kind == 'mesh':
                    v = self._mesh(attrs).reshape(-1, 3)
                    lo, hi = v.min(0), v.max(0)
                    self.obstacles.append(Obstacle(name, link, 'box', W @ tf((lo + hi) / 2), (hi - lo) / 2))

    def _build_points(self, n, rng):
        """Sample points per moving body in its own link frame."""
        self.body_pts = {}
        for link in self.moving:
            pts = []
            for kind, attrs, T in self.links[link]:
                if kind == 'mesh':
                    tris = self._mesh(attrs)
                    big = link in ('link2', 'link3')
                    local = surface_points(tris, n * (2 if big else 1), rng)
                elif kind == 'box':
                    local = box_points(np.array(attrs['size'].split(), float))
                else:
                    continue
                pts.append(local @ T[:3, :3].T + T[:3, 3])
            if pts:
                self.body_pts[link] = np.vstack(pts)
        self.point_links = list(self.body_pts)
        self.pt_counts = [len(self.body_pts[l]) for l in self.point_links]

    def _build_proximal_boxes(self):
        """Self collision: tight boxes of base / link1 / link2 in their own frames."""
        self.prox = {}
        for link in PROXIMAL:
            v = np.vstack([self._mesh(a).reshape(-1, 3) @ T[:3, :3].T + T[:3, 3]
                           for kind, a, T in self.links[link] if kind == 'mesh'])
            lo, hi = v.min(0), v.max(0)
            self.prox[link] = ((lo + hi) / 2, (hi - lo) / 2)

    def _ground(self):
        zs = []
        for o in self.obstacles:
            if o.link.endswith('_foot'):
                zs.append(o.outline_points()[:, 2].min())
        return float(min(zs))

    # --- evaluation
    def world_points(self, Q, gripper=0.0):
        """(K, N, 3) points and the link index of each point."""
        T = self.link_transforms(Q, gripper)
        chunks = [np.einsum('kij,nj->kni', T[l][:, :3, :3], self.body_pts[l]) + T[l][:, None, :3, 3]
                  for l in self.point_links]
        return np.concatenate(chunks, axis=1), T

    def _spheres(self):
        if not hasattr(self, '_sph'):
            c = np.array([self.body_pts[l].mean(0) for l in self.point_links])
            r = np.array([np.linalg.norm(self.body_pts[l] - ci, axis=1).max() for l, ci in zip(self.point_links, c)])
            oc = np.array([o.center for o in self.obstacles])
            orad = np.array([o.radius for o in self.obstacles])
            skip = np.array([[o.link in MOUNT and l in ('link1', 'link2') for o in self.obstacles]
                             for l in self.point_links])
            self._sph = c, r, oc, orad, skip
        return self._sph

    def violations(self, Q, gripper=0.0, margin=0.02, ground_margin=0.03):
        """Per configuration: vector of penetration depths [ground, obstacles..., self...] (<=0 = clear)."""
        Q = np.atleast_2d(Q)
        K = len(Q)
        T = self.link_transforms(Q, gripper)
        c, r, oc, orad, skip = self._spheres()
        nO = len(self.obstacles)
        out = np.full((K, 1 + nO + len(PROXIMAL)), -1.0)
        P = {}
        zmin = np.full(K, np.inf)
        centers = np.empty((K, len(self.point_links), 3))
        for i, l in enumerate(self.point_links):
            M = T[l]
            P[l] = np.einsum('kij,nj->kni', M[:, :3, :3], self.body_pts[l]) + M[:, None, :3, 3]
            zmin = np.minimum(zmin, P[l][..., 2].min(axis=1))
            centers[:, i] = M[:, :3, :3] @ c[i] + M[:, :3, 3]
        out[:, 0] = self.ground_z + ground_margin - zmin
        near = (np.linalg.norm(centers[:, :, None] - oc[None, None], axis=-1)
                < (r[:, None] + orad[None] + margin)[None])                      # K x L x O
        near &= ~skip[None]
        for li, oi in np.argwhere(near.any(axis=0)):
            ks = near[:, li, oi]
            d = self.obstacles[oi].depth(P[self.point_links[li]][ks], margin).max(axis=1)
            out[ks, 1 + oi] = np.maximum(out[ks, 1 + oi], d)
        distal = np.concatenate([P[l] for l in DISTAL if l in P], axis=1)
        for j, link in enumerate(PROXIMAL):
            cc, h = self.prox[link]
            M = T[link] if link in T else np.broadcast_to(self.static_T[link], (K, 4, 4))
            local = np.einsum('kji,knj->kni', M[:, :3, :3], distal - M[:, None, :3, 3]) - cc
            out[:, 1 + nO + j] = np.min(h + margin - np.abs(local), axis=-1).max(axis=1)
        return out

    def names(self):
        return ['ground'] + [o.name for o in self.obstacles] + ['self:' + l for l in PROXIMAL]


# ----------------------------------------------------------------------------- planner
class Plan:
    def __init__(self, waypoints, method, model, start_viol, gripper, vmax, amax, planning_s, checked):
        self.waypoints = np.asarray(waypoints, float)
        self.method = method
        self.gripper = gripper
        self.planning_s = planning_s
        self.checked = checked
        self.seg_T, self.seg_va = [], []
        for a, b in zip(self.waypoints[:-1], self.waypoints[1:]):
            d = np.abs(b - a)
            moving = d > 1e-9
            # path parameter s in [0,1]: every joint stays within its speed and acceleration limit
            vs = float(np.min(vmax[moving] / d[moving])) if moving.any() else 1.0
            as_ = float(np.min(amax[moving] / d[moving])) if moving.any() else 1.0
            self.seg_va.append((vs, as_))
            self.seg_T.append(_trap_time(1.0, vs, as_) if moving.any() else 0.0)
        self.duration = float(sum(self.seg_T))
        Q = self.sample(np.linspace(0, self.duration, max(2, int(self.duration * 60))))
        P, _ = model.world_points(Q, gripper)
        self.min_point_z = float(P[..., 2].min() - model.ground_z)          # clearance to ground (m)
        self.start_min_z = float(model.world_points(self.waypoints[:1], gripper)[0][..., 2].min() - model.ground_z)
        self.max_speed_deg_s = float(np.degrees(np.max(np.abs(np.diff(Q, axis=0)) /
                                                       (self.duration / max(1, len(Q) - 1)))))

    def sample(self, t):
        """Joint target(s) at time(s) t since start."""
        t = np.atleast_1d(np.asarray(t, float))
        out = np.empty((len(t), 6))
        edges = np.r_[0, np.cumsum(self.seg_T)]
        for i, ti in enumerate(t):
            k = int(np.clip(np.searchsorted(edges, ti, side='right') - 1, 0, len(self.seg_T) - 1))
            T = self.seg_T[k]
            s = 1.0 if T <= 0 else _trap_s(np.clip(ti - edges[k], 0, T), T, *self.seg_va[k])
            out[i] = self.waypoints[k] + s * (self.waypoints[k + 1] - self.waypoints[k])
        return out

    def summary(self):
        return dict(method=self.method, duration_s=round(self.duration, 2), waypoints=len(self.waypoints),
                    min_ground_clearance_mm=round(self.min_point_z * 1000, 1),
                    start_ground_clearance_mm=round(self.start_min_z * 1000, 1),
                    planning_s=round(self.planning_s, 2), checked_configs=self.checked)


def _trap_time(d, v, a):
    if d <= 0:
        return 0.0
    if d <= v * v / a:
        return 2 * math.sqrt(d / a)
    return d / v + v / a


def _trap_s(t, T, v, a):
    """Trapezoid (or triangle) from s=0 to 1 with speed v and acceleration a, total time T."""
    vp = min(v, math.sqrt(a))          # triangle peak when 1 < v^2/a
    ta = vp / a
    if t < ta:
        return .5 * a * t * t
    if t > T - ta:
        w = T - t
        return 1 - .5 * a * w * w
    return .5 * a * ta * ta + vp * (t - ta)


class HomePlanner:
    def __init__(self, model=None, margin=0.02, ground_margin=0.03, vmax_deg_s=20.0, amax_deg_s2=40.0,
                 resolution_deg=1.0, guard_height=0.15, seed=1):
        self.model = model or RobotModel()
        self.margin, self.ground_margin, self.guard_height = margin, ground_margin, guard_height
        self.vmax = np.radians(np.broadcast_to(np.asarray(vmax_deg_s, float), (6,)))
        self.amax = np.radians(np.broadcast_to(np.asarray(amax_deg_s2, float), (6,)))
        self.res = math.radians(resolution_deg)
        self.rng = np.random.default_rng(seed)
        self.checked = 0

    # allowed = for every obstacle, depth <= max(0, depth at start) + 1 mm
    def _setup(self, start, gripper):
        self.gripper = gripper
        self.start = np.asarray(start, float)
        s = self.model.violations(self.start[None], gripper, self.margin, self.ground_margin)[0]
        g = self.model.ground_z
        self.start_zmin = g + self.ground_margin - s[0]
        self.floor = min(self.start_zmin, g + self.guard_height)       # lowest point may not go below
        self.ground_shift = self.floor - (g + self.ground_margin)
        s[0] += self.ground_shift
        self.allow = np.maximum(s, 0) + 1e-3
        self.allow[0] = 1e-3
        self.start_viol = s
        lo = np.minimum(self.model.limits[:, 0], self.start)
        hi = np.maximum(self.model.limits[:, 1], self.start)
        self.lo, self.hi = lo, hi

    def ok(self, Q, strict=False):
        """strict: 1 mm tighter than the search, so the dense final check has slack over sampling."""
        Q = np.atleast_2d(Q)
        self.checked += len(Q)
        inside = np.all((Q >= self.lo - 1e-9) & (Q <= self.hi + 1e-9), axis=1)
        v = self.model.violations(Q, self.gripper, self.margin, self.ground_margin)
        v[:, 0] += self.ground_shift
        return inside & np.all(v <= self.allow - (1e-3 if strict else 0.0), axis=1)

    def monotone_ok(self, path, tol=0.005):
        """Once the arm's lowest point has risen it may not sink back (inside the guard band)."""
        dense = []
        for a, b in zip(path[:-1], path[1:]):
            n = max(2, int(math.ceil(np.max(np.abs(b - a)) / math.radians(.5))) + 1)
            dense.append(a + np.linspace(0, 1, n)[:, None] * (b - a))
        Q = np.vstack(dense)
        z = np.concatenate([self.model.world_points(c, self.gripper)[0][..., 2].min(axis=1)
                            for c in np.array_split(Q, max(1, len(Q) // 128))])
        cap = self.model.ground_z + self.guard_height
        return bool(np.all(z >= np.minimum(np.maximum.accumulate(z), cap) - tol))

    def edge_ok(self, a, b, res=None, strict=False):
        res = res or self.res
        n = max(2, int(math.ceil(np.max(np.abs(b - a)) / res)) + 1)
        Q = a + np.linspace(0, 1, n)[:, None] * (b - a)
        for chunk in np.array_split(Q[1:], max(1, (n - 1) // 64 + 1)):
            if not self.ok(chunk, strict).all():
                return False
        return True

    def path_ok(self, path, res=None, strict=False):
        return all(self.edge_ok(a, b, res, strict) for a, b in zip(path[:-1], path[1:]))

    def candidates(self, start, goal):
        """Human-readable two-stage paths, tried before random search."""
        c = []
        lift = start.copy()
        lift[[1, 2]] = goal[[1, 2]]                     # retract shoulder/elbow first
        c.append(('先收大臂小臂，再转底座和手腕', [start, lift, goal]))
        wrist = start.copy()
        wrist[[3, 4, 5]] = goal[[3, 4, 5]]              # fold wrist first
        c.append(('先转手腕，再收臂', [start, wrist, goal]))
        both = start.copy()
        both[[1, 2, 3, 4, 5]] = goal[[1, 2, 3, 4, 5]]
        c.append(('先收臂和手腕，最后转底座', [start, both, goal]))
        mid = start.copy()
        mid[[1, 2]] = goal[[1, 2]]
        mid2 = mid.copy()
        mid2[[3, 4, 5]] = goal[[3, 4, 5]]
        c.append(('收臂 → 转手腕 → 转底座', [start, mid, mid2, goal]))
        return c

    def rrt_connect(self, start, goal, iters=4000, step=math.radians(8), time_limit=20.0):
        t_end = time.monotonic() + time_limit
        Ta, Tb = [start], [goal]
        Pa, Pb = [-1], [-1]
        span = self.hi - self.lo

        def extend(T, P, target):
            d = np.linalg.norm(np.asarray(T) - target, axis=1)
            i = int(np.argmin(d))
            q = T[i]
            delta = target - q
            dist = np.linalg.norm(delta)
            new = target if dist <= step else q + delta * (step / dist)
            if self.edge_ok(q, new):
                T.append(new)
                P.append(i)
                return len(T) - 1, dist <= step
            return None, False

        for it in range(iters):
            if time.monotonic() > t_end:
                return None
            target = (self.lo + self.rng.random(6) * span) if self.rng.random() > .1 else Tb[0]
            ia, _ = extend(Ta, Pa, target)
            if ia is not None:
                # greedy connect of the other tree toward the new node
                while True:
                    ib, reached = extend(Tb, Pb, Ta[ia])
                    if ib is None:
                        break
                    if reached:
                        pa, pb = [], []
                        k = ia
                        while k != -1:
                            pa.append(Ta[k]); k = Pa[k]
                        k = ib
                        while k != -1:
                            pb.append(Tb[k]); k = Pb[k]
                        path = pa[::-1] + pb
                        if not np.allclose(path[0], start):
                            path = path[::-1]
                        return path
            if len(Ta) > len(Tb):
                Ta, Tb, Pa, Pb = Tb, Ta, Pb, Pa
        return None

    def shortcut(self, path, tries=150):
        path = [np.asarray(p, float) for p in path]
        for _ in range(tries):
            if len(path) <= 2:
                break
            i, j = sorted(self.rng.choice(len(path), 2, replace=False))
            if j - i < 2:
                continue
            if self.edge_ok(path[i], path[j]):
                path = path[:i + 1] + path[j:]
        return path

    def plan(self, start, goal=HOME, gripper=0.0):
        t0 = time.monotonic()
        self.checked = 0
        start = np.asarray(start, float)[:6]
        goal = np.asarray(goal, float)[:6]
        self._setup(start, gripper)
        if not self.ok(goal[None])[0]:
            raise PlanError('初始位姿本身在碰撞模型里不安全（检查 URDF/车体位姿）', self)
        options = []
        if self.edge_ok(start, goal) and self.monotone_ok([start, goal]):
            options.append(('直接回零（关节直线）', [start, goal]))
        else:
            for name, path in self.candidates(start, goal):
                if self.path_ok(path) and self.monotone_ok(path):
                    options.append((name, path))
            if not options:
                path = self.rrt_connect(start, goal)
                if path is not None:
                    options.append(('自动搜索路径（RRT）', self.shortcut(path)))
        if not options:
            raise PlanError('找不到无碰撞回零路径：请手动把从臂抬离地面/车体后再开始', self)
        best = None
        for name, path in options:
            if not self.path_ok(path, res=math.radians(.25), strict=True) or not self.monotone_ok(path):
                continue
            p = Plan(path, name, self.model, self.start_viol, gripper, self.vmax, self.amax,
                     time.monotonic() - t0, self.checked)
            if best is None or p.duration < best.duration:
                best = p
        if best is None:
            raise PlanError('路径在精细复检时不通过，未执行', self)
        best.planning_s = time.monotonic() - t0
        best.checked = self.checked
        return best


class PlanError(RuntimeError):
    def __init__(self, message, planner=None):
        super().__init__(message)
        self.planner = planner


# ----------------------------------------------------------------------------- drawing
VIEWS = (('侧视（站在车右侧看，车头朝右）', 0, 2), ('俯视（车头朝右）', 0, 1), ('前视（站在车头前看）', 1, 2))


def scene(model, plan, n_ghost=8):
    """Everything to draw, in vehicle coordinates: obstacles hulls, poses, tool path."""
    t = np.linspace(0, plan.duration, n_ghost + 2)
    Q = plan.sample(t)
    dense = plan.sample(np.linspace(0, plan.duration, 120))
    T = model.link_transforms(dense, plan.gripper)
    tool = T['piperL_gripper_base'][:, :3, :3] @ np.array([0, 0, .14]) + T['piperL_gripper_base'][:, :3, 3]
    return dict(obstacles=[o.outline_points() for o in model.obstacles],
                poses=[pose_bodies(model, q, plan.gripper) for q in Q], tool=tool,
                ground_z=model.ground_z)


def pose_bodies(model, q, gripper):
    T = model.link_transforms(q[None], gripper)
    out = []
    for l in model.point_links:
        M = T[l][0]
        out.append(model.body_pts[l] @ M[:3, :3].T + M[:3, 3])
    joints = [model.arm_base()[:3, 3]] + [T['link%d' % i][0][:3, 3] for i in range(1, 7)]
    g = T['piperL_gripper_base'][0]
    joints.append(g[:3, :3] @ np.array([0, 0, .14]) + g[:3, 3])
    return dict(bodies=out, skeleton=np.array(joints))


def render_png(model, plan, path, size=(1500, 560), title=''):
    """Three orthographic views to a PNG (PIL only)."""
    from PIL import Image, ImageDraw, ImageFont
    sc = scene(model, plan)
    W, H = size
    img = Image.new('RGB', size, 'white')
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc', 18)
    except OSError:
        font = ImageFont.load_default()
    pw = W // 3
    for k, (label, a, b) in enumerate(VIEWS):
        for prim in draw_view(sc, a, b, (k * pw + 10, 60, pw - 20, H - 80)):
            kind, pts, color, width = prim
            pts = [tuple(p) for p in pts]
            if kind == 'poly' and len(pts) >= 3:
                d.polygon(pts, outline=color, fill=None)
            elif kind == 'fill' and len(pts) >= 3:
                d.polygon(pts, fill=color)
            elif len(pts) >= 2:
                d.line(pts, fill=color, width=width)
        d.text((k * pw + 14, 36), label, fill='black', font=font)
    d.text((10, 6), title, fill='black', font=font)
    img.save(path)


def view_transform(sc, a, b, box):
    x0, y0, w, h = box
    allp = np.vstack([np.vstack(p['bodies']) for p in sc['poses']] + sc['obstacles'])
    lo = allp[:, [a, b]].min(0)
    hi = allp[:, [a, b]].max(0)
    if b == 2:
        lo[1] = min(lo[1], sc['ground_z'] - .05)
    span = (hi - lo).max() * 1.08
    s = min(w, h) / span
    cx, cy = (lo + hi) / 2

    def px(p):
        p = np.atleast_2d(p)
        return np.c_[x0 + w / 2 + (p[:, a] - cx) * s, y0 + h / 2 - (p[:, b] - cy) * s]
    return px, (cx, cy, s)


def draw_view(sc, a, b, box):
    """2-D primitives for one view: ('fill'|'poly'|'line', points, color, width)."""
    x0, y0, w, h = box
    px, (cx, cy, s) = view_transform(sc, a, b, box)
    prims = []
    if b == 2:
        gy = y0 + h / 2 - (sc['ground_z'] - cy) * s
        prims.append(('fill', [(x0, gy), (x0 + w, gy), (x0 + w, y0 + h), (x0, y0 + h)], '#e8dcc8', 1))
        prims.append(('line', [(x0, gy), (x0 + w, gy)], '#8b5a2b', 3))
    for o in sc['obstacles']:
        prims.append(('fill', hull2d(px(o)), '#d9d9d9', 1))
    n = len(sc['poses'])
    for i, pose in enumerate(sc['poses']):
        f = i / max(1, n - 1)
        if 0 < i < n - 1:
            col = '#%02x%02x%02x' % (int(150 + 60 * f), int(150 + 60 * f), int(190 + 40 * f))
            prims.append(('line', px(pose['skeleton']), col, 3))
    for i, col in ((0, '#d9480f'), (n - 1, '#2b8a3e')):
        for body in sc['poses'][i]['bodies']:
            prims.append(('poly', hull2d(px(body)), col, 2))
        prims.append(('line', px(sc['poses'][i]['skeleton']), col, 4))
    prims.append(('line', px(sc['tool']), '#1c7ed6', 3))
    return prims


if __name__ == '__main__':
    import argparse
    import json
    ap = argparse.ArgumentParser(description='plan a return-to-home path offline and draw it')
    ap.add_argument('--deg', type=float, nargs=6, required=True, help='start joint angles (deg, firmware)')
    ap.add_argument('--gripper', type=float, default=0.0)
    ap.add_argument('--png', default='home_plan.png')
    a = ap.parse_args()
    t = time.monotonic()
    planner = HomePlanner()
    print('model %.2f s, ground z %.3f m, %d obstacles, %d arm points' %
          (time.monotonic() - t, planner.model.ground_z, len(planner.model.obstacles), sum(planner.model.pt_counts)))
    plan = planner.plan(np.radians(a.deg), gripper=a.gripper)
    print(json.dumps(plan.summary(), ensure_ascii=False))
    for w in plan.waypoints:
        print('   ', np.round(np.degrees(w), 1))
    render_png(planner.model, plan, a.png, title='%s · %.1f s' % (plan.method, plan.duration))
    print('png', a.png)


def dialog_prims(model, plan, size=(1380, 500), n_frames=36):
    """Pre-computed drawing for the Tk confirmation dialog: static layer + animation frames."""
    sc = scene(model, plan, n_ghost=6)
    W, H = size
    pw = W // 3
    static, labels = [], []
    frames = [[] for _ in range(n_frames)]
    poses = [pose_bodies(model, q, plan.gripper) for q in plan.sample(np.linspace(0, plan.duration, n_frames))]
    for k, (label, a, b) in enumerate(VIEWS):
        box = (k * pw + 8, 34, pw - 16, H - 42)
        static += draw_view(sc, a, b, box)
        labels.append((k * pw + 12, 16, label))
        px, _ = view_transform(sc, a, b, box)
        for f, pose in enumerate(poses):
            for body in pose['bodies']:
                frames[f].append(('poly', hull2d(px(body)), '#7048e8', 2))
            frames[f].append(('line', px(pose['skeleton']), '#5f3dc4', 4))

    def flat(prims):
        return [(kind, [float(v) for v in np.asarray(pts).reshape(-1)], color, width)
                for kind, pts, color, width in prims if len(pts) >= 2]
    return dict(size=size, static=flat(static), frames=[flat(f) for f in frames], labels=labels,
                frame_dt=plan.duration / max(1, n_frames - 1))
