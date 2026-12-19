"""Drive to a place without hitting anything: A* on the map (rover/mapping.py), then steer along the way.

Both ways of steering have the same two calls, so ml/nav can compare them on the same layouts:
    nav.observe(pose, sonar_cm, now)                  every control tick
    v, w = nav.steer(pose, goal, sonar_cm, now)       cm/s forward, rad/s left
rover/safety.py still checks every command after this.
"""

import heapq
import math
from pathlib import Path

import numpy as np

from rover.config import RoverConfig
from rover.mapping import CELL_CM, SIZE, Grid
from rover.pose import wrap

STEP = 2  # plan on 10 cm cells
NEIGHBOURS = [(a, b, math.hypot(a, b)) for a in (-1, 0, 1) for b in (-1, 0, 1) if a or b]


def find_path(grid: Grid, start, goal, radius_cm: float) -> list[tuple[float, float]]:
    """Points (cm) from start to goal, or to the reachable place nearest to it."""
    room = grid.clearance()
    n = SIZE // STEP
    room = room.reshape(n, STEP, n, STEP).min(axis=(1, 3))

    def cell(x, y):
        i, j = grid.cell(x, y)
        return min(n - 1, max(0, i // STEP)), min(n - 1, max(0, j // STEP))

    def centre(c):
        return tuple(((k + 0.5) * STEP - SIZE / 2) * CELL_CM for k in c)

    a, b = cell(*start), cell(*goal)
    margin = int(150 / (STEP * CELL_CM))
    lo = [max(0, min(a[k], b[k]) - margin) for k in (0, 1)]
    hi = [min(n - 1, max(a[k], b[k]) + margin) for k in (0, 1)]

    def guess(c):
        return math.hypot(c[0] - b[0], c[1] - b[1])

    best, cost, came, heap, done = a, {a: 0.0}, {}, [(guess(a), a)], set()
    while heap:
        _, c = heapq.heappop(heap)
        if c in done:
            continue
        done.add(c)
        if guess(c) < guess(best):
            best = c
        if c == b:
            break
        for di, dj, step in NEIGHBOURS:
            m = (c[0] + di, c[1] + dj)
            if not (lo[0] <= m[0] <= hi[0] and lo[1] <= m[1] <= hi[1]) or m in done:
                continue
            r = room[m]
            if r < radius_cm:
                # too narrow; only allowed to get OUT of such a place the rover already stands in
                if r <= room[c] or room[c] >= radius_cm:
                    continue
                step *= 8
            elif r < radius_cm + 20:
                step *= 1 + 2 * (radius_cm + 20 - r) / 20
            new = cost[c] + step
            if new < cost.get(m, 1e9):
                cost[m], came[m] = new, c
                heapq.heappush(heap, (new + guess(m), m))
    path = [best]
    while path[-1] in came:
        path.append(came[path[-1]])
    points = [centre(c) for c in reversed(path)][1:]
    if best == b:
        points = points[:-1] + [tuple(goal)]
    return points


class PlannerNavigator:
    name = "planner"
    LOOK_CM = 42.0

    def __init__(self, cfg: RoverConfig, grid: Grid | None = None, speed: float = 18.0):
        self.cfg, self.speed = cfg, speed
        self.grid = grid or Grid(cfg.size_cm / 2 - 3)
        self.radius = cfg.size_cm / 2 + 4
        self.path: list[tuple[float, float]] = []
        self.reset()

    def reset(self) -> None:
        self.path, self._goal, self._planned = [], None, -1e9
        self._from, self._stuck_since, self._back_until, self._turn = None, None, -1e9, 0.0
        self._peek: tuple[float, float] | None = None  # (heading to look at, when to give up)
        self._peeked = -1e9

    def observe(self, pose, sonar_cm, now: float) -> None:
        self.grid.sonar(pose, sonar_cm, now)

    def steer(self, pose, goal, sonar_cm, now: float) -> tuple[float, float]:
        x, y, heading = pose
        left = math.hypot(goal[0] - x, goal[1] - y)
        if left < 6:
            return 0.0, 0.0
        if self._stuck(pose, now):
            return -0.5 * self.speed, self._turn
        moved = self._goal is None or math.hypot(goal[0] - self._goal[0], goal[1] - self._goal[1]) > 15
        if moved or now - self._planned > 0.6:
            self.path = find_path(self.grid, (x, y), goal, self.radius)
            self._goal, self._planned = goal, now
        while len(self.path) > 1 and math.hypot(self.path[0][0] - x, self.path[0][1] - y) < 12:
            self.path.pop(0)
        if not self.path:
            return 0.0, 0.8  # nowhere to go as far as it knows: look around
        ahead = self.path[0]
        for p in self.path:
            if math.hypot(p[0] - x, p[1] - y) > 30:
                break
            ahead = p
        way = math.atan2(ahead[1] - y, ahead[0] - x)
        error = wrap(way - heading)
        # the ultrasonic's beam is narrower than the body: look at the corners before driving there
        if self._peek:
            turn = wrap(self._peek[0] - heading)
            if abs(turn) > 0.08 and now < self._peek[1]:
                return 0.0, math.copysign(max(0.5, min(1.4, 4 * abs(turn))), turn)
            self._peek = None
        if abs(error) < 0.25 and now > self._peeked + 1.2:
            unseen = self.grid.unseen_ahead((x, y, way), self.LOOK_CM, self.radius - 1)
            if unseen:
                self._peek, self._peeked = (way + math.copysign(0.38, unseen), now + 1.0), now
                return 0.0, math.copysign(1.0, unseen)
        w = max(-1.5, min(1.5, 2.5 * error))
        if abs(error) > 0.6:
            return 0.0, w
        v = self.speed * (1 - abs(error)) * min(1.0, max(0.35, left / 30))
        if sonar_cm is not None and sonar_cm < self.cfg.stop_distance_cm + 25:
            v *= max(0.0, (sonar_cm - self.cfg.stop_distance_cm) / 25)
            if v < 1:
                return 0.0, math.copysign(1.0, w or 1.0)
        return v, w

    def _stuck(self, pose, now: float) -> bool:
        if now < self._back_until:
            return True
        if self._from is None or math.hypot(pose[0] - self._from[0], pose[1] - self._from[1]) > 8:
            self._from, self._stuck_since = pose, now
        elif now - self._stuck_since > 7:
            self._from, self._back_until = None, now + 1.2
            self._turn = -0.6 if self._turn > 0 else 0.6
            return True
        return False


# ---------- the policy learned in simulation (ml/nav) ----------
SECTORS = 16
MEMORY = 160  # last ultrasonic readings it remembers, one every 0.2 s
LOOK_CM = 60.0  # no echo: free at least this far
FAR_CM = 150.0
GOAL_CM = 300.0
MAX_V, MAX_W = 18.0, 1.5
OBS = 2 * SECTORS + 1 + 4 + 2


def policy_input(pose, goal, sonar_cm, points, solid, ages, last):
    """What the policy sees: in 16 directions the nearest remembered echo and how lately it looked there; the
    sonar now, the goal, its last command. `points`: (N, 2) in cm where each reading ended, `solid`: it was an
    echo, `ages`: seconds. ml/nav/env.py computes the same in batches."""
    x, y, heading = pose
    near, looked = np.full(SECTORS, FAR_CM, np.float32), np.zeros(SECTORS, np.float32)
    if len(points):
        d = points - np.array([x, y], np.float32)
        dist = np.hypot(d[:, 0], d[:, 1])
        turn = (np.arctan2(d[:, 1], d[:, 0]) - heading) / (2 * math.pi)
        sector = np.floor(turn * SECTORS + 0.5).astype(int) % SECTORS
        np.minimum.at(near, sector, np.where(solid & (ages < 30), dist, FAR_CM))
        np.maximum.at(looked, sector, np.where(dist > 15, np.exp(-ages / 10), 0))
    gx, gy = goal[0] - x, goal[1] - y
    a, r = math.atan2(gy, gx) - heading, math.hypot(gx, gy)
    s = FAR_CM if sonar_cm is None else min(sonar_cm, FAR_CM)
    return np.concatenate(
        [
            near / FAR_CM,
            looked,
            [s / FAR_CM, math.cos(a), math.sin(a), min(r, GOAL_CM) / GOAL_CM, min(r, 50) / 50, *last],
        ]
    ).astype(np.float32)


class PolicyNavigator:
    name = "learned"
    FILE = Path(__file__).resolve().parent / "nav_policy.npz"

    def __init__(self, cfg: RoverConfig, file: Path | None = None):
        self.cfg = cfg
        data = np.load(file or self.FILE)
        self.layers = [(data[f"w{i}"], data[f"b{i}"]) for i in range(len(data.files) // 2)]
        self.ahead = cfg.size_cm / 2 - 3
        self.reset()

    def reset(self) -> None:
        self.points = np.zeros((0, 2), np.float32)
        self.solid = np.zeros(0, bool)
        self.times = np.zeros(0, np.float64)
        self.last = (0.0, 0.0)
        self._kept = -1e9

    def observe(self, pose, sonar_cm, now: float) -> None:
        if now - self._kept < 0.199:
            return
        self._kept = now
        solid = sonar_cm is not None and sonar_cm < FAR_CM
        r = (sonar_cm if solid else LOOK_CM) + self.ahead
        end = [[pose[0] + r * math.cos(pose[2]), pose[1] + r * math.sin(pose[2])]]
        self.points = np.concatenate([self.points, np.array(end, np.float32)])[-MEMORY:]
        self.solid = np.append(self.solid, solid)[-MEMORY:]
        self.times = np.append(self.times, now)[-MEMORY:]

    def steer(self, pose, goal, sonar_cm, now: float) -> tuple[float, float]:
        if math.hypot(goal[0] - pose[0], goal[1] - pose[1]) < 6:
            return 0.0, 0.0
        h = policy_input(pose, goal, sonar_cm, self.points, self.solid, now - self.times, self.last)
        for i, (w, b) in enumerate(self.layers):
            h = h @ w.T + b
            if i < len(self.layers) - 1:
                h = np.tanh(h)
        a = np.clip(h, -1, 1)
        self.last = (float(a[0]), float(a[1]))
        return float(a[0]) * MAX_V * (1.0 if a[0] > 0 else 0.5), float(a[1]) * MAX_W
