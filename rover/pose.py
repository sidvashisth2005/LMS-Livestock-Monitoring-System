"""Where the rover is, from counting motor turns: x forward, y left (cm), heading (rad, left positive),
relative to where it was switched on (or where "home" was set). It drifts as the tracks slip."""

import math
import threading

from rover.config import RoverConfig


def wrap(a: float) -> float:
    """The same angle between -pi and pi."""
    return math.atan2(math.sin(a), math.cos(a))


class Odometry:
    def __init__(self, cfg: RoverConfig, x: float = 0.0, y: float = 0.0, heading: float = 0.0):
        self.measure(cfg)
        self.x, self.y, self.heading = x, y, heading
        self._last: tuple[float, float] | None = None
        self._lock = threading.Lock()

    def measure(self, cfg: RoverConfig) -> None:
        self.cm_per_deg = math.pi * cfg.wheel_cm / 360
        self.track = cfg.track_cm

    def update(self, wheels: tuple[float, float]) -> tuple[float, float]:
        """Take the motors' (left, right) degree counts; returns how far each turned since last time."""
        with self._lock:
            last, self._last = self._last or wheels, wheels
            d = (wheels[0] - last[0], wheels[1] - last[1])
            left, right = d[0] * self.cm_per_deg, d[1] * self.cm_per_deg
            turn = (right - left) / self.track
            mid = self.heading + turn / 2
            self.x += (left + right) / 2 * math.cos(mid)
            self.y += (left + right) / 2 * math.sin(mid)
            self.heading += turn
            return d

    def get(self) -> tuple[float, float, float]:
        with self._lock:
            return self.x, self.y, self.heading

    def set_home(self) -> None:
        with self._lock:
            self.x = self.y = self.heading = 0.0

    def wheels_for(self, v: float, w: float) -> tuple[float, float]:
        """Motor degrees a second (left, right) for v cm/s forward while turning left at w rad/s."""
        return (v - w * self.track / 2) / self.cm_per_deg, (v + w * self.track / 2) / self.cm_per_deg
