"""Return-to-standby planning from ANY follower pose (lying on the ground, reversed in the basket ...).

Separate from home_planner.py (that one is left untouched); reuses its kinematics, Plan timing and
drawing, and replaces the collision model and the search:

Model   : robot_model/x1w_piper_l_delivery_20261217 (X1W + PiPER-L on the wedge, delivery box).
          Every static collision mesh piece that is convex becomes an exact convex polytope
          (face half-spaces), the few non-convex ones a box; URDF boxes / cylinders as they are.
          Arm: surface points of every moving body (links, flange, gripper, wrist camera).
Clear   : per obstacle a penetration depth into the obstacle inflated by `margin`; the ground is
          an obstacle with margin `guard_height` (lowest arm point vs. ground + 15 cm); self
          collision of the wrist/hand against base / link1 / link2.
Rule    : MONOTONE ALLOWANCE.  Along the path, no depth may ever be larger than the smallest
          value it had before (+1 mm).  Things the arm touches at the start (ground, basket wall,
          its own base) may only be moved away from; everything else must stay outside its margin.
          So the arm first gets out of contact and is never pushed deeper into anything.
Search  : straight joint line -> ordered joint-group candidates -> RRT-Connect (start tree keeps
          the allowance per node, goal tree only uses fully clear configurations) -> shortcut;
          the result is re-checked at 0.25 deg before it is accepted.
"""
import heapq
import itertools
import math
import os
import time
from pathlib import Path

import numpy as np

import home_planner as hp
from home_planner import Plan, PlanError, dialog_prims, render_png, tf  # noqa: F401 (re-export)

STANDBY = np.radians([-90.0, 0.0, 0.0, 0.0, 0.0, 0.0])
HOME = STANDBY
MODEL_DIR = Path(__file__).resolve().parent / 'robot_model' / 'x1w_piper_l_delivery_20261217'

# Fixed arm mount that the moving links legitimately touch / sit in.
MOUNT_SKIP = {'link1': ('piperL_base_link', 'piperL_wedge_link', 'arm_support_link'),
              'link2': ('piperL_base_link',)}
DISTAL = ('link4', 'link5', 'link6', 'piperL_flange_link', 'piperL_gripper_base', 'piperL_gripper_link',
          'piperL_gripper_link1', 'piperL_gripper_link2', 'd435i_wrist_mount_link', 'd435i_wrist_link')
PROXIMAL = ('piperL_base_link', 'link1', 'link2')
CONVEX_MAX_TRIS = 4000
MAX_PLANES = 48
CLUSTER = 16
FINE_TOL = 0.003      # final dense check: never more than 3 mm deeper than the shallowest so far
ESCAPE_EXTRA = 0.012     # escape keeps backing out until ~12 mm beyond the margin (if it can)
SLIDE_FLOOR = 0.015   # escape slide prefix only: parts not yet touched may come to >= 5 mm real clearance
SOFT_FLOOR = 0.010    # start already in contact: up to 10 mm into the 20 mm margin band counts as clear
ROADMAP_FILE = 'standby_roadmap.npz'
W_JOINT = np.array([1.5, 1.5, 1.2, .6, .6, .4])   # nearest-neighbour weights: proximal joints move more geometry
SEG_COST = 0.05       # per-waypoint overhead (rad) in roadmap path cost (accel/decel at each corner)


class _Deadline(Exception):
    pass


def seg_cost(a, b):
    return float(np.max(np.abs(b - a), axis=-1)) + SEG_COST


class Roadmap:
    """Precomputed clear-space graph (offline, see build_roadmap) with cost-to-goal from STANDBY.
    Only proposes paths: every edge used is re-checked online (actual gripper, dense model)."""

    _cache = {}

    def __init__(self, path):
        z = np.load(path)
        self.Q = z['Q'].astype(float)
        self.goal = z['goal'].astype(float)
        e = z['edges'].astype(np.int64)
        n = len(self.Q)
        both = np.vstack([e, e[:, ::-1]])
        order = np.lexsort((both[:, 1], both[:, 0]))
        both = both[order]
        self.indptr = np.searchsorted(both[:, 0], np.arange(n + 1))
        self.nbr = both[:, 1]
        self.cost = np.max(np.abs(self.Q[both[:, 1]] - self.Q[both[:, 0]]), axis=1) + SEG_COST
        self.dist, self.parent = z['dist'].astype(float), z['parent'].astype(np.int64)
        self.blocked = set()
        self.meta = str(z['meta']) if 'meta' in z else ''

    @classmethod
    def load(cls, folder):
        path = Path(folder) / ROADMAP_FILE
        try:
            key = (str(path), path.stat().st_mtime)
        except OSError:
            return None
        if key not in cls._cache:
            cls._cache[key] = cls(path)
        rm = cls._cache[key]
        if rm.blocked:                      # edges blocked by an earlier query (other gripper) -> fresh copy
            rm.blocked = set()
            rm.dist, rm.parent = rm.dijkstra()
        return rm

    def dijkstra(self):
        n = len(self.Q)
        dist = np.full(n, np.inf)
        parent = np.full(n, -1, np.int64)
        dist[0] = 0.0
        heap = [(0.0, 0)]
        ip, nb, co, bl = self.indptr, self.nbr, self.cost, self.blocked
        while heap:
            d, u = heapq.heappop(heap)
            if d > dist[u]:
                continue
            for k in range(ip[u], ip[u + 1]):
                v = nb[k]
                if bl and (min(u, v), max(u, v)) in bl:
                    continue
                nd = d + co[k]
                if nd < dist[v]:
                    dist[v] = nd
                    parent[v] = u
                    heapq.heappush(heap, (nd, v))
        return dist, parent

    def block(self, i, j):
        self.blocked.add((min(i, j), max(i, j)))
        self.dist, self.parent = self.dijkstra()

    def route(self, i):
        out = [i]
        while out[-1] != 0:
            out.append(int(self.parent[out[-1]]))
        return out


