"""Decides track speeds: manual commands from the dashboard, or follow-the-target mode.

Follow mode: steer towards the target, drive faster the farther it is, stay `follow_gap_cm` behind it, back off when
it is too close. Far away the distance comes from the size in the picture, near from the ultrasonic. That near the
camera sees only legs and may not recognise anybody; as long as the ultrasonic keeps hearing the target without a
jump, it goes on by that alone (`touching`). Each picture gives the target's direction in the room (`follow`);
between the pictures `steer` keeps turning towards it by the wheels, 20 times a second.
When the target is lost it turns towards where
it was last seen, one full turn, and then waits.

Who it follows (`set_target`): "auto" = the nearest farm animal, never a person; a label ("person",
"dog", "animal" = any animal); or one track, chosen by tapping it in the video. People are followed
only when somebody chose that.
"""

import math
import time

from rover.config import RoverConfig
from rover.vision import Det

DIRECTIONS = (
    "forward", "backward", "left", "right", "stop",
    "forward-left", "forward-right", "backward-left", "backward-right",
)  # fmt: skip
BEAM = math.radians(9)  # the part of the ultrasonic's beam that gives an echo of a body for sure
NEAR_CM = 110  # nearer than this it can follow by the ultrasonic alone
CURVE = 0.4  # driving a curve: the inner track runs at this fraction of the outer one
MISSIONS = ("patrol", "find", "home", "guard", "scan", "calibrate")  # rover/missions.py drives in these modes
MODES = ("idle", "manual", "follow", *MISSIONS)
# in order of preference; "auto" never follows people (or pets and birds the camera also reports)
FOLLOW_LABELS = ("cow", "green_marker", "sheep", "horse")
ANIMALS = (*FOLLOW_LABELS, "dog", "cat", "bird")
TARGET_LABELS = ("person", "animal", *ANIMALS)
# box height (fraction of the picture) x distance (cm), from usual heights and the camera's 41 degrees
REACH = {"person": 75, "cow": 187, "horse": 213, "sheep": 120, "dog": 67, "cat": 33, "bird": 27}


def distance_of(d: Det, frame_h: int) -> float | None:
    """Rough distance in cm from how tall it looks; None for things without a usual size."""
    k = REACH.get(d.label)
    return k / max(0.02, d.height / frame_h) if k else None


