"""Many small simulated rooms at once (torch, CPU or GPU) for learning and for comparing navigators.

A room has walls, boxes, round things and animals that walk around. The rover is a 15 cm disc with ONE
forward ultrasonic: +-12 degrees, noise, lost echoes, and flat surfaces seen at a steep angle give no
echo at all, as with the real EV3 sensor. Motors follow with a delay and tracks slip, so the position
the rover believes in drifts. rover/safety.py's forward stop at 20 cm is always on. Units: cm, s, rad.
"""

import math

import torch

from rover.planner import FAR_CM, GOAL_CM, LOOK_CM, MAX_V, MAX_W, MEMORY, OBS, SECTORS

DT = 0.1
R = 15.0
AHEAD = 12.0
ROUND, BOXES, MOVING = 7, 3, 3
STEEP = math.cos(math.radians(50))


class Rooms:
    def __init__(self, n: int, device="cpu", seed: int = 0, max_s: float = 60.0):
        self.n, self.dev, self.max_steps = n, device, int(max_s / DT)
        self.gen = torch.Generator(device=device).manual_seed(seed)
        z = lambda *s: torch.zeros(n, *s, device=device)  # noqa: E731
        self.half, self.c, self.r, self.cv = z(2), z(ROUND, 2), z(ROUND), z(ROUND, 2)
        self.bc, self.bh = z(BOXES, 2), z(BOXES, 2)
        self.pose, self.est, self.vel, self.goal, self.goal_est = z(3), z(3), z(2), z(2), z(2)
        self.slip, self.last = z(2), z(2)
        self.points, self.age = z(MEMORY, 2), torch.full((n, MEMORY), 1e3, device=device)
        self.solid = torch.zeros(n, MEMORY, dtype=torch.bool, device=device)
        self.t = torch.zeros(n, dtype=torch.long, device=device)
        self.slot = torch.zeros(n, dtype=torch.long, device=device)
        self.sonar = z()
        self.reset(torch.arange(n, device=device))

    def u(self, *shape, lo=0.0, hi=1.0):
        return lo + (hi - lo) * torch.rand(*shape, device=self.dev, generator=self.gen)

    def room_at(self, idx, p) -> torch.Tensor:
        """Free distance from points p (k, 2) to the nearest thing in rooms idx."""
        wall = (self.half[idx] - p.abs()).min(-1).values
        circ = ((self.c[idx] - p[:, None]).norm(dim=-1) - self.r[idx]).min(-1).values
        q = ((p[:, None] - self.bc[idx]).abs() - self.bh[idx]).clamp(min=0).norm(dim=-1).min(-1).values
        return torch.minimum(wall, torch.minimum(circ, q))

    def reset(self, idx) -> None:
        todo = idx
        while len(todo):
            k = len(todo)
            self.half[todo] = self.u(k, 2, lo=140, hi=300)
            self.c[todo] = (self.u(k, ROUND, 2) * 2 - 1) * self.half[todo][:, None]
            self.r[todo] = self.u(k, ROUND, lo=8, hi=28)
            gone = self.u(k, ROUND) < 0.35  # fewer things in some rooms
            self.c[todo] = torch.where(gone[..., None], torch.full_like(self.c[todo], 5e3), self.c[todo])
            a = self.u(k, ROUND, hi=2 * math.pi)
            s = self.u(k, ROUND, hi=20)
            s[:, MOVING:] = 0
            self.cv[todo] = torch.stack([a.cos() * s, a.sin() * s], -1)
            self.bc[todo] = (self.u(k, BOXES, 2) * 2 - 1) * self.half[todo][:, None]
            self.bh[todo] = self.u(k, BOXES, 2, lo=8, hi=45)
            start = (self.u(k, 2) * 2 - 1) * (self.half[todo] - 30)
            goal = (self.u(k, 2) * 2 - 1) * (self.half[todo] - 30)
            self.pose[todo] = torch.cat([start, self.u(k, 1, lo=-math.pi, hi=math.pi)], -1)
            self.goal[todo] = goal
            ok = (self.room_at(todo, start) > 30) & (self.room_at(todo, goal) > 24)
            ok &= (goal - start).norm(dim=-1) > 100
            # a moving animal must not start on top of the goal's only way in: rooms are random, some stay
            # impossible; both navigators get the same ones
            todo = todo[~ok]
        self.est[idx] = self.pose[idx]
        self.goal_est[idx] = self.goal[idx] + (self.u(len(idx), 2) * 2 - 1) * 10
        self.slip[idx] = self.u(len(idx), 2, lo=0.94, hi=1.06)
        self.vel[idx] = self.last[idx] = 0
        self.age[idx] = 1e3
        self.t[idx] = 0
        self.sonar[idx] = self._sonar()[idx]

    def _sonar(self) -> torch.Tensor:
        """Distance per room; inf = no echo."""
        x, y, h = self.pose.unbind(-1)
        o = torch.stack([x + AHEAD * h.cos(), y + AHEAD * h.sin()], -1)  # n,2
        a = h[:, None] + torch.linspace(-0.21, 0.21, 7, device=self.dev)
        d = torch.stack([a.cos(), a.sin()], -1)  # n,7,2
        inf = torch.tensor(float("inf"), device=self.dev)
        # walls, seen from inside
        far = ((torch.sign(d) * self.half[:, None] - o[:, None]) / torch.where(d.abs() < 1e-6, 1e-6, d)).abs()
        hit, axis = far.min(-1)
        slant = d.abs().gather(-1, axis[..., None])[..., 0]
        best = torch.where(slant > STEEP, hit, inf)
        blocked = hit  # nothing behind a wall can be seen, also when the wall itself gives no echo
        # boxes
        rel = self.bc[:, None] - o[:, None, None]
        inv = 1 / torch.where(d.abs() < 1e-6, 1e-6, d)[:, :, None]
        t1, t2 = (rel - self.bh[:, None]) * inv, (rel + self.bh[:, None]) * inv
        near, ax = torch.minimum(t1, t2).max(-1)
        leave = torch.maximum(t1, t2).min(-1).values
        on = (near > 0) & (near < leave)
        slant = d.abs()[:, :, None].expand(-1, -1, BOXES, -1).gather(-1, ax[..., None])[..., 0]
        solid = torch.where(on, near, inf)
        echo = torch.where(on & (slant > STEEP), near, inf)
        # round things always send something back
        rc = self.c[:, None] - o[:, None, None]
        along = (rc * d[:, :, None]).sum(-1)
        off2 = (rc**2).sum(-1) - along**2
        s = along - (self.r[:, None] ** 2 - off2).clamp(min=0).sqrt()
        ring = torch.where((off2 < self.r[:, None] ** 2) & (s > 0), s, inf)
        blocked = torch.minimum(blocked, torch.minimum(solid.min(-1).values, ring.min(-1).values))
        best = torch.minimum(best, torch.minimum(echo.min(-1).values, ring.min(-1).values))
        best = torch.where(best <= blocked + 1e-3, best, inf).min(-1).values
        best = best + 1.5 * torch.randn(self.n, device=self.dev, generator=self.gen)
        best = torch.where(self.u(self.n) < 0.03, inf, best)
        return torch.where(best > 250, inf, best.clamp(min=3))

    def observe(self) -> torch.Tensor:
        """The same numbers as rover.planner.policy_input()."""
        d = self.points - self.est[:, None, :2]
        dist = d.norm(dim=-1)
        turn = (torch.atan2(d[..., 1], d[..., 0]) - self.est[:, 2:3]) / (2 * math.pi)
        sector = torch.floor(turn * SECTORS + 0.5).long() % SECTORS
        look = torch.where(dist > 15, (-self.age / 10).exp(), 0.0)
        looked = torch.zeros(self.n, SECTORS, device=self.dev).scatter_reduce(1, sector, look, "amax")
        dist = torch.where(self.solid & (self.age < 30), dist, FAR_CM).clamp(max=FAR_CM)
        near = torch.full((self.n, SECTORS), FAR_CM, device=self.dev).scatter_reduce(1, sector, dist, "amin")
        g = self.goal_est - self.est[:, :2]
        a, r = torch.atan2(g[:, 1], g[:, 0]) - self.est[:, 2], g.norm(dim=-1)
        rest = [self.sonar.clamp(max=FAR_CM) / FAR_CM, a.cos(), a.sin(), r.clamp(max=GOAL_CM) / GOAL_CM]
        rest += [r.clamp(max=50) / 50, self.last[:, 0], self.last[:, 1]]
        return torch.cat([near / FAR_CM, looked, torch.stack(rest, -1)], -1)

    def step(self, v: torch.Tensor, w: torch.Tensor, last: torch.Tensor):
        """Commands in cm/s and rad/s. Returns (arrived, hit, timeout, progress cm, blocked)."""
        blocked = (self.sonar < 20) & (v > 0)
        v = torch.where(blocked, 0.0, v)
        want = torch.stack([v.clamp(-MAX_V, MAX_V), w.clamp(-MAX_W, MAX_W)], -1)
        before = (self.goal - self.pose[:, :2]).norm(dim=-1)
        self.vel += (want - self.vel) * (DT / (DT + 0.12))
        real = self.vel * self.slip
        for pose, m in ((self.pose, real), (self.est, self.vel)):
            mid = pose[:, 2] + m[:, 1] * DT / 2
            pose[:, 0] += m[:, 0] * mid.cos() * DT
            pose[:, 1] += m[:, 0] * mid.sin() * DT
            pose[:, 2] += m[:, 1] * DT
        # animals walk, turn at walls, and do not walk into the rover
        new = self.c + self.cv * DT
        out = new.abs() > self.half[:, None]
        self.cv = torch.where(out & (new.abs() < 4e3), -torch.sign(new) * self.cv.abs(), self.cv)
        close = (new - self.pose[:, None, :2]).norm(dim=-1) < self.r + R + 12
        self.c = torch.where(close[..., None], self.c, self.c + self.cv * DT)
        self.cv = torch.where(close[..., None], -self.cv, self.cv)
        idx = torch.arange(self.n, device=self.dev)
        self.t += 1
        self.gap = self.room_at(idx, self.pose[:, :2]) - R
        hit = self.gap <= 0
        after = (self.goal - self.pose[:, :2]).norm(dim=-1)
        arrived = (after < 30) & ~hit  # the place itself is only known to ~10 cm
        self.sonar = self._sonar()
        self.age += DT
        solid = self.sonar < FAR_CM
        r = torch.where(solid, self.sonar, LOOK_CM) + AHEAD
        at = self.est[:, :2] + r[:, None] * torch.stack([self.est[:, 2].cos(), self.est[:, 2].sin()], -1)
        i = idx[self.t % 2 == 0]  # every 0.2 s
        self.points[i, self.slot[i]] = at[i]
        self.solid[i, self.slot[i]] = solid[i]
        self.age[i, self.slot[i]] = 0
        self.slot[i] = (self.slot[i] + 1) % MEMORY
        self.last = last
        timeout = (self.t >= self.max_steps) & ~arrived & ~hit
        return arrived, hit, timeout, before - after, blocked


assert OBS == 2 * SECTORS + 7
