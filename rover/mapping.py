"""A map of what stands around the rover, drawn from the one forward-looking ultrasonic as it turns and drives.

People and animals are not drawn into it: they walk away. rover/beings.py finds them with the camera; their echoes
only clear the way up to them, and where they are now lies on top of the map (`living`) so it drives around them."""

import base64
import math
import statistics
from collections import deque

import cv2
import numpy as np

CELL_CM = 5.0
SIZE = 240  # cells: 12 m x 12 m around where the rover was switched on
TRUST_CM = 150.0  # farther echoes are too wide to say where the thing is
CONE = math.radians(12)
HALF_LIFE_S = 600.0  # walls stay; what is gone is wiped out by looking there again
FAST = 2.5  # rad/s: turning faster than this smears the picture
WALL, FREE = 0.8, -0.3
LIVING_R = 15.0


class Grid:
    def __init__(self, sensor_ahead_cm: float = 12.0):
        self.ahead = sensor_ahead_cm  # the ultrasonic sits at the front, not in the middle
        self.occ = np.zeros((SIZE, SIZE), np.float32)  # > 0 something, < 0 seen free, 0 unknown
        axis = (np.arange(SIZE) - SIZE / 2 + 0.5) * CELL_CM
        self._x, self._y = np.meshgrid(axis, axis, indexing="ij")
        self._faded = None
        self._recent: deque = deque(maxlen=3)  # (pose, reading, of somebody alive, time)
        self.living: list[tuple[float, float]] = []

    def clear(self) -> None:
        self.occ[:] = 0
        self._recent.clear()

    @staticmethod
    def cell(x: float, y: float) -> tuple[int, int]:
        return int(math.floor(x / CELL_CM + SIZE / 2)), int(math.floor(y / CELL_CM + SIZE / 2))

    def _window(self, x: float, y: float, r: float):
        i, j = self.cell(x, y)
        n = int(r / CELL_CM) + 2
        return slice(max(0, i - n), max(0, i + n + 1)), slice(max(0, j - n), max(0, j + n + 1))

    def fade(self, now: float) -> None:
        if self._faded is None:
            self._faded = now
        elif now - self._faded > 1:
            self.occ *= 0.5 ** ((now - self._faded) / HALF_LIFE_S)
            self._faded = now

    def sonar(self, pose, distance_cm: float | None, now: float, alive: bool = False) -> None:
        """One ultrasonic reading; None = no echo, `alive` = it comes from a person or animal. Drawn one reading
        later, with the middle one of three, so that a single wrong echo leaves no mark."""
        self.fade(now)
        self._recent.append((pose, distance_cm, alive, now))
        if len(self._recent) < 3:
            return
        (first, _, _, t0), (mid, _, alive, _), (last, _, _, t1) = self._recent
        if t1 > t0 and abs(last[2] - first[2]) / (t1 - t0) > FAST:
            return
        cm = statistics.median(math.inf if r is None else r for _, r, _, _ in self._recent)
        self._draw(mid, None if cm == math.inf else cm, alive)

    def _draw(self, pose, distance_cm: float | None, alive: bool) -> None:
        x, y, heading = pose
        sx, sy = x + self.ahead * math.cos(heading), y + self.ahead * math.sin(heading)
        reach = 100.0 if distance_cm is None else min(distance_cm, TRUST_CM)
        win = self._window(sx, sy, reach + 10)
        dx, dy = self._x[win] - sx, self._y[win] - sy
        dist = np.hypot(dx, dy)
        off = np.abs((np.arctan2(dy, dx) - heading + math.pi) % (2 * math.pi) - math.pi)
        occ = self.occ[win]
        inside = off < CONE
        occ[inside & (dist < reach - 4)] -= 0.2 if distance_cm is None else 0.4
        if alive and distance_cm is not None:  # also what was drawn of them before the camera knew
            there = inside & (np.abs(dist - distance_cm) <= 12)
            occ[there] = np.minimum(occ[there], 0)
        elif distance_cm is not None and distance_cm < TRUST_CM:
            # most likely in the middle of the beam: the edges of the arc need more than one look
            arc = (off < CONE * 0.8) & (np.abs(dist - distance_cm) <= 4)
            occ[arc] += 0.95 * np.exp(-((off[arc] / (0.75 * CONE)) ** 2))
        np.clip(occ, -2, 4, out=occ)
        win = self._window(x, y, 12)  # where the rover stands is free
        body = np.hypot(self._x[win] - x, self._y[win] - y) < 12
        self.occ[win][body] = np.minimum(self.occ[win][body], -0.5)

    def mark(self, x: float, y: float, radius_cm: float) -> None:
        """Something stands there."""
        win = self._window(x, y, radius_cm + 5)
        near = np.hypot(self._x[win] - x, self._y[win] - y) <= radius_cm
        self.occ[win][near] = np.maximum(self.occ[win][near], 2.0)

    def clearance(self) -> np.ndarray:
        """Distance (cm) from every cell to the nearest obstacle."""
        free = (self.occ < WALL).astype(np.uint8)
        for x, y in list(self.living):
            win = self._window(x, y, LIVING_R + 5)
            free[win][np.hypot(self._x[win] - x, self._y[win] - y) <= LIVING_R] = 0
        if free.all():
            return np.full(free.shape, 1000.0, np.float32)
        return cv2.distanceTransform(free, cv2.DIST_L2, 5) * CELL_CM

    def unseen_ahead(self, pose, length_cm: float, half_width_cm: float) -> float:
        """Signed share of the strip the body is about to enter that was never looked at:
        > 0 when more of it is on the left, < 0 on the right, 0 = all seen."""
        x, y, heading = pose
        win = self._window(x, y, length_cm + half_width_cm)
        dx, dy = self._x[win] - x, self._y[win] - y
        along = dx * math.cos(heading) + dy * math.sin(heading)
        side = -dx * math.sin(heading) + dy * math.cos(heading)
        strip = (along > 20) & (along < length_cm) & (np.abs(side) < half_width_cm)
        unseen = strip & (np.abs(self.occ[win]) < 0.15)
        share = unseen.sum() / max(1, strip.sum())
        return 0.0 if share < 0.08 else math.copysign(share, side[unseen].sum())

    def obstacles(self, limit: int = 400) -> list[tuple[int, int]]:
        """Obstacle cells as (x, y) in cm, for the dashboard."""
        ij = np.argwhere(self.occ >= WALL)
        if len(ij) > limit:
            ij = ij[:: len(ij) // limit + 1]
        return [(round(float(self._x[i, j])), round(float(self._y[i, j]))) for i, j in ij]

    def picture(self) -> dict | None:
        """What was looked at, as a small PNG for the dashboard: walls dark, free floor light, the rest clear.
        Its top is far ahead (x) and its left is left (y); left/top/width/height in cm, in that view."""
        occ = self.occ
        seen = np.argwhere((occ >= WALL) | (occ <= FREE))
        if not len(seen):
            return None
        (i0, j0), (i1, j1) = seen.min(0), seen.max(0) + 1
        part = occ[i0:i1, j0:j1][::-1, ::-1]
        img = np.zeros((*part.shape, 4), np.uint8)  # blue, green, red, opacity
        img[part <= FREE] = (225, 243, 215, 255)
        img[part >= WALL] = (70, 62, 48, 255)
        ok, png = cv2.imencode(".png", img)
        return {
            "png": base64.b64encode(png.tobytes()).decode(),
            "left": float(-(j1 - SIZE / 2) * CELL_CM), "top": float(-(i1 - SIZE / 2) * CELL_CM),
            "width": float((j1 - j0) * CELL_CM), "height": float((i1 - i0) * CELL_CM),
        }  # fmt: skip
