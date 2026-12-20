"""Where is the belt? Guessed from how strong its signal was at the places the rover has been.

Many possible places ("particles") are kept, each with its own idea of how strong the belt is at 1 m, because
a body between the two, or the belt's battery, changes that. Every reading makes the places that fit it more
likely. A single spot cannot tell the direction: the rover has to move for this to narrow down.
"""

import math

import numpy as np

AT_1M = (-52.0, -34.0)  # dBm at 1 m, between worn by an animal facing away and in the open
FALLOFF = (2.0, 3.2)  # how fast it gets weaker (2 = open field, 3+ = through people and walls)
NOISE_DB = 5.0


class BeltLocator:
    def __init__(self, n: int = 1500, reach_cm: float = 600.0, seed: int | None = None):
        self.rng = np.random.default_rng(seed)
        self.n, self.reach = n, reach_cm
        self.p: np.ndarray | None = None  # x, y, dBm at 1 m, falloff

    def update(self, x: float, y: float, dbm: float) -> None:
        if self.p is None:
            a = self.rng.uniform(0, 2 * math.pi, self.n)
            r = self.reach * np.sqrt(self.rng.uniform(0, 1, self.n))
            at_1m, falloff = self.rng.uniform(*AT_1M, self.n), self.rng.uniform(*FALLOFF, self.n)
            self.p = np.stack([x + r * np.cos(a), y + r * np.sin(a), at_1m, falloff], 1)
        p = self.p
        d = np.maximum(np.hypot(p[:, 0] - x, p[:, 1] - y), 20) / 100
        miss = (dbm - (p[:, 2] - 10 * p[:, 3] * np.log10(d))) / NOISE_DB
        # heavy tails: reflections give readings that are simply wrong now and then
        weight = 1 / (1 + miss**2 / 4) ** 2.5
        weight /= weight.sum()
        at = (self.rng.random() + np.arange(self.n)) / self.n
        pick = np.minimum(np.searchsorted(np.cumsum(weight), at), self.n - 1)
        self.p = p[pick] + self.rng.normal(0, (4.0, 4.0, 0.3, 0.03), (self.n, 4))
        self.p[:, 2] = np.clip(self.p[:, 2], *AT_1M)
        self.p[:, 3] = np.clip(self.p[:, 3], *FALLOFF)

    def estimate(self) -> tuple[float, float, float] | None:
        """x, y (cm) and how unsure it is (cm, typical error)."""
        if self.p is None:
            return None
        x, y = np.median(self.p[:, 0]), np.median(self.p[:, 1])
        return float(x), float(y), float(np.median(np.hypot(self.p[:, 0] - x, self.p[:, 1] - y)) * 1.2)