class ConvexObstacle:
    """Convex polytope {p : N p <= D} in the vehicle frame (outward unit normals)."""
    kind = 'convex'

    def __init__(self, name, link, N, D, verts):
        self.name, self.link = name, link
        self.N, self.D = N, D
        self.verts = verts
        self.center = verts.mean(0)
        self.radius = float(np.linalg.norm(verts - self.center, axis=1).max())

    def depth(self, pts, margin):
        # margin - (largest signed plane distance); outside the polytope by more than margin -> < 0
        if pts.shape[-2] > 32 and len(self.N) > 12:
            near = np.sum((pts - self.center) ** 2, axis=-1) < (self.radius + margin) ** 2
            out = np.full(pts.shape[:-1], -1.0)
            if near.any():
                out[near] = margin - np.max(pts[near] @ self.N.T - self.D, axis=-1)
            return out
        return margin - np.max(pts @ self.N.T - self.D, axis=-1)

    def outline_points(self):
        return self.verts


def convex_planes(tris, tol=1e-3):
    """Face planes of a closed mesh if it is convex (all vertices inside every face plane), else None."""
    v = np.unique(np.round(tris.reshape(-1, 3), 6), axis=0)
    n = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    ar = np.linalg.norm(n, axis=1)
    ok = ar > 1e-10
    n = n[ok] / ar[ok, None]
    d = np.einsum('ij,ij->i', n, tris[ok, 0])
    c = v.mean(0)
    flip = n @ c - d > 0
    n[flip] *= -1
    d[flip] *= -1
    pl = np.unique(np.round(np.c_[n, d], 5), axis=0)
    if len(pl) < 4 or (v @ pl[:, :3].T - pl[:, 3]).max() > tol:
        return None, v
    if len(pl) > MAX_PLANES:
        # k-DOP: well spread face normals (farthest point sampling), supporting planes -> encloses the part
        n = pl[:, :3]
        pick = [int(np.argmax(np.abs(n[:, 2])))]
        dmin = np.full(len(n), np.inf)
        for _ in range(MAX_PLANES - 1):
            dmin = np.minimum(dmin, np.linalg.norm(n - n[pick[-1]], axis=1))
            pick.append(int(np.argmax(dmin)))
        n = n[sorted(set(pick))]
        pl = np.c_[n, (v @ n.T).max(0)]
    return pl, v


class StandbyModel(hp.RobotModel):
    def __init__(self, folder=MODEL_DIR, points_per_link=160, seed=7):
        super().__init__(folder, points_per_link, seed)

    def _build_obstacles(self):
        self.obstacles = []
        self.convex_stats = [0, 0]
        for link, cols in self.links.items():
            if link in self.moving:
                continue
            for k, (kind, attrs, T) in enumerate(cols):
                W = self.static_T[link] @ T
                name = '%s#%d' % (link, k)
                if kind == 'box':
                    self.obstacles.append(hp.Obstacle(name, link, 'box', W, np.array(attrs['size'].split(), float) / 2))
                elif kind == 'cylinder':
                    self.obstacles.append(hp.Obstacle(name, link, 'cyl', W,
                                                      [float(attrs['radius']), float(attrs['length']) / 2]))
                elif kind == 'mesh':
                    tris = self._mesh(attrs)
                    pl = None
                    if len(tris) <= CONVEX_MAX_TRIS:
                        pl, v = convex_planes(tris)
                    if pl is not None:
                        R, t = W[:3, :3], W[:3, 3]
                        N = pl[:, :3] @ R.T
                        D = pl[:, 3] + N @ t
                        self.obstacles.append(ConvexObstacle(name, link, N, D, v @ R.T + t))
                        self.convex_stats[0] += 1
                    else:
                        v = tris.reshape(-1, 3)
                        lo, hi = v.min(0), v.max(0)
                        self.obstacles.append(hp.Obstacle(name, link, 'box', W @ tf((lo + hi) / 2), (hi - lo) / 2))
                        self.convex_stats[1] += 1

    def _build_points(self, n, rng):
        """Surface points per moving body: all meshes of a link sampled together (area weighted),
        URDF boxes / cylinders as surface grids; then grouped in clusters of CLUSTER points."""
        self.body_pts = {}
        for link in self.moving:
            tris, prim = [], []
            for kind, attrs, T in self.links[link]:
                if kind == 'mesh':
                    t = self._mesh(attrs)
                    tris.append(t @ T[:3, :3].T + T[:3, 3])
                elif kind == 'box':
                    prim.append(hp.box_points(np.array(attrs['size'].split(), float)) @ T[:3, :3].T + T[:3, 3])
                elif kind == 'cylinder':
                    r, h = float(attrs['radius']), float(attrs['length'])
                    a = np.linspace(0, 2 * math.pi, 10, endpoint=False)
                    ring = np.c_[np.cos(a) * r, np.sin(a) * r]
                    c = np.vstack([np.c_[ring, np.full(10, z)] for z in (-h / 2, h / 2)] + [[[0, 0, -h / 2], [0, 0, h / 2]]])
                    prim.append(c @ T[:3, :3].T + T[:3, 3])
            pts = []
            if tris:
                big = link in ('link2', 'link3')
                pts.append(hp.surface_points(np.concatenate(tris), n * (2 if big else 1), rng))
            pts += prim
            if pts:
                self.body_pts[link] = np.vstack(pts)
        self.point_links = list(self.body_pts)
        self._cluster()
        self.pt_counts = [len(self.body_pts[l]) for l in self.point_links]

    def _cluster(self):
        """Reorder each link's points into clusters of exactly CLUSTER points (padded by repeats)."""
        self.clusters = {}
        for l in self.point_links:
            p = self.body_pts[l]
            k = max(1, int(math.ceil(len(p) / CLUSTER)))
            seeds = [int(np.argmax(np.linalg.norm(p - p.mean(0), axis=1)))]
            d = np.full(len(p), np.inf)
            for _ in range(k - 1):
                d = np.minimum(d, np.linalg.norm(p - p[seeds[-1]], axis=1))
                seeds.append(int(np.argmax(d)))
            lab = np.argmin(np.linalg.norm(p[:, None] - p[seeds][None], axis=-1), axis=1)
            groups = []
            for c in range(k):
                idx = np.where(lab == c)[0]
                if len(idx) == 0:
                    continue
                for s in range(0, len(idx), CLUSTER):
                    g = idx[s:s + CLUSTER]
                    groups.append(np.resize(g, CLUSTER))
            pts = np.concatenate([p[g] for g in groups])
            cen = pts.reshape(-1, CLUSTER, 3).mean(1)
            rad = np.linalg.norm(pts.reshape(-1, CLUSTER, 3) - cen[:, None], axis=-1).max(1)
            self.body_pts[l] = pts
            self.clusters[l] = (cen, rad)

    def _build_proximal_boxes(self):
        self.prox = {}
        for link in PROXIMAL:
            v = np.vstack([self._mesh(a).reshape(-1, 3) @ T[:3, :3].T + T[:3, 3]
                           for kind, a, T in self.links[link] if kind == 'mesh'])
            lo, hi = v.min(0), v.max(0)
            self.prox[link] = ((lo + hi) / 2, (hi - lo) / 2)

    def _spheres(self):
        if not hasattr(self, '_sph'):
            c = np.array([self.body_pts[l].mean(0) for l in self.point_links])
            r = np.array([np.linalg.norm(self.body_pts[l] - ci, axis=1).max() for l, ci in zip(self.point_links, c)])
            oc = np.array([o.center for o in self.obstacles])
            orad = np.array([o.radius for o in self.obstacles])
            skip = np.array([[o.link in MOUNT_SKIP.get(l, ()) for o in self.obstacles] for l in self.point_links])
            self._sph = c, r, oc, orad, skip
        return self._sph

    def violations(self, Q, gripper=0.0, margin=0.02, ground_margin=0.03):
        """Per configuration: [ground, obstacles..., self...] depths (<= 0 = clear)."""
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
                < (r[:, None] + orad[None] + margin)[None])
        near &= ~skip[None]
        CC = {}
        for li, oi in np.argwhere(near.any(axis=0)):
            l = self.point_links[li]
            ks = np.where(near[:, li, oi])[0]
            o = self.obstacles[oi]
            if l not in CC:
                cen, rad = self.clusters[l]
                CC[l] = (np.einsum('kij,cj->kci', T[l][:, :3, :3], cen) + T[l][:, None, :3, 3], rad,
                         P[l].reshape(K, -1, CLUSTER, 3))
            cw, rad, Pc = CC[l]
            m2 = np.sum((cw[ks] - o.center) ** 2, axis=-1) < (rad + o.radius + margin) ** 2   # (k, C)
            if not m2.any():
                continue
            kk, cc = np.nonzero(m2)
            d = o.depth(Pc[ks[kk], cc], margin).max(axis=1)
            np.maximum.at(out[:, 1 + oi], ks[kk], d)
        distal = np.concatenate([P[l] for l in DISTAL if l in P], axis=1)
        for j, link in enumerate(PROXIMAL):
            cc, h = self.prox[link]
            M = T[link] if link in T else np.broadcast_to(self.static_T[link], (K, 4, 4))
            local = np.einsum('kji,knj->kni', M[:, :3, :3], distal - M[:, None, :3, 3]) - cc
            out[:, 1 + nO + j] = np.min(h + margin - np.abs(local), axis=-1).max(axis=1)
        return out

    def names(self):
        return ['ground'] + [o.name for o in self.obstacles] + ['self:' + l for l in PROXIMAL]


