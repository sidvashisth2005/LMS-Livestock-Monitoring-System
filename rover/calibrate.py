"""The rover measures its own wheels with the ultrasonic, so nobody needs a tape measure.

Turning on the spot, the distances around it repeat after exactly one turn: that gives the track width. Driving
straight at something flat, the distance shrinks by what it drove: that gives the wheel size."""

import json
import math
import time
from pathlib import Path

import numpy as np

FILE = Path(__file__).resolve().parent.parent / "calibration.json"
STEP = 4.0  # motor degrees between two points of the resampled signal
CLIP_CM = 200.0
SHORTEST = 300.0  # motor degrees; no rover this size turns once in less


def full_turn(turned: list[float], cm: list[float | None]) -> float | None:
    """Motor degrees (one track) after which the distances repeat, or None while that is not clear yet.
    `turned`: motor degrees so far for each reading."""
    if len(turned) < 20 or turned[-1] < 2 * SHORTEST:
        return None
    r = np.array([CLIP_CM if v is None else min(v, CLIP_CM) for v in cm])
    grid = np.arange(0, turned[-1], STEP)
    r = np.interp(grid, turned, r)
    r = np.convolve(np.pad(r, 2, mode="edge"), np.ones(5) / 5, "valid")
    spread = np.abs(r[:, None][::3] - r[None, ::3]).mean()
    if spread < 8:
        return None  # the same all around: nothing to recognise
    lags = np.arange(int(SHORTEST / STEP), int(len(r) / 1.3))
    miss = np.array([np.abs(r[lag:] - r[:-lag]).mean() / spread for lag in lags])
    for k in range(1, len(lags) - 1):
        if miss[k] > 0.35 or miss[k] > miss[max(0, k - 15) : k + 16].min():
            continue
        # half a turn also looks alike in a long room, but then a whole turn fits better: wait until that is seen
        upto = int(2.3 * lags[k]) - lags[0]
        if upto >= len(lags):
            return None
        if miss[k] <= miss[:upto].min() + 0.05:
            a, b, c = miss[k - 1 : k + 2]
            between = 0.5 * (a - c) / (a - 2 * b + c) if a - 2 * b + c > 1e-9 else 0.0
            return float((lags[k] + between) * STEP)
    return None


def cm_per_degree(turned: list[float], cm: list[float]) -> float | None:
    """Slope of distance over motor degrees, or None when the points are not on a line."""
    if len(turned) < 10:
        return None
    t, d = np.array(turned), np.array(cm)
    for _ in range(3):  # without the few readings that hit something else
        slope, start = np.polyfit(t, d, 1)
        off = np.abs(d - (slope * t + start))
        keep = off < max(1.5, 2.5 * np.median(off))
        if keep.all():
            break
        t, d, off = t[keep], d[keep], off[keep]
    if len(t) < 0.7 * len(turned) or off.mean() > 3 or abs(d[-1] - d[0]) < 12:
        return None
    return abs(float(slope))


def load(file: Path | None = None) -> dict:
    try:
        data = json.loads((file or FILE).read_text())
        return {"wheel_cm": float(data["wheel_cm"]), "track_cm": float(data["track_cm"])}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def save(wheel_cm: float, track_cm: float, file: Path | None = None) -> None:
    text = json.dumps({"wheel_cm": round(wheel_cm, 3), "track_cm": round(track_cm, 3), "ts": round(time.time())})
    (file or FILE).write_text(text)


def wheel_size(cm_per_deg: float) -> float:
    return cm_per_deg * 360 / math.pi


def track_width(degrees_per_turn: float, cm_per_deg: float) -> float:
    return degrees_per_turn * cm_per_deg / math.pi
