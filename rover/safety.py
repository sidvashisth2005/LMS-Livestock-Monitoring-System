"""Last word on every motor command: obstacle stop, person stop, low battery stop.

The EV3 ultrasonic returns "no echo" (None here) both when nothing is in range and when an
object is closer than ~3 cm. On the bench a hand at 3.6 cm read 255 on the next sample.
So "no echo" right after a close reading counts as blocked, not as a clear path.

People and animals only matter when they are in the way; somebody sitting beside it does not stop the
rover. In the way means: the ultrasonic confirms who the camera sees there, near or coming closer
(rover/beings.py tells which). One exception, because clothes can swallow the ultrasonic's sound: a
person exactly in the middle of the picture who fills `person_stop_frac` of its height. The one it follows,
while the ultrasonic hears them, only counts as an obstacle: no nearer than `stop_distance_cm`.
"""

from rover.config import RoverConfig


class Safety:
    def __init__(self, cfg: RoverConfig):
        self.cfg = cfg
        self.distance: float | None = None
        self._last_valid: tuple[float, float] | None = None  # (cm, ts)
        self.person_close = False  # a person, or an animal, is too close to drive towards
        self.who = "person"
        self._held = False
        self._pictures = 0  # how many more without anybody near before it drives on
        self.reason: str | None = None

    def update(self, distance_cm: float | None, now: float) -> None:
        self.distance = distance_cm
        if distance_cm is not None:
            self._last_valid = (distance_cm, now)
            # a little more room to go on than to stop, or it would twitch at the limit
            self._held = distance_cm < self.cfg.stop_distance_cm + (4 if self._held else 0)

    def update_people(
        self, dets, frame_h: int, in_front: str | None = None, frame_w: int = 640, heard: bool = False
    ) -> None:
        """Pass this frame's detections. `in_front`: the label of somebody the camera and the ultrasonic
        together found too close. `heard`: the ultrasonic is on the one it follows, in the middle."""
        mid = frame_w / 2
        person = any(
            self.cfg.person_stop_frac > 0
            and not heard
            and d.label == "person"
            and d.confidence >= self.cfg.person_min_conf
            and d.height / frame_h >= self.cfg.person_stop_frac
            and d.box[0] < mid < d.box[2]
            and abs(d.cx - mid) < 0.15 * frame_w
            for d in dets
        )
        if person or in_front:
            self.who, self._pictures = "person" if person else in_front, 3
        else:
            self._pictures = max(0, self._pictures - 1)
        self.person_close = self._pictures > 0

    def blocked(self, now: float) -> bool:
        stop = self.cfg.stop_distance_cm
        if self.distance is not None:
            return self._held
        if self._last_valid is None:
            return False
        cm, ts = self._last_valid
        return cm < 2 * stop and now - ts < self.cfg.close_echo_window_s

    def filter(self, left: float, right: float, now: float, battery_v: float | None) -> tuple[float, float]:
        """Return the command that is safe to send right now and set `reason` if it was changed."""
        self.reason = None
        if battery_v is not None and battery_v < self.cfg.battery_min_v:
            self.reason = f"battery low ({battery_v:.1f} V)"
            return 0.0, 0.0
        forward = (left + right) / 2
        if forward > 0 and (self.blocked(now) or self.person_close):
            turn = (left - right) / 2  # keep turning (to steer away); drop the forward part
            self.reason = f"{self.who} close" if self.person_close else "obstacle ahead"
            return turn, -turn
        return left, right