class StandbyPlanner:
    """Same constructor / plan() signature as home_planner.HomePlanner."""

    def __init__(self, model=None, margin=0.02, ground_margin=0.03, vmax_deg_s=20.0, amax_deg_s2=40.0,
                 resolution_deg=1.0, guard_height=0.15, seed=1, time_limit=40.0, tol=0.001):
        self.model = model or StandbyModel()
        self.margin, self.ground_margin, self.guard_height = margin, ground_margin, guard_height
        self.vmax = np.radians(np.broadcast_to(np.asarray(vmax_deg_s, float), (6,)))
        self.amax = np.radians(np.broadcast_to(np.asarray(amax_deg_s2, float), (6,)))
        self.res = math.radians(resolution_deg)
        self.rng = np.random.default_rng(seed)
        self.time_limit = time_limit
        self.tol = tol
        self.fine_model = None          # denser point model for the final check
        self.checked = 0
        self.verify_s = 15.0            # extra time for the final dense checks after the search budget
        self._hard_end = None

    # ------------------------------------------------------------------ evaluation
    def depths(self, Q, fine=False):
        """Depth vectors; ground uses the guard band (ground + guard_height) as its 'surface'."""
        Q = np.atleast_2d(Q)
        self.checked += len(Q)
        if self._hard_end is not None and time.monotonic() > self._hard_end:
            raise _Deadline()
        model = self.fine_model if fine else self.model
        v = model.violations(Q, self.gripper, self.margin, self.guard_height)
        v = np.maximum.reduceat(v, self.group_start, axis=1)      # one value per part (static link)
        inside = np.all((Q >= self.lo - 1e-9) & (Q <= self.hi + 1e-9), axis=1)
        v[~inside] = np.inf
        return v

    def _groups(self):
        names = self.model.names()
        part = [n.split('#')[0] for n in names]
        self.group_start = np.array([i for i in range(len(part)) if i == 0 or part[i] != part[i - 1]])
        self.group_names = [part[i] for i in self.group_start]
        assert len(set(self.group_names)) == len(self.group_names), 'obstacle pieces of a link not contiguous'

    def _setup(self, start, gripper):
        if not hasattr(self, 'group_start'):
            self._groups()
        self.gripper = gripper
        self.start = np.asarray(start, float)
        self.lo = np.minimum(self.model.limits[:, 0], self.start)
        self.hi = np.maximum(self.model.limits[:, 1], self.start)
        self.start_depth = self.depths(self.start[None])[0]
        self._route_ok = {False: set(), True: set()}
        # wedged / lying on something: allow >= 10 mm real clearance on the way out (never deeper than now)
        self.floor = SOFT_FLOOR if np.any(self.start_depth > 0) else 0.0
        self.base_allow = np.full(len(self.start_depth), self.tol)
        self.start_allow = np.maximum(self.start_depth, self.floor) + self.tol
        self.slide_floor = np.full(len(self.start_depth), max(self.floor, SLIDE_FLOOR if self.floor else 0.0))
        self.slide_floor[0] = self.floor                       # ground guard band: never lower than now
        self.start_allow_slide = np.maximum(self.start_depth, self.slide_floor) + self.tol
        if self.fine_model is None:
            self.fine_model = StandbyModel(self.model.folder, points_per_link=400, seed=99)
        self.start_depth_fine = self.depths(self.start[None], fine=True)[0]

    def edge(self, a, b, allow, res=None, tol=None, fine=False, slide=False):
        """Walk a->b; returns the allowance at b, or None if some sample is deeper than allowed.
        slide=True (escape segment only): the allowance is not tightened, i.e. existing contacts
        may not get deeper than at the start but need not shrink monotonically."""
        res = res or self.res
        tol = self.tol if tol is None else tol
        n = max(2, int(math.ceil(np.max(np.abs(b - a)) / res)) + 1)
        Q = a + np.linspace(0, 1, n)[1:, None] * (b - a)
        A = allow
        for chunk in np.array_split(Q, max(1, (len(Q) - 1) // 48 + 1)):
            V = self.depths(chunk, fine)
            if slide:
                if np.any(V > A[None]):
                    return None
                continue
            cap = np.minimum.accumulate(np.maximum(V, self.floor) + tol, axis=0)
            prev = np.minimum(A[None], np.vstack([A[None], cap[:-1]]))
            if np.any(V > prev):
                return None
            A = np.minimum(A, cap[-1])
        return A

    def path(self, waypoints, allow=None, res=None, tol=None, fine=False, slide=0):
        """slide = number of leading edges checked in slide mode (the escape segment)."""
        if allow is None:
            allow = np.maximum(self.start_depth_fine if fine else self.start_depth,
                               self.slide_floor if slide > 0 else self.floor) + (self.tol if tol is None else tol)
        A = allow
        for k, (a, b) in enumerate(zip(waypoints[:-1], waypoints[1:])):
            A = self.edge(a, b, A, res, tol, fine, slide=k < slide)
            if A is None:
                return None
        return A

    # ------------------------------------------------------------------ search
    def candidates(self, start, goal):
        G = {'J1': [0], '大臂小臂': [1, 2], '手腕': [3, 4, 5]}
        orders = [('大臂小臂', '手腕', 'J1'), ('大臂小臂', 'J1', '手腕'), ('手腕', '大臂小臂', 'J1'),
                  ('J1', '大臂小臂', '手腕'), ('手腕', 'J1', '大臂小臂'), ('J1', '手腕', '大臂小臂')]
        names = {'J1': '转底座', '大臂小臂': '收大臂小臂', '手腕': '转手腕'}
        out = []
        for o in orders:
            q, wps = start.copy(), [start]
            for g in o:
                q = q.copy()
                q[G[g]] = goal[G[g]]
                if not np.allclose(q, wps[-1]):
                    wps.append(q)
            out.append((' → '.join(names[g] for g in o), wps))
        # lift first: shoulder up (J2 toward 0) halfway while elbow folds, then the orders above
        for frac in (0.5,):
            q = start.copy()
            q[1] = start[1] + frac * (goal[1] - start[1])
            q[2] = start[2] + frac * (goal[2] - start[2])
            for name, wps in out[:3]:
                out.append(('先抬臂一半 → ' + name, [start, q] + [w for w in wps[1:]]))
        return out

    def _tool_jacobian(self, q, eps=1e-4):
        """6x6 numeric Jacobian of tool_center (linear; angular as rotation vector)."""
        Q = np.vstack([q, q + np.eye(6) * eps])
        T = self.model.link_transforms(Q, self.gripper)['tool_center']
        p0, R0 = T[0, :3, 3], T[0, :3, :3]
        Jm = np.zeros((6, 6))
        for i in range(6):
            Jm[:3, i] = (T[i + 1, :3, 3] - p0) / eps
            dR = T[i + 1, :3, :3] @ R0.T
            Jm[3:, i] = np.array([dR[2, 1] - dR[1, 2], dR[0, 2] - dR[2, 0], dR[1, 0] - dR[0, 1]]) / (2 * eps)
        return Jm, p0

    def escape(self, start, steps=80, h=math.radians(2), dx=0.01, time_limit=None, slide=False):
        """Back out of contact before the search: small steps that lower
        F = summed penetration + 0.05 * (how far the lowest arm point is below the arm base + 5 cm),
        every step inside the monotone rule.  Candidate steps: single joints, the numeric gradient,
        and Cartesian tool moves (up / back toward the arm base / both; orientation held or free).
        Returns the chain [(q, allowance)], first entry = start."""
        wts = np.ones(len(self.start_depth))
        wts[0] = 0.3                                     # ground guard band (15 cm) counts less
        zc = self.model.arm_base()[2, 3] + 0.05
        zg = self.model.ground_z + self.guard_height
        base_xy = self.model.arm_base()[:2, 3]

        def F(V):
            # pen = real penetration, plus a small score for being within ESCAPE_EXTRA of a part
            # (so the chain ends with room to move, not grazing the part it just left)
            V = np.atleast_2d(V)
            pen = (np.clip(V - self.floor, 0, 1.0) * wts).sum(axis=-1)    # within the floor = clear
            gap = np.clip(V[:, 1:] + ESCAPE_EXTRA, 0, 1.0).sum(axis=-1)
            zmin = zg - V[:, 0]
            return pen + 0.3 * gap + 0.05 * np.clip(zc - zmin, 0, None), pen + 0.01 * gap

        lam = 0.02

        def moves(q):
            dirs = [d for d in np.vstack([np.eye(6), -np.eye(6)]) * h]
            Vd = self.depths(q + np.vstack(dirs))
            Fd = F(Vd)[0]
            g = (Fd[:6] - Fd[6:]) / (2 * h)
            if np.all(np.isfinite(g)) and np.linalg.norm(g) > 1e-9:
                dirs.append(-g / np.linalg.norm(g) * h)
            Jm, p = self._tool_jacobian(q)
            back = np.r_[base_xy - p[:2], 0.0]
            back = back / (np.linalg.norm(back) + 1e-9)
            up = np.array([0, 0, 1.0])
            cart = [up, back, (up + back) / math.sqrt(2)]
            for ax in (np.array([1.0, 0, 0]), np.array([0, 1.0, 0])):
                cart += [ax, -ax, (up + ax) / math.sqrt(2), (up - ax) / math.sqrt(2)]
            cart.append(-up)
            for d in cart:
                for Jx, tgt in ((Jm, np.r_[d * dx, 0, 0, 0]), (Jm[:3], d * dx)):
                    dq = Jx.T @ np.linalg.solve(Jx @ Jx.T + lam ** 2 * np.eye(len(tgt)), tgt)
                    mx = np.max(np.abs(dq))
                    if mx > 1e-6:
                        dirs.append(dq * min(1.0, math.radians(4) / mx))
            return np.clip(q + np.vstack(dirs + [d * .5 for d in dirs[:13]]), self.lo, self.hi)

        # Best-first search (not greedy): a node's edge from its parent is checked when it is
        # popped, plateau moves are allowed, visited cells (1.5 deg grid) are skipped.
        cell = math.radians(1.5)
        f0, p0 = F(self.start_depth)
        nodes = [(start, self.start_allow_slide if slide else self.start_allow, -1, float(p0[0]))]    # verified: q, A, parent, pen
        heap = []
        seen = {tuple(np.round(start / cell).astype(int))}
        best, stale = 0, 0
        expand = [0]
        t_end = time.monotonic() + (time_limit if time_limit else 1e9)
        tick = itertools.count()
        while expand and len(nodes) < steps * 4 and time.monotonic() < t_end:
            for k in expand:
                q, A = nodes[k][0], nodes[k][1]
                C = moves(q)
                Vc = self.depths(C)
                fc, pc = F(Vc)
                ok = np.where(np.all(Vc <= A[None] + 1e-9, axis=1))[0]
                for i in ok:
                    key = tuple(np.round(C[i] / cell).astype(int))
                    if key in seen:
                        continue
                    seen.add(key)
                    heapq.heappush(heap, (float(fc[i]), next(tick), C[i], k, float(pc[i])))
            expand = []
            while heap:
                fq, _, q, k, pq = heapq.heappop(heap)
                An = self.edge(nodes[k][0], q, nodes[k][1], res=math.radians(.5), slide=slide)
                if An is None:
                    continue
                nodes.append((q, An, k, pq))
                stale += 1
                if pq < nodes[best][3] - 1e-7:
                    best, stale = len(nodes) - 1, 0
                expand = [len(nodes) - 1]
                break
            if nodes[best][3] <= 0:
                break
            if nodes[best][3] < 0.01 * ESCAPE_EXTRA and stale > 40:    # clear; extra room not improving
                break
        self.escape_nodes = [(n[0], n[1], n[2]) for n in nodes]
        self.escape_slide = slide
        chain, k = [], best
        while k >= 0:
            chain.append((nodes[k][0], nodes[k][1]))
            k = nodes[k][2]
        return chain[::-1]

    def check_route(self, rm, route):
        """Online re-check of roadmap edges (actual gripper; sparse then dense). Returns bad edge or None."""
        for fine in (False, True):
            for u, v in zip(route[:-1], route[1:]):
                key = (min(u, v), max(u, v))
                if key in self._route_ok[fine]:
                    continue
                if fine:
                    ok = self.edge(rm.Q[u], rm.Q[v], self.base_allow + FINE_TOL - self.tol,
                                   res=math.radians(.25), tol=FINE_TOL, fine=True) is not None
                else:
                    ok = self.edge(rm.Q[u], rm.Q[v], self.base_allow, res=math.radians(.5)) is not None
                if not ok:
                    return (u, v)
                self._route_ok[fine].add(key)
        return None

    def rrt_connect(self, start, goal, t_end, step=math.radians(10), seeds=None, roadmap=None):
        """RRT-Connect. Start tree carries monotone allowances (seeded with the verified escape tree);
        goal tree is fully clear and, with a roadmap, starts as every roadmap node (joining one of
        them appends its precomputed route to standby)."""
        Ta, Aa, Pa = [start], [self.start_allow], [-1]
        n_seed = len(seeds or [[0]])
        slide = bool(seeds) and getattr(self, 'escape_slide', False)
        for q, A, k in (seeds or [])[1:]:                       # verified escape tree (node 0 = start)
            Ta.append(q); Aa.append(A); Pa.append(k)
        rm = roadmap
        if rm is not None:
            base = np.where(np.isfinite(rm.dist))[0]
            Tb = np.empty((len(base) + 4096, 6)); Tb[:len(base)] = rm.Q[base]
            Pb = [-1] * len(base)
            Rb = list(base)                                     # roadmap index of each root (-1 = grown)
        else:
            Tb = np.empty((4096, 6)); Tb[0] = goal
            Pb, Rb = [-1], [-1]
        nb = [len(Pb)]
        span = self.hi - self.lo
        w = W_JOINT

        def nearest_a(q):
            return int(np.argmin(np.linalg.norm((np.asarray(Ta) - q) * w, axis=1)))

        def nearest_b(q):
            return int(np.argmin(np.linalg.norm((Tb[:nb[0]] - q) * w, axis=1)))

        def steer(q, target):
            delta = target - q
            dist = np.linalg.norm(delta)
            return (target, True) if dist <= step else (q + delta * (step / dist), False)

        def ext_a(target):
            i = nearest_a(target)
            new, reached = steer(Ta[i], target)
            A = self.edge(Ta[i], new, Aa[i])
            if A is None:
                return None, False
            Ta.append(new); Aa.append(A); Pa.append(i)
            return len(Ta) - 1, reached

        def ext_b(target):
            nonlocal Tb
            i = nearest_b(target)
            new, reached = steer(Tb[i], target)
            if self.edge(Tb[i], new, self.base_allow) is None:  # clear in both directions
                return None, False
            if nb[0] == len(Tb):
                Tb = np.vstack([Tb, np.empty((4096, 6))])
            Tb[nb[0]] = new; Pb.append(i); Rb.append(-1); nb[0] += 1
            return nb[0] - 1, reached

        def join(ia, ib):
            pa, pb = [], []
            k = ia
            n_esc = 0
            while k != -1:
                pa.append(Ta[k]); n_esc += k < n_seed; k = Pa[k]
            k = ib
            while Pb[k] != -1:
                pb.append(Tb[k].copy()); k = Pb[k]
            pb.append(Tb[k].copy())
            if rm is not None:
                r = int(Rb[k])
                if not np.isfinite(rm.dist[r]):
                    return None
                route = rm.route(r)
                bad = self.check_route(rm, route)
                if bad is not None:
                    self._dbg('rrt: roadmap edge %s blocked' % (bad,))
                    rm.block(*bad)
                    return None
                pb += [rm.Q[x] for x in route[1:]]
                pb[-1] = goal.copy()
            out = []
            for q in pa[::-1] + pb:
                if not out or not np.allclose(out[-1], q):
                    out.append(np.asarray(q, float))
            return out, (n_esc - 1 if slide else 0)

        grow_a = True
        while time.monotonic() < t_end:
            target = goal if self.rng.random() < .05 else self.lo + self.rng.random(6) * span
            if grow_a:
                ia, _ = ext_a(target)
                if ia is not None:
                    while True:                                    # goal tree greedily toward it
                        ib, reached = ext_b(Ta[ia])
                        if ib is None:
                            break
                        if reached:
                            r = join(ia, ib)
                            if r is not None:
                                return r
                            break
            else:
                ib, _ = ext_b(target)
                if ib is not None:
                    while True:                                    # start tree greedily toward it
                        ia, reached = ext_a(Tb[ib])
                        if ia is None:
                            break
                        if reached:
                            r = join(ia, ib)
                            if r is not None:
                                return r
                            break
            grow_a = (not grow_a) if rm is not None else len(Ta) <= nb[0]
        return None

    def _attachments(self, chain):
        """Start-side configurations already verified: (q, allowance, path from start, slide edges)."""
        if not chain or len(chain) < 2:
            return [(self.start, self.start_allow, [self.start], 0)]
        nodes = self.escape_nodes
        slide = getattr(self, 'escape_slide', False)
        V = self.depths(np.array([n[0] for n in nodes]))
        F = np.clip(V, 0, 1).sum(axis=1) + 0.01 * np.clip(V[:, 1:] + ESCAPE_EXTRA, 0, 1).sum(axis=1)
        end = min(range(len(nodes)), key=lambda i: (F[i], -i))
        pick = [end] + [int(i) for i in np.argsort(F, kind='stable')[:8] if i != end] + [0]
        out = []
        for i in dict.fromkeys(pick):
            seq, k = [], i
            while k >= 0:
                seq.append(nodes[k][0]); k = nodes[k][2]
            seq = seq[::-1]
            out.append((nodes[i][0], nodes[i][1], seq, (len(seq) - 1) if slide else 0))
        return out

    def roadmap_path(self, chain, goal, t_end, fine):
        """Escape end (or start) -> nearest roadmap node -> precomputed clear route to standby.
        Returns (name, path, slide) or None. Roadmap edges failing the online check get blocked."""
        rm = Roadmap.load(self.model.folder)
        if rm is None or not np.allclose(rm.goal, goal, atol=1e-6):
            return None
        att = self._attachments(chain)
        for _round in range(12):
            if time.monotonic() > t_end:
                return None
            ok = np.isfinite(rm.dist)
            idx = np.where(ok)[0]
            tries = []
            for a, (q, A, seq, ns) in enumerate(att):
                d = np.linalg.norm((rm.Q[idx] - q) * W_JOINT, axis=1)
                near = idx[np.argsort(d)[:40]]
                for j in near:
                    tries.append((seg_cost(q, rm.Q[j]) + rm.dist[j], a, int(j)))
            tries.sort()
            hit = None
            for _, a, j in tries[:120]:
                if time.monotonic() > t_end:
                    return None
                q, A, seq, ns = att[a]
                An = self.edge(q, rm.Q[j], A, res=math.radians(.5))
                if An is not None:
                    hit = (a, j, An)
                    break
            if hit is None:
                self._dbg('roadmap: no attachable node')
                return None
            a, j, An = hit
            q, A, seq, ns = att[a]
            route = rm.route(j)
            bad = self.check_route(rm, route)
            if bad is not None:
                self._dbg('roadmap: block edge %s' % (bad,))
                rm.block(*bad)
                continue
            path = list(seq) + [rm.Q[k] for k in route]
            path[-1] = goal.copy()
            raw = path
            p, ps = self.shortcut(path, t_end=t_end, slide=ns)
            for cand, cs in ((p, ps), (raw, ns)):
                if self.path(cand, slide=cs, **fine) is not None:
                    self._dbg('roadmap: %d wps (raw %d), slide %d' % (len(cand), len(raw), cs))
                    return ('经预计算路网绕出', cand, cs)
            self._dbg('roadmap: fine check failed on attach/escape part')
            att.pop(a)
            if not att:
                return None
        return None

    def shortcut(self, path, tries=200, t_end=None, slide=0):
        """Returns (path, slide). The slide prefix and the monotone tail are shortened separately
        (in slide mode the allowance at the prefix end is still the start allowance)."""
        path = [np.asarray(p, float) for p in path]
        if slide > 0:
            pre = self.shortcut(path[:slide + 1], tries // 2, t_end, slide=-1)[0]
            tail = self.shortcut(path[slide:], tries // 2, t_end)[0]
            return pre + tail[1:], len(pre) - 1
        for _ in range(tries):
            if len(path) <= 2 or (t_end and time.monotonic() > t_end):
                break
            i, j = sorted(self.rng.choice(len(path), 2, replace=False))
            if j - i < 2:
                continue
            new = path[:i + 1] + path[j:]
            if self.path(new, slide=len(new) if slide < 0 else 0) is not None:
                path = new
        return path, 0

    def plan(self, start, goal=STANDBY, gripper=0.0):
        """Hard wall-clock bound: time_limit for the search + verify_s for the final dense checks."""
        t0 = time.monotonic()
        self._hard_end = t0 + self.time_limit + self.verify_s
        try:
            return self._plan(start, goal, gripper, t0)
        except _Deadline:
            raise PlanError('回零路径规划超过 %.0f 秒仍未找到并复核完路径，已取消（机械臂未动）'
                            % (self.time_limit + self.verify_s), self) from None
        finally:
            self._hard_end = None

    def _plan(self, start, goal, gripper, t0):
        t_end = t0 + self.time_limit
        self.checked = 0
        start = np.asarray(start, float)[:6]
        goal = np.asarray(goal, float)[:6]
        self._setup(start, gripper)
        gd = self.depths(goal[None])[0]
        if np.any(gd > self.tol):
            names = self.group_names
            raise PlanError('待机位姿本身在碰撞模型里不安全：%s' % names[int(np.argmax(gd))], self)
        found = []
        fine = dict(res=math.radians(.25), tol=FINE_TOL, fine=True)
        if self.path([start, goal]) is not None:
            found.append(('直接回待机（关节直线）', [start, goal], 0))
        else:
            for name, wps in self.candidates(start, goal):
                if time.monotonic() > t_end:
                    break
                if self.path(wps, res=math.radians(.5)) is not None:
                    found.append((name, wps, 0))
            chain = None
            if not found and np.any(self.start_depth > 0):
                # 1) contacts only ever shrink; 2) if wedged: slide along them, never deeper
                t_esc = time.monotonic() + 0.35 * (t_end - time.monotonic())
                prev = None
                for slide in (False, True):
                    rest = t_esc - time.monotonic()
                    lim = min(8.0, rest / 2) if not slide else max(4.0, rest)
                    chain = self.escape(start, time_limit=lim, slide=slide)
                    qe, Ae = chain[-1]
                    left = np.clip(self.depths(qe[None])[0] - self.floor, 0, 1).sum()
                    if left <= self.tol:
                        break
                    if prev is not None and prev[0] < left:          # sliding did not help: keep the first
                        left, chain, self.escape_nodes, self.escape_slide = prev
                        slide, (qe, Ae) = False, chain[-1]
                    prev = (left, chain, self.escape_nodes, self.escape_slide)
                self._dbg('escape slide=%s steps=%d end=%s' % (slide, len(chain) - 1, self.contacts(self.depths(qe[None])[0])[:3]))
                if len(chain) > 1:
                    esc = [c[0] for c in chain]
                    ns = len(esc) - 1 if slide else 0
                    tail = [('', [qe, goal])] + self.candidates(qe, goal)
                    for name, wps in tail:
                        if self.path(wps, allow=Ae, res=math.radians(.5)) is not None:
                            p, ps = self.shortcut(esc + wps[1:], tries=60, slide=ns)
                            self._dbg('tail %r ok, fine=%s' % (name, self.path(p, slide=ps, **fine) is not None))
                            if self.path(p, slide=ps, **fine) is not None:
                                found.append(('先脱离接触，再' + (name or '直线回待机'), p, ps))
                                break
            rm = None
            if not found:
                rm = Roadmap.load(self.model.folder)
                if rm is not None and not np.allclose(rm.goal, goal, atol=1e-6):
                    rm = None
                r = self.roadmap_path(chain, goal, min(t_end, time.monotonic() + 4), fine) if rm else None
                if r is not None:
                    found.append(r)
            while not found and time.monotonic() < t_end:
                r = self.rrt_connect(start, goal, t_end, seeds=self.escape_nodes if chain else None, roadmap=rm)
                if r is None:
                    break
                p, ps = self.shortcut(r[0], t_end=t_end, slide=r[1])
                self._dbg('rrt path %d wps slide %d fine=%s' % (len(p), ps, self.path(p, slide=ps, **fine) is not None))
                if self.path(p, slide=ps, **fine) is not None:
                    found.append(('自动搜索绕障路径', p, ps))
        if not found:
            raise PlanError('找不到不碰撞的回待机路径：请手动把从臂抬离地面/车体后再试', self)
        best = None
        for name, wps, ps in found:
            try:
                if self.path(wps, slide=ps, **fine) is None:
                    continue
            except _Deadline:
                if best is None:
                    raise
                break
            p = Plan(wps, name, self.model, self.start_depth, gripper, self.vmax, self.amax,
                     time.monotonic() - t0, self.checked)
            p.slide_edges = ps
            if best is None or p.duration < best.duration:
                best = p
        if best is None:
            raise PlanError('路径在精细复检时不通过，未执行', self)
        best.planning_s = time.monotonic() - t0
        best.checked = self.checked
        best.start_contacts = self.contacts(self.start_depth)
        return best

    def _dbg(self, msg):
        if os.environ.get('STANDBY_DEBUG'):
            print('[standby]', msg, flush=True)

    def contacts(self, depth):
        names = self.group_names
        idx = np.where(depth > 0)[0]
        return sorted(((names[i], round(float(depth[i]) * 1000, 1)) for i in idx), key=lambda x: -x[1])


# control.py compatibility: same name as the old class
HomePlanner = StandbyPlanner


# ---------------------------------------------------------------------- offline roadmap build
_B = {}


def _b_free(Q):
    pl = _B['pl']
    ok = np.ones(len(Q), bool)
    for g in (0.0, 0.1):
        pl.gripper = g
        ok &= np.all(pl.depths(Q) <= 0, axis=1)
    return ok


def _b_sample(args):
    seed, n_uni, n_gauss = args
    pl = _B['pl']
    R = np.random.default_rng(seed)
    out = []
    got = 0
    while got < n_uni:
        Q = pl.lo + R.random((1000, 6)) * (pl.hi - pl.lo)
        Q = Q[_b_free(Q)][:n_uni - got]
        out.append(Q); got += len(Q)
    got = 0
    sig = math.radians(6)
    while got < n_gauss:                          # Gaussian sampler: free points next to blocked ones
        Q1 = pl.lo + R.random((1000, 6)) * (pl.hi - pl.lo)
        Q2 = np.clip(Q1 + R.normal(0, sig, Q1.shape), pl.lo, pl.hi)
        f1, f2 = _b_free(Q1), _b_free(Q2)
        Q = np.vstack([Q2[f2 & ~f1], Q1[f1 & ~f2]])[:n_gauss - got]
        out.append(Q); got += len(Q)
    return np.vstack(out)


def _b_knn(args):
    lo, hi, k = args
    Q = _B['Q']
    res = []
    for i in range(lo, hi):
        d = np.linalg.norm((Q - Q[i]) * W_JOINT, axis=1)
        d[i] = np.inf
        res.append(np.argpartition(d, k)[:k])
    return np.array(res)


def _b_edges(E):
    pl, Q, res = _B['pl'], _B['Q'], _B['res']
    ok = np.zeros(len(E), bool)
    for n, (i, j) in enumerate(E):
        good = True
        for g in _B['grippers']:
            pl.gripper = g
            if pl.edge(Q[i], Q[j], pl.base_allow, res=res) is None:
                good = False
                break
        ok[n] = good
    return ok


def build_roadmap(folder=MODEL_DIR, n_uniform=20000, n_gauss=20000, k=10, procs=8, res_deg=1.5,
                  margin=0.02, guard_height=0.15, grippers=(0.1,), out=None, log=print):
    """Offline: sample clear configurations (both gripper extremes), connect k nearest, keep the
    component of STANDBY, store cost-to-goal. Heavy (minutes on many cores); run once per model."""
    import json
    import multiprocessing as mp
    t0 = time.monotonic()
    pl = StandbyPlanner(StandbyModel(folder), margin=margin, guard_height=guard_height)
    pl._setup(STANDBY, 0.0)
    pl.lo, pl.hi = pl.model.limits[:, 0].copy(), pl.model.limits[:, 1].copy()
    _B.update(pl=pl, res=math.radians(res_deg), grippers=grippers)
    ctx = mp.get_context('fork')
    per = [(1000 + s, n_uniform // procs, n_gauss // procs) for s in range(procs)]
    with ctx.Pool(procs) as pool:
        Q = np.vstack([STANDBY[None]] + pool.map(_b_sample, per))
    log('nodes %d (%.0f s)' % (len(Q), time.monotonic() - t0))
    _B['Q'] = Q
    step = max(1, len(Q) // (procs * 8))
    with ctx.Pool(procs) as pool:
        nn = np.vstack(pool.map(_b_knn, [(a, min(a + step, len(Q)), k) for a in range(0, len(Q), step)]))
    # standby gets more neighbours so the goal is well connected
    d0 = np.linalg.norm((Q - Q[0]) * W_JOINT, axis=1); d0[0] = np.inf
    E = {(min(i, int(j)), max(i, int(j))) for i in range(len(Q)) for j in nn[i]}
    E |= {(0, int(j)) for j in np.argsort(d0)[:60]}
    E = np.array(sorted(E))
    log('edges to check %d (%.0f s)' % (len(E), time.monotonic() - t0))
    with ctx.Pool(procs) as pool:
        ok = np.concatenate(pool.map(_b_edges, np.array_split(E, procs * 40)))
    E = E[ok]
    log('clear edges %d (%.0f s)' % (len(E), time.monotonic() - t0))
    tmp = Roadmap.__new__(Roadmap)
    tmp.Q, tmp.blocked = Q, set()
    both = np.vstack([E, E[:, ::-1]])
    both = both[np.lexsort((both[:, 1], both[:, 0]))]
    tmp.indptr = np.searchsorted(both[:, 0], np.arange(len(Q) + 1))
    tmp.nbr = both[:, 1]
    tmp.cost = np.max(np.abs(Q[both[:, 1]] - Q[both[:, 0]]), axis=1) + SEG_COST
    dist, parent = tmp.dijkstra()
    keep = np.isfinite(dist)
    remap = -np.ones(len(Q), np.int64)
    remap[keep] = np.arange(keep.sum())
    E2 = remap[E]
    E2 = E2[np.all(E2 >= 0, axis=1)]
    par2 = np.where(parent[keep] >= 0, remap[np.maximum(parent[keep], 0)], -1)
    meta = dict(margin=margin, guard_height=guard_height, res_deg=res_deg, k=k, grippers=list(grippers), n_uniform=n_uniform,
                n_gauss=n_gauss, nodes=int(keep.sum()), edges=int(len(E2)), built=time.strftime('%Y-%m-%d %H:%M:%S'))
    out = out or str(Path(folder) / ROADMAP_FILE)
    np.savez_compressed(out, Q=Q[keep].astype(np.float32), edges=E2.astype(np.int32), goal=STANDBY,
                        dist=dist[keep].astype(np.float32), parent=par2.astype(np.int32), meta=json.dumps(meta))
    log('goal component %d / %d nodes, %d edges -> %s (%.0f s)' % (keep.sum(), len(Q), len(E2), out,
                                                                   time.monotonic() - t0))
    return out


if __name__ == '__main__':
    import argparse
    import json
    ap = argparse.ArgumentParser(description='plan a return-to-standby path offline and draw it (no motion)')
    ap.add_argument('--deg', type=float, nargs=6, help='start joint angles (deg, firmware)')
    ap.add_argument('--build-roadmap', action='store_true', help='offline: (re)build %s in the model dir' % ROADMAP_FILE)
    ap.add_argument('--procs', type=int, default=8)
    ap.add_argument('--nodes', type=int, default=40000, help='roadmap nodes (half uniform, half near obstacles)')
    ap.add_argument('--gripper', type=float, default=0.0)
    ap.add_argument('--model', default=str(MODEL_DIR))
    ap.add_argument('--png', default='standby_plan.png')
    a = ap.parse_args()
    if a.build_roadmap:
        build_roadmap(a.model, n_uniform=a.nodes // 2, n_gauss=a.nodes // 2, procs=a.procs)
        raise SystemExit(0)
    if a.deg is None:
        ap.error('--deg is required')
    t = time.monotonic()
    planner = StandbyPlanner(StandbyModel(a.model))
    m = planner.model
    print('model %.2f s, ground z %.3f m, %d obstacles (%d convex, %d box-approx), %d arm points' %
          (time.monotonic() - t, m.ground_z, len(m.obstacles), *m.convex_stats, sum(m.pt_counts)))
    plan = planner.plan(np.radians(a.deg), gripper=a.gripper)
    print(json.dumps(plan.summary(), ensure_ascii=False))
    print('start contacts', plan.start_contacts[:6])
    for w in plan.waypoints:
        print('   ', np.round(np.degrees(w), 1))
    render_png(m, plan, a.png, title='%s · %.1f s' % (plan.method, plan.duration))
    print('png', a.png)
