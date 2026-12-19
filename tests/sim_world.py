"""A pretend room for the whole rover program: motors, ultrasonic, camera, detector and belt signal all
come from one true world the rover knows nothing about. Time can run faster than real time."""

import math
import random
import threading
import time

import numpy as np

from rover.vision import Det

W, H = 640, 480
FOCAL = W / 2 / math.tan(math.radians(53.5) / 2)
REAL_TIME, REAL_MONO, REAL_SLEEP = time.time, time.monotonic, time.sleep
TALL = {"person": 75, "cow": 187, "dog": 67}


def speed_up(monkeypatch, k: float) -> None:
    t0, m0 = REAL_TIME(), REAL_MONO()
    monkeypatch.setattr(time, "time", lambda: t0 + (REAL_TIME() - t0) * k)
    monkeypatch.setattr(time, "monotonic", lambda: m0 + (REAL_MONO() - m0) * k)
    monkeypatch.setattr(time, "sleep", lambda s: REAL_SLEEP(s / k))


class Being:
    def __init__(self, label, x, y, color=(40, 40, 200), belt=None, path=None):
        self.label, self.x, self.y, self.color, self.belt = label, x, y, color, belt
        self.path = path  # seconds since start -> (x, y)
        self.radius = 18 if label == "person" else 25

    def at(self, t):
        return self.path(t) if self.path else (self.x, self.y)


class World:
    """Stands in for BrickPiHardware, the camera, the detector and the belt radio."""

    name, fps = "sim", 10.0

    def __init__(self, cfg, beings=(), things=(), half=(300.0, 300.0), slip=1.0, seed=0):
        self.cfg, self.beings, self.things, self.half, self.slip = cfg, list(beings), list(things), half, slip
        self.x = self.y = self.heading = 0.0
        self.cmd, self.real, self.enc = [0.0, 0.0], [0.0, 0.0], [0.0, 0.0]
        self.rng = random.Random(seed)
        self.start = self.t = time.time()
        self.lock = threading.RLock()
        self.trail, self.closest = [], 1e9
        self.dead, self.battery, self.picture = None, 11.4, True

    # ---------- motors ----------
    def advance(self):
        with self.lock:
            now, k = time.time(), math.pi * self.cfg.wheel_cm / 360
            while self.t < now - 0.005:
                dt = min(0.02, now - self.t)
                self.t += dt
                for i in (0, 1):
                    self.real[i] += (self.cmd[i] - self.real[i]) * min(1, dt / 0.08)
                    if i == self.dead:
                        self.real[i] = 0.0
                    self.enc[i] += self.real[i] * dt
                left, right = self.real[0] * k * dt, self.real[1] * k * dt
                self.heading += (right - left) / self.cfg.track_cm * self.slip
                self.x += (left + right) / 2 * math.cos(self.heading)
                self.y += (left + right) / 2 * math.sin(self.heading)
                if abs(left + right) > 1e-4:
                    self.closest = min(self.closest, self.gap())
            self.trail.append((self.x, self.y))

    def round_things(self):
        people = [(*b.at(self.t - self.start), b.radius) for b in self.beings]
        return [*self.things, *people]

    def gap(self):
        near = [math.hypot(x - self.x, y - self.y) - r for x, y, r in self.round_things()]
        walls = [self.half[0] - abs(self.x), self.half[1] - abs(self.y)]
        return min(near + walls) - 15

    def drive(self, left, right):
        self.advance()
        self.cmd = [left, right]

    def stop(self):
        self.drive(0.0, 0.0)

    def wheel_degrees(self):
        self.advance()
        return tuple(self.enc)

    def ultrasonic_ok(self):
        return True

    def battery_v(self):
        return self.battery

    def close(self):
        self.stop()

    def distance_cm(self):
        self.advance()
        ox, oy = self.x + 12 * math.cos(self.heading), self.y + 12 * math.sin(self.heading)
        best = 1e9
        for k in range(-3, 4):
            a = self.heading + k * 0.07
            dx, dy = math.cos(a), math.sin(a)
            for lim, o, d in ((self.half[0], ox, dx), (self.half[1], oy, dy)):
                if abs(d) > 0.64:  # flat wall, steep angle: no echo
                    best = min(best, (math.copysign(lim, d) - o) / d)
            for x, y, r in self.round_things():
                along = (x - ox) * dx + (y - oy) * dy
                off2 = (x - ox) ** 2 + (y - oy) ** 2 - along**2
                if along > 0 and off2 < r * r:
                    best = min(best, along - math.sqrt(r * r - off2))
        return None if best > 250 else max(3.0, best + self.rng.gauss(0, 1))

    # ---------- camera and detector ----------
    def read(self):
        REAL_SLEEP(0.015)
        self.advance()
        if not self.picture:
            return None
        frame = np.full((H, W, 3), 130, np.uint8)
        self.boxes = []
        for b in sorted(self.beings, key=lambda b: -math.hypot(b.at(self.t - self.start)[0] - self.x, 0)):
            bx, by = b.at(self.t - self.start)
            d = math.hypot(bx - self.x, by - self.y)
            a = math.atan2(by - self.y, bx - self.x) - self.heading
            a = math.atan2(math.sin(a), math.cos(a))
            if abs(a) > 0.5 or d > 450 or self.hidden(bx, by):
                continue
            cx, h = W / 2 - FOCAL * math.tan(a), min(H - 2, TALL[b.label] / d * H)
            w = h * (0.4 if b.label == "person" else 1.2)
            box = (max(0, cx - w / 2), H - h, min(W - 1, cx + w / 2), H - 1)
            if box[2] - box[0] < 10:
                continue
            frame[int(box[1]) : int(box[3]), int(box[0]) : int(box[2])] = b.color
            self.boxes.append((b.label, box))
        return frame

    def hidden(self, bx, by):
        n = 20
        for k in range(1, n):
            x, y = self.x + (bx - self.x) * k / n, self.y + (by - self.y) * k / n
            if any(math.hypot(x - tx, y - ty) < r * 0.7 and r > 30 for tx, ty, r in self.things):
                return True
        return False

    def detect(self, _frame):
        return [Det(label, 0.9, box) for label, box in self.boxes]

    # ---------- belt ----------
    def scan(self):
        self.advance()
        out = {}
        for b in self.beings:
            if b.belt:
                x, y = b.at(self.t - self.start)
                d = max(20, math.hypot(x - self.x, y - self.y)) / 100
                out[b.belt] = round(-41 - 26 * math.log10(d) + self.rng.gauss(0, 3))
        return out


def make_rover(monkeypatch, world_args=None, cfg=None, k=6.0):
    from rover import server
    from rover.belt_radio import BeltRadio
    from rover.config import RoverConfig

    speed_up(monkeypatch, k)
    cfg = cfg or RoverConfig(calibrated=True, loop_hz=20 * k)
    world = World(cfg, **(world_args or {}))
    monkeypatch.setattr(server, "BrickPiHardware", lambda _cfg: world)
    monkeypatch.setattr(server, "open_camera", lambda _spec: world)
    monkeypatch.setattr(server, "make_detector", lambda _spec: world)
    monkeypatch.setattr(BeltRadio, "scan", lambda self: world.scan())
    rover = server.Rover(cfg, "sim", "sim", mock=False)
    # the loop counts its ramp in ticks of loop_hz, which is sped up here
    rover.cfg.ramp_dps_s *= k
    rover.battery = world.battery
    return rover, world
