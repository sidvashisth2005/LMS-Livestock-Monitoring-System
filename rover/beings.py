"""Who is in front: people and animals the camera recognises, with the ultrasonic's exact distance when both look
at the same one. They are kept apart from the map of walls (rover/mapping.py), because they walk away."""

import math
from collections import deque
from dataclasses import dataclass, field

from rover.config import RoverConfig
from rover.controller import BEAM, distance_of
from rover.pose import wrap
from rover.vision import Det

KEEP_S = 15.0  # out of the picture: where it stood last still counts this long
GONE_S = 1.0  # its place is in the picture and it is not there any more
FAR_CM = 400.0


@dataclass
class Being:
    label: str
    x: float = 0.0
    y: float = 0.0
    cm: float = 0.0  # from the rover's front
    seen_at: float = 0.0
    measured: bool = False  # distance from the ultrasonic, not from how tall it looks
    scale: float | None = None  # what the ultrasonic says / what its height says, for this one
    speed: float = 0.0  # towards the rover, cm/s
    past: deque = field(default_factory=lambda: deque(maxlen=40))  # (time, x, y)


class Beings:
    def __init__(self, cfg: RoverConfig):
        self.cfg = cfg
        self.ahead = cfg.size_cm / 2 - 3  # both sensors sit at the front, the pose is the middle
        self.known: dict[int, Being] = {}

    def clear(self) -> None:
        self.known = {}

    def update(self, dets: list[Det], frame_hw, focal: float, pose, sonar: float | None, now: float) -> None:
        """One picture, with the pose and the ultrasonic reading from the moment it was taken."""
        h, w = frame_hw
        x, y, heading = pose
        known = dict(self.known)
        for d in dets:
            cm = distance_of(d, h)
            if cm is None or cm > FAR_CM or d.track_id is None:
                continue
            left, right = (math.atan((edge - w / 2) / focal) for edge in (d.box[0], d.box[2]))
            b = known.get(d.track_id)
            if b is None or b.label != d.label:
                b = known[d.track_id] = Being(d.label)
            guess = cm * (b.scale or 1.0)
            fills = d.height > 0.93 * h  # cut off at the top or bottom: it may be nearer than it looks
            b.measured = (
                sonar is not None
                and left < BEAM
                and right > -BEAM
                # much nearer than they look: it is something else, standing in front of them
                and (0.7 * guess < sonar < 1.35 * guess or (fills and sonar < cm))
            )
            if b.measured:
                if b.scale is None:
                    b.past.clear()  # the old guesses would look like a jump towards the rover
                if not fills:
                    b.scale = sonar / cm if b.scale is None else 0.8 * b.scale + 0.2 * sonar / cm
                cm = sonar
            else:
                cm = guess
            at = heading - math.atan((d.cx - w / 2) / focal)
            b.x, b.y = x + (cm + self.ahead) * math.cos(at), y + (cm + self.ahead) * math.sin(at)
            b.cm, b.seen_at = cm, now
            b.past.append((now, b.x, b.y))
            b.speed = self._towards(b, x, y, now)
        view = math.atan(w / 2 / focal) - 0.1
        for k, b in list(known.items()):
            in_view = abs(wrap(math.atan2(b.y - y, b.x - x) - heading)) < view
            if now - b.seen_at > (GONE_S if in_view else KEEP_S):
                del known[k]
        self.known = known  # replaced, never changed: other threads read it

    @staticmethod
    def _towards(b: Being, x: float, y: float, now: float) -> float:
        """Seen from where the rover is now, so its own driving does not count."""
        pts = [(t, math.hypot(px - x, py - y)) for t, px, py in b.past if now - t < 1.5]
        if len(pts) < 4 or pts[-1][0] - pts[0][0] < 0.5:
            return 0.0
        n = len(pts) // 2
        (t0, r0), (t1, r1) = ([sum(v) / len(part) for v in zip(*part, strict=True)] for part in (pts[:n], pts[n:]))
        return (r0 - r1) / (t1 - t0)

    def echo_of(self, pose, sonar: float | None, now: float) -> bool:
        """Does this ultrasonic reading come from one of them (so it is no wall)?"""
        if sonar is None:
            return False
        x, y, heading = pose
        for b in self.known.values():
            if now - b.seen_at > GONE_S:
                continue
            r = math.hypot(b.x - x, b.y - y)
            off = abs(wrap(math.atan2(b.y - y, b.x - x) - heading))
            if off < BEAM + math.atan2(20, max(r, 1)) and abs(r - self.ahead - sonar) < max(30, 0.25 * r):
                return True
        return False

    def distances(self) -> dict[int, float]:
        """Distance (cm) by track id, where the ultrasonic has confirmed or corrected it."""
        return {k: b.cm for k, b in self.known.items() if b.scale}

    def places(self, skip: int | None = None) -> list[tuple[float, float]]:
        """Where not to drive; `skip` = the one it is following."""
        return [(b.x, b.y) for k, b in self.known.items() if k != skip and b.cm < 250]

    def in_the_way(self, pose, now: float, skip: int | None = None) -> Being | None:
        """The nearest one the rover would meet driving straight on."""
        x, y, heading = pose
        best = None
        for k, b in self.known.items():
            if now - b.seen_at > GONE_S or k == skip:
                continue
            dx, dy = b.x - x, b.y - y
            along = dx * math.cos(heading) + dy * math.sin(heading)
            side = abs(-dx * math.sin(heading) + dy * math.cos(heading))
            if along > 0 and side < self.cfg.size_cm / 2 + 5 and (best is None or b.cm < best.cm):
                best = b
        return best

    def coming(self, b: Being) -> bool:
        return b.speed > self.cfg.coming_cm_s

    def too_close(self, pose, now: float, skip: int | None = None) -> str | None:
        """Label of somebody in front it must not drive towards: near, or coming and soon near. The ultrasonic has
        to agree: who only sits beside the way, or is far, does not stop it."""
        b = self.in_the_way(pose, now, skip)
        if b is None or not b.measured:
            return None
        return b.label if b.cm < self.cfg.living_stop_cm * (2 if self.coming(b) else 1) else None
