"""Decides track speeds: manual commands from the dashboard, or follow-the-target mode.

Follow mode is our first rover's PD controller, generalised from a green ball's radius to any
detection box: steer to keep the target centred, drive forward when it is far, hold when it
is at a comfortable distance, back off when it is too close. When the target is lost it turns towards
where it was last seen, one full turn, and then waits.

Who it follows (`set_target`): "auto" = the nearest farm animal, never a person; a label ("person",
"dog", "animal" = any animal); or one track, chosen by tapping it in the video. People are followed
only when somebody chose that.
"""

import math
import time

from rover.config import RoverConfig
from rover.vision import Det

DIRECTIONS = ("forward", "backward", "left", "right", "stop")
MISSIONS = ("patrol", "find", "home", "guard")  # rover/missions.py drives in these modes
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
    def __init__(self, cfg: RoverConfig):
        self.cfg = cfg
        self.mode = "idle"
        self._manual: tuple[float, float] = (0.0, 0.0)
        self._manual_at = 0.0
        self.want = ("auto", None)  # (kind, label or track id)
        self._target_id: int | None = None
        self._target_seen_at = 0.0
        self._prev_error = 0.0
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
        self._heading = self._step_at = None
        self.lost = False

    def set_target(self, kind: str = "auto", value: str | int | None = None) -> None:
        if kind == "label" and value not in TARGET_LABELS or kind not in ("auto", "label", "track"):
            raise ValueError(f"cannot follow {value or kind}")
        self.want = (kind, value if kind != "auto" else None)
        self._forget()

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
        }[direction]
        self._manual_at = now if now is not None else time.time()

    def mission_drive(self, left: float, right: float, now: float) -> None:
        """What the running mission wants; like manual commands it runs out after 0.5 s."""
        self._manual, self._manual_at = (left, right), now

    # ---------- control loop ----------
    def step(
        self, dets: list[Det], frame_w: int, frame_h: int, now: float, heading: float | None = None,
        sonar: float | None = None,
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
            return self.follow(dets, frame_w, frame_h, now, heading, sonar)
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

    def follow(self, dets, frame_w, frame_h, now, heading=None, sonar=None) -> tuple[float, float]:
        cfg = self.cfg
        target = self._pick(dets)
        self.target = target
        step_s = min(0.5, now - self._step_at) if self._step_at is not None else 0.0
        turned = 0.0
        if heading is not None:
            turned = abs(heading - self._heading) if self._heading is not None else 0.0
        self._heading, self._step_at = heading, now
        if target is None:
            return self._search(now, turned, step_s)
        self._target_id = target.track_id
        self._target_seen_at = now
        self._searched, self.lost = 0.0, False

        # steering: error in "legacy pixels" (the PD gains were tuned on a 320 px wide frame)
        error = (target.cx - frame_w / 2) / frame_w * 320
        turn = cfg.kp * error + cfg.kd * (error - self._prev_error)
        self._prev_error = error
        if abs(error) < cfg.center_tolerance * 320:
            turn = 0.0
        turn = max(-cfg.rotate_limit_dps, min(cfg.rotate_limit_dps, turn))

        size = target.height / frame_h
        self.target_cm = distance_of(target, frame_h)
        far, near, full = cfg.target_sizes.get(target.label, (cfg.target_far, cfg.target_near, cfg.target_full))
        if size > full:
            self.state = f"follow: {target.label} too close, backing off"
            return -cfg.follow_reverse_dps, -cfg.follow_reverse_dps
        if size > near or (sonar is not None and sonar < 60 and self.target_cm and self.target_cm < sonar + 50):
            self.state = f"follow: {target.label}, holding distance"
            forward = 0.0
        elif size > far:
            self.state = f"follow: {target.label}, approaching slowly"
            forward = cfg.follow_forward_dps * 0.5
        else:
            self.state = f"follow: {target.label}, approaching"
            forward = cfg.follow_forward_dps
        forward *= max(0.3, 1 - abs(error) / 160)  # slower while it has to turn a lot
        return forward + turn, forward - turn

    def _search(self, now: float, turned: float, step_s: float) -> tuple[float, float]:
        cfg = self.cfg
        if self._target_seen_at and now - self._target_seen_at <= cfg.lost_after_s:
            return 0.0, 0.0
        if self.lost or not cfg.search_dps or not (self._target_seen_at or self.want[0] == "label"):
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