class Controller:
    def __init__(self, cfg: RoverConfig, gap_cm: float | None = None):
        self.cfg = cfg
        self.gap = gap_cm or cfg.follow_gap_cm
        self._heard: tuple[float, float] | None = None  # (cm, time): the ultrasonic's last reading of the target
        self._size = 0.0  # its height in the last picture
        self._label = ""
        self.touching = False  # following by the ultrasonic alone
        self.mode = "idle"
        self._manual: tuple[float, float] = (0.0, 0.0)
        self._manual_at = 0.0
        self.want = ("auto", None)  # (kind, label or track id)
        self._target_id: int | None = None
        self._target_seen_at = 0.0
        self._prev_error = 0.0  # angle to the target in the last picture, right positive
        self._aim: float | None = None  # its direction in the room (rad), and how fast that changes
        self._aim_rate = 0.0
        self._aim_at = 0.0
        self._forward = 0.0
        self._holding = self._backing = False
        self._heading: float | None = None
        self._step_at: float | None = None
        self._searched = 0.0  # rad turned while looking for a lost target
        self.target: Det | None = None
        self.target_cm: float | None = None
        self.lost = False  # searched everywhere, waiting for it to show up
        self.state = "idle"  # human-readable: what the controller is doing

    # ---------- commands ----------
    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode}")
        self.mode = mode
        self.state = mode
        self._manual = (0.0, 0.0)
        self._forget()

    def _forget(self) -> None:
        self._target_id = self.want[1] if self.want[0] == "track" else None
        self.target = self.target_cm = None
        self._prev_error = self._searched = 0.0
        self._target_seen_at = 0.0
        self._heading = self._step_at = self._aim = None
        self._aim_rate = self._forward = 0.0
        self._holding = self._backing = self.touching = False
        self._heard, self._size = None, 0.0
        self.lost = False

    def set_target(self, kind: str = "auto", value: str | int | None = None, side: float = 0.0) -> None:
        """`side`: where a chosen one was last, right positive, to look there first."""
        if kind == "label" and value not in TARGET_LABELS or kind not in ("auto", "label", "track"):
            raise ValueError(f"cannot follow {value or kind}")
        self.want = (kind, value if kind != "auto" else None)
        self._forget()
        self._prev_error = side

    def followed(self) -> int | None:
        """Track id of the one it sticks to, also while that one is out of sight."""
        return self._target_id if self.mode in ("follow", "find") or self.want[0] == "track" else None

    def manual(self, direction: str, speed_pct: float, now: float | None = None) -> None:
        if direction not in DIRECTIONS:
            raise ValueError(f"unknown direction {direction}")
        if self.mode != "manual":
            self.set_mode("manual")
        v = max(0.0, min(100.0, speed_pct)) / 100 * self.cfg.max_dps
        turn = v * 0.6
        self._manual = {
            "forward": (v, v),
            "backward": (-v, -v),
            "left": (-turn, turn),
            "right": (turn, -turn),
            "stop": (0.0, 0.0),
            "forward-left": (v * CURVE, v),
            "forward-right": (v, v * CURVE),
            "backward-left": (-v * CURVE, -v),  # like a car: the back goes to that side
            "backward-right": (-v, -v * CURVE),
        }[direction]
        self._manual_at = now if now is not None else time.time()

    def mission_drive(self, left: float, right: float, now: float) -> None:
        """What the running mission wants; like manual commands it runs out after 0.5 s."""
        self._manual, self._manual_at = (left, right), now

    # ---------- control loop ----------
    def step(
        self, dets: list[Det], frame_w: int, frame_h: int, now: float, heading: float | None = None,
        sonar: float | None = None, seen_from: float | None = None, cm: dict[int, float] | None = None,
    ) -> tuple[float, float]:  # fmt: skip
        if self.mode == "manual":
            if now - self._manual_at > self.cfg.manual_timeout_s:
                self.state = "manual: waiting for command"
                return 0.0, 0.0
            self.state = "manual"
            return self._manual
        if self.mode in MISSIONS:
            return (0.0, 0.0) if now - self._manual_at > self.cfg.manual_timeout_s else self._manual
        if self.mode == "follow":
            return self.follow(dets, frame_w, frame_h, now, heading, sonar, seen_from, cm)
        self.state = "idle"
        return 0.0, 0.0

    def _pick(self, dets: list[Det]) -> Det | None:
        if self._target_id is not None:
            return next((d for d in dets if d.track_id == self._target_id), None)
        kind, value = self.want
        if kind == "track":
            return None
        if kind == "label":
            cands = [d for d in dets if d.label == value or (value == "animal" and d.label in ANIMALS)]
            return max(cands, key=lambda d: d.height) if cands else None
        for label in FOLLOW_LABELS:
            cands = [d for d in dets if d.label == label]
            if cands:
                return max(cands, key=lambda d: d.height)  # nearest looks tallest
        return None

    def follow(
        self, dets, frame_w, frame_h, now, heading=None, sonar=None, seen_from=None, cm=None
    ) -> tuple[float, float]:  # fmt: skip
        """One new picture. `heading`: the rover's now, `seen_from`: when the picture was taken. `cm`: distances
        by track id where camera and ultrasonic together know better than the height in the picture."""
        cfg = self.cfg
        target = self._pick(dets)
        self.target = target
        step_s = min(0.5, now - self._step_at) if self._step_at is not None else 0.0
        turned = 0.0
        if heading is not None:
            turned = abs(heading - self._heading) if self._heading is not None else 0.0
        self._heading, self._step_at = heading, now
        self.touching = target is None and self._size > 0.6 and self._hears(now, sonar) and self._heard[0] < NEAR_CM
        if self.touching:
            self._target_seen_at, self._aim_rate = now, 0.0
            return self.steer(now, heading, sonar)
        if target is None:
            if self._forward > 0 and now - self._target_seen_at <= cfg.coast_s and not self.lost:
                return self.steer(now, heading, sonar)
            self._aim = None
            self._forward = 0.0
            return self._search(now, turned, step_s)
        self._target_id = target.track_id
        self._searched, self.lost = 0.0, False

        focal = frame_w / 2 / math.tan(math.radians(cfg.hfov_deg) / 2)
        angle = math.atan((target.cx - frame_w / 2) / focal)
        if heading is not None:
            aim, dt = (heading if seen_from is None else seen_from) - angle, now - self._aim_at
            if self._aim is not None and 0.02 < dt < 0.5:
                rate = max(-1.5, min(1.5, (aim - self._aim) / dt))
                self._aim_rate = 0.7 * self._aim_rate + 0.3 * rate
            else:
                self._aim_rate = 0.0
            self._aim, self._aim_at = aim, now
        self._prev_error, self._target_seen_at = angle, now

        self._size, self._label = target.height / frame_h, target.label
        looks = distance_of(target, frame_h) or self.gap * cfg.target_near / max(0.02, self._size)
        guess = (cm or {}).get(target.track_id) or looks
        left, right = (math.atan((edge - frame_w / 2) / focal) for edge in (target.box[0], target.box[2]))
        in_beam = left < BEAM and right > -BEAM
        # much nearer than it looks is something else in front of it, unless it fills the picture
        fits = sonar is not None and (0.7 * guess < sonar < 1.35 * guess or self._size > 0.75 and sonar < looks)
        if in_beam and fits:
            self._heard = (sonar, now)
        elif not self._hears(now, sonar):
            self._heard = None
        self.target_cm = self._heard[0] if self._heard else guess
        self._pace(sonar)
        return self.steer(now, heading, sonar)

    def _hears(self, now: float, sonar: float | None) -> bool:
        """Is the ultrasonic still on the target? Somebody walking does not jump; a wall behind them does."""
        if self._heard is None:
            return False
        if sonar is not None and abs(sonar - self._heard[0]) < 20:
            self._heard = (sonar, now)
        return now - self._heard[1] < 0.5

    def _pace(self, sonar: float | None) -> None:
        """Forward speed for the distance it is now."""
        cfg, gap, cm, who = self.cfg, self.gap, self.target_cm, self._label
        # once it backs off or holds it goes on with that a little beyond the limit, or it would twitch there
        self._backing = cm < gap * (0.8 if self._backing else 0.6)
        self._holding = cm < gap * (1.12 if self._holding else 1.0)
        if self._backing:
            self.state = f"follow: {who} too close, backing off"
            self._forward = -cfg.follow_reverse_dps
        elif self._holding:
            self.state = f"follow: {who}, holding distance"
            self._forward = 0.0
        elif self._heard is None and (
            self._size > cfg.target_full or (sonar is not None and sonar < 60 and cm < sonar + 50)
        ):
            self.state = f"follow: {who}, holding distance until the ultrasonic finds them"
            self._forward = 0.0
        else:
            self._forward = max(60.0, min(cfg.follow_forward_dps, cfg.follow_gain * (cm - gap)))
            self.state = f"follow: {who}, approaching" + (" slowly" if self._forward < 300 else "")
            if self._heard is None and sonar is not None:  # brake for what is ahead, whatever it is
                self._forward = min(self._forward, max(0.0, 12 * (sonar - cfg.stop_distance_cm)))

    @property
    def hears(self) -> bool:
        return self._heard is not None and time.time() - self._heard[1] < 0.5

    @property
    def driving(self) -> bool:
        """It has a target to steer by, so `steer` may be called between the pictures."""
        return self.target is not None or self.touching

    def steer(self, now: float, heading: float | None, sonar: float | None = None) -> tuple[float, float]:
        """Track speeds towards where the target is by now; called more often than there are pictures."""
        cfg = self.cfg
        if self._hears(now, sonar):
            self.target_cm = self._heard[0]
            self._pace(sonar)
        elif self.touching:
            self._forward = 0.0
        if self._aim is None or heading is None:
            if self.target is None:
                return 0.0, 0.0
            off = -self._prev_error
        else:
            off = self._aim + self._aim_rate * min(0.3, now - self._aim_at) - heading
        if self._forward < 0:  # backing off: straight, nothing looks behind
            return self._forward, self._forward
        need = math.copysign(max(0.0, abs(off) - cfg.center_tolerance), off)
        w = cfg.steer_gain * need + (0.5 * self._aim_rate if need else 0.0)
        turn = w * (cfg.track_cm / 2) / (math.pi * cfg.wheel_cm / 360)  # left positive
        turn = max(-cfg.rotate_limit_dps, min(cfg.rotate_limit_dps, turn))
        forward = self._forward * max(0.15, 1 - abs(off) / 0.6)  # first turn, then drive
        return forward - turn, forward + turn

    def _search(self, now: float, turned: float, step_s: float) -> tuple[float, float]:
        cfg = self.cfg
        if self._target_seen_at and now - self._target_seen_at <= cfg.lost_after_s:
            return 0.0, 0.0
        if self.lost or not cfg.search_dps or not (self._target_seen_at or self.want[0] != "auto"):
            # nothing was followed yet, or it looked everywhere: wait, and take whoever fits
            if self.want[0] != "track":
                self._target_id = None
            self.state = "follow: lost it, waiting" if self.lost else "follow: searching"
            return 0.0, 0.0
        # by the wheels when they are known to turn, else by the clock
        rate = cfg.search_dps * 2 * math.pi * cfg.wheel_cm / 360 / cfg.track_cm
        self._searched += turned or rate * step_s
        if self._searched > 2.1 * math.pi:
            self.lost = True
            return 0.0, 0.0
        self.state = "follow: looking for it"
        side = 1 if self._prev_error >= 0 else -1  # towards where it left the picture
        return side * cfg.search_dps, -side * cfg.search_dps
