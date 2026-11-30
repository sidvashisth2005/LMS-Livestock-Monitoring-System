"""Landing guard: runs on the drone Pi next to the camera stream, on the same frames.

ArduPilot flies the drone the whole time; the guard only watches and asks for modes.
1. Landing-spot check: while landing (LAND / RTL / the LAND item of an AUTO mission) below
   `zone_alt_m`, the detector looks at the middle of the downward picture. A cow or person
   there = BLOCKED. With `allow_hold` the Pi asks the Pixhawk to stop (BRAKE), waits until the
   spot has been clear for `resume_after_s`, then asks for the mode it was in (LAND or AUTO) so
   the landing carries on by itself. On a weak battery it lands anyway (better than falling).
   Without `allow_hold` it only warns.
2. Landing pad: ArUco markers on a flat pad are found in the picture and their direction is sent
   to ArduPilot (LANDING_TARGET, ~10 Hz), so precision landing (PLND_ENABLED=1) steers onto it.
   A pad can carry a big marker (seen from high up) and a small one (seen in the last metres).
3. Touchdown record: how fast it came down and how hard it hit (g), rated OK / HARD / BAD.
Optionally it also keeps the autonomous mission uploaded (drone/mission.py).
"""

import logging
import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import cv2
import numpy as np

from drone.flight import IN_AIR, LANDING, TAKEOFF, Sample

log = logging.getLogger("drone.guard")

LANDING_MODES = {"LAND", "RTL", "SMART_RTL"}


@dataclass
class GuardConfig:
    zone_alt_m: float = 5.0  # start checking the landing spot below this height
    zone_frac: float = 0.5  # landing spot = this central fraction of the picture (width and height)
    blockers: frozenset = field(default_factory=lambda: frozenset({"cow", "person", "horse", "sheep", "dog", "cat"}))
    min_conf: float = 0.4
    zone_hz: float = 3.0  # detector runs at most this often (the pad keeps its own, faster rate)
    hold_min_alt_m: float = 1.5  # lower than this, finishing the landing is safer than stopping
    # 3S: below this, land anyway instead of waiting. Above BATT_LOW_VOLT (11.3), so the guard never
    # holds the drone up against ArduPilot's own battery failsafe LAND.
    hold_min_battery_v: float = 11.4
    resume_after_s: float = 3.0  # spot clear this long -> carry on landing
    max_holds: int = 3  # per approach
    alert_after_s: float = 60.0  # still blocked after this long -> "needs pilot"
    hfov_deg: float = 62.2  # Pi Camera v2 (v1: 53.5 x 41.4, v3: 66 x 41)
    vfov_deg: float = 48.8
    marker_ids: tuple = (0,)  # ArUco DICT_4X4_50 ids on the pad (e.g. (0, 1) big + small); () = no pad
    calib: str | None = None  # .npz with camera_matrix + dist_coeffs (optional, sharper angles)
    # touchdown verdicts
    ok_descent: float = 0.5  # m/s
    ok_g: float = 2.5
    hard_descent: float = 1.5
    hard_g: float = 4.0


def rate_touchdown(descent: float | None, peak_g: float | None, c: GuardConfig) -> str:
    """OK / HARD / BAD from the descent speed (m/s) and the impact (g). Also used by drone/log_report.py."""
    if descent is None and peak_g is None:
        return "UNKNOWN"
    if (descent or 0) > c.hard_descent or (peak_g or 0) > c.hard_g:
        return "BAD"
    if (descent or 0) > c.ok_descent or (peak_g or 0) > c.ok_g:
        return "HARD"
    return "OK"


def _flying(s: Sample) -> bool:
    if not s.armed:
        return False
    if s.landed_state is not None:
        return s.landed_state in (IN_AIR, TAKEOFF, LANDING)
    return s.alt is not None and s.alt > 0.5


class TouchdownMonitor:
    """Finds each touchdown in the flight data and rates it OK / HARD / BAD."""

    def __init__(self, cfg: GuardConfig):
        self.cfg = cfg
        self.buf: deque[Sample] = deque(maxlen=1000)  # ~20 s at 50 Hz
        self.was_flying = False
        self.ground_t: float | None = None

    def feed(self, s: Sample) -> dict | None:
        self.buf.append(s)
        if _flying(s):
            self.was_flying, self.ground_t = True, None
            return None
        if not self.was_flying:
            return None
        if self.ground_t is None:
            self.ground_t = s.t
        # the Pixhawk reports "on ground" about 1 s after contact; wait a moment for the impact data
        if not s.armed or s.t - self.ground_t >= 0.5:
            self.was_flying = False
            return self.record(self.ground_t)
        return None

    def record(self, t0: float) -> dict:
        before = [s for s in self.buf if t0 - 3.0 <= s.t <= t0]
        around = [s for s in self.buf if t0 - 3.0 <= s.t <= t0 + 0.5]
        downs = [-s.climb for s in before if s.climb is not None]
        gs = [s.accel_g for s in around if s.accel_g is not None]
        volts = [s.battery_v for s in around if s.battery_v is not None]
        descent = round(max(0.0, max(downs)), 2) if downs else None
        peak = round(max(gs), 2) if gs else None
        return {
            "ts": round(t0, 1),
            "descent_ms": descent,
            "peak_g": peak,
            "battery_v": round(min(volts), 2) if volts else None,
            "verdict": rate_touchdown(descent, peak, self.cfg),
        }


class PadFinder:
    """ArUco landing-pad markers. Print DICT_4X4_50 markers large: ~40 cm across is seen from about
    10 m with a Pi Camera; a small one (~10 cm) in the middle keeps it in view in the last metre."""

    def __init__(self, marker_ids):
        self.marker_ids = {int(i) for i in marker_ids}
        aruco = cv2.aruco
        d = aruco.getPredefinedDictionary(aruco.DICT_4X4_50)
        if hasattr(aruco, "ArucoDetector"):  # OpenCV 4.7+
            det = aruco.ArucoDetector(d, aruco.DetectorParameters())
            self._detect = det.detectMarkers
        else:  # older OpenCV (e.g. apt on the Pi)
            params = aruco.DetectorParameters_create()
            self._detect = lambda gray: aruco.detectMarkers(gray, d, parameters=params)

    def find(self, frame: np.ndarray) -> tuple[float, float, float] | None:
        """Centre x, centre y and side length (pixels) of the pad marker, or None.
        Several pad markers in view: the biggest one wins (most precise). High up only the big
        marker is readable; in the last metre it fills/leaves the picture and the small one takes over.
        Print the small one right next to the big one, so the switch moves the target only a little."""
        corners, ids, _ = self._detect(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
        if ids is None:
            return None
        found = []
        for c, i in zip(corners, ids.flatten(), strict=True):
            if int(i) in self.marker_ids:
                pts = c.reshape(4, 2)
                side = float(np.mean(np.linalg.norm(pts - np.roll(pts, 1, axis=0), axis=1)))
                cx, cy = pts.mean(axis=0)
                found.append((float(cx), float(cy), side))
        return max(found, key=lambda f: f[2]) if found else None


class Lens:
    """Pixel -> angle from the optical axis. With a calibration file (camera_matrix, dist_coeffs
    from a chessboard/ChArUco calibration) lens distortion is removed; without one the field of
    view is used (pinhole: angle = atan(offset / focal length), fine for the Pi Camera's lens)."""

    def __init__(self, cfg: GuardConfig):
        self.cfg = cfg
        self.K = self.D = None
        if cfg.calib:
            data = np.load(cfg.calib)
            self.K, self.D = data["camera_matrix"], data["dist_coeffs"]

    def angles(self, cx: float, cy: float, w: int, h: int) -> tuple[float, float]:
        """Radians: x + = right of centre, y + = below centre (towards the back of the drone when
        the top of the picture faces forward: ArduPilot's default precision-landing orientation)."""
        if self.K is not None:
            p = cv2.undistortPoints(np.array([[[cx, cy]]], np.float64), self.K, self.D)[0, 0]
            return math.atan(p[0]), math.atan(p[1])
        fx = (w / 2) / math.tan(math.radians(self.cfg.hfov_deg) / 2)
        fy = (h / 2) / math.tan(math.radians(self.cfg.vfov_deg) / 2)
        return math.atan((cx - w / 2) / fx), math.atan((cy - h / 2) / fy)


def pad_angles(cx: float, cy: float, w: int, h: int, cfg: GuardConfig) -> tuple[float, float]:
    return Lens(cfg).angles(cx, cy, w, h)


class LandingGuard:
    def __init__(
        self,
        link,
        detector=None,
        allow_hold: bool = False,
        cfg: GuardConfig | None = None,
        hz: float = 15,
        mission=None,
    ):
        self.link = link
        self.detector = detector
        self.allow_hold = allow_hold
        self.cfg = cfg or GuardConfig()
        self.mission = mission  # drone.mission.MissionManager or None
        self.pad = PadFinder(self.cfg.marker_ids) if self.cfg.marker_ids else None
        self.lens = Lens(self.cfg)
        self.monitor = TouchdownMonitor(self.cfg)
        self.lock = threading.Lock()
        self._frame: tuple[float, np.ndarray] | None = None  # (capture time, frame) for the pad
        self._zone_frame: np.ndarray | None = None  # newest frame for the detector thread
        self.landing = False
        self.zone = "off" if detector is None else "idle"  # off | idle | clear | blocked
        self.zone_what: list[str] = []
        self.zone_boxes: list[tuple] = []
        self._zone_t = 0.0  # when the zone result was made
        self._clear_since: float | None = None
        self.marker: dict | None = None
        self.held = False
        self._hold_started = 0.0
        self._resume_mode: str | None = None
        self._holds = 0
        self.alert: str | None = None
        self.landings: deque[dict] = deque(maxlen=20)
        self.period = 1.0 / hz
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self._zone_thread = None
        if detector is not None:
            self._zone_thread = threading.Thread(target=self._zone_loop, daemon=True)
            self._zone_thread.start()

    # ---------- frames from the camera stream ----------
    def offer(self, frame: np.ndarray) -> None:
        f = frame.copy()
        with self.lock:
            self._frame = (time.time(), f)
            self._zone_frame = f

    def _take_frame(self) -> tuple[float, np.ndarray] | None:
        with self.lock:
            f, self._frame = self._frame, None
            return f

    # ---------- loops ----------
    def _loop(self) -> None:
        while self._running:
            t = time.time()
            try:
                self.step()
            except Exception:
                log.exception("landing guard error")
            time.sleep(max(0.0, self.period - (time.time() - t)))

    def _zone_loop(self) -> None:
        """The detector is slow on a Pi (0.1-0.5 s), so it runs here and never delays the pad."""
        while self._running:
            t = time.time()
            try:
                self.zone_step()
            except Exception:
                log.exception("landing spot check error")
            time.sleep(max(0.0, 1.0 / self.cfg.zone_hz - (time.time() - t)))

    def _is_landing(self, snap: Sample) -> bool:
        if not (self.link.connected and snap.armed):
            return False
        if snap.mode in LANDING_MODES or snap.landed_state == LANDING:
            return True
        return snap.mode == "AUTO" and self.mission is not None and self.mission.is_landing(self.link.mission_seq)

    def _watching(self, snap: Sample) -> bool:
        """Check the spot while landing low, and while holding over a blocked spot."""
        holding = self.held and snap.mode == "BRAKE"
        low = snap.alt is not None and snap.alt < self.cfg.zone_alt_m
        return holding or (self._is_landing(snap) and low)

    def zone_step(self) -> None:
        snap = self.link.snapshot()
        if self.detector is None or not self._watching(snap):
            return
        with self.lock:
            frame, self._zone_frame = self._zone_frame, None
        if frame is None:
            return
        zone, what, boxes = self._check_zone(frame)
        now = time.time()
        with self.lock:
            self.zone, self.zone_what, self.zone_boxes, self._zone_t = zone, what, boxes, now
            if zone == "clear":
                self._clear_since = self._clear_since or now
            else:
                self._clear_since = None

    def step(self) -> None:
        for s in self.link.drain_samples():
            rec = self.monitor.feed(s)
            if rec:
                self.landings.appendleft(rec)
                log.info("touchdown: %s", rec)
        snap = self.link.snapshot()
        if self.mission is not None:
            self.mission.step(snap)
        c = self.cfg
        now = time.time()
        if not snap.armed or (snap.alt is not None and snap.alt > c.zone_alt_m + 1):
            self._holds = 0  # a new approach
        if self.held and snap.mode != "BRAKE":
            self.held, self.alert = False, None  # resumed, or the pilot took over: hands off
        landing = self._is_landing(snap)
        with self.lock:
            if not self._watching(snap) or now - self._zone_t > 2.0:
                # stale or not looking: forget the old result
                self.zone = "off" if self.detector is None else "idle"
                self.zone_what, self.zone_boxes, self._clear_since = [], [], None
            zone, what, clear_since = self.zone, list(self.zone_what), self._clear_since
        if self.held:
            self._while_holding(snap, zone, clear_since, now)
        elif landing and zone == "blocked":
            self._maybe_hold(snap, what, now)
        # landing pad: as fast as frames come (ArduPilot wants >= 2 Hz, better 10+)
        marker = None
        item = self._take_frame() if (landing or self.held) else None
        if item is not None and self.pad is not None:
            t_cap, frame = item
            h, w = frame.shape[:2]
            found = self.pad.find(frame)
            if found:
                cx, cy, side = found
                ax, ay = self.lens.angles(cx, cy, w, h)
                if landing:
                    self.link.send_landing_target(ax, ay, t_cap)
                marker = {"x": cx, "y": cy, "side": side, "angle_x": round(ax, 3), "angle_y": round(ay, 3)}
        with self.lock:
            self.landing = landing
            if item is not None or not (landing or self.held):
                self.marker = marker

    def zone_rect(self, w: int, h: int) -> tuple[int, int, int, int]:
        f = self.cfg.zone_frac
        return int(w * (1 - f) / 2), int(h * (1 - f) / 2), int(w * (1 + f) / 2), int(h * (1 + f) / 2)

    def _check_zone(self, frame):
        h, w = frame.shape[:2]
        zx1, zy1, zx2, zy2 = self.zone_rect(w, h)
        what, boxes = [], []
        for d in self.detector.detect(frame):
            if d.label not in self.cfg.blockers or d.confidence < self.cfg.min_conf:
                continue
            x1, y1, x2, y2 = d.box
            if x1 < zx2 and x2 > zx1 and y1 < zy2 and y2 > zy1:  # overlaps the landing spot
                what.append(d.label)
                boxes.append(tuple(map(int, d.box)))
        return ("blocked" if what else "clear"), sorted(set(what)), boxes

    def _maybe_hold(self, snap: Sample, what: list[str], now: float) -> None:
        c = self.cfg
        if not self.allow_hold:
            self.alert = f"landing spot blocked ({', '.join(what)}): warn only"
            return
        if self._holds >= c.max_holds:
            self.alert = "landing spot keeps getting blocked: pilot, take over"
            return
        if snap.alt is None or snap.alt < c.hold_min_alt_m:
            return  # too low: finishing the landing is safer
        if snap.battery_v is not None and snap.battery_v < c.hold_min_battery_v:
            self.alert = f"landing spot blocked ({', '.join(what)}) but battery is low: landing anyway"
            return
        resume = snap.mode
        if self.link.hold():
            self.held, self._hold_started, self._resume_mode = True, now, resume
            self._holds += 1
            self.alert = f"holding: {', '.join(what)} on the landing spot"
            log.warning("landing spot blocked by %s: holding, will resume %s when clear", what, resume)

    def _while_holding(self, snap: Sample, zone: str, clear_since: float | None, now: float) -> None:
        c = self.cfg
        low_battery = snap.battery_v is not None and snap.battery_v < c.hold_min_battery_v
        if (zone == "clear" and clear_since and now - clear_since >= c.resume_after_s) or low_battery:
            why = "battery low, landing anyway" if low_battery else "spot clear"
            if self._resume_mode and self.link.set_mode(self._resume_mode):
                log.warning("%s: resuming %s", why, self._resume_mode)
                self.held, self.alert = False, None
                with self.lock:
                    self._clear_since = None
            return
        if now - self._hold_started > c.alert_after_s:
            self.alert = "landing spot still blocked: pilot, take over"

    # ---------- output ----------
    def draw(self, frame: np.ndarray) -> np.ndarray:
        """Landing spot, pad and flight line on the streamed picture."""
        if not self.link.connected:
            return frame
        snap = self.link.snapshot()
        h, w = frame.shape[:2]
        with self.lock:
            landing, zone, what, boxes, marker = self.landing, self.zone, self.zone_what, self.zone_boxes, self.marker
        if landing or self.held:
            color = (0, 0, 255) if zone == "blocked" else (0, 200, 0) if zone == "clear" else (200, 200, 200)
            x1, y1, x2, y2 = self.zone_rect(w, h)
            cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
            for b in boxes:
                cv2.rectangle(frame, b[:2], b[2:], (0, 0, 255), 2)
            if marker:
                c = (int(marker["x"]), int(marker["y"]))
                cv2.drawMarker(frame, c, (255, 200, 0), cv2.MARKER_CROSS, int(max(20, marker["side"])), 2)
        parts = [snap.mode or "?"]
        if snap.alt is not None:
            parts.append(f"{snap.alt:.1f} m")
        if snap.climb is not None:
            parts.append(f"{snap.climb:+.1f} m/s")
        if snap.battery_v is not None:
            parts.append(f"{snap.battery_v:.1f} V")
        if zone in ("clear", "blocked"):
            parts.append("spot " + ("BLOCKED: " + ", ".join(what) if zone == "blocked" else "clear"))
        if self.held:
            parts.append("HOLDING")
        text = "   ".join(parts)
        cv2.rectangle(frame, (0, h - 24), (w, h), (0, 0, 0), -1)
        cv2.putText(frame, text, (8, h - 7), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)
        return frame

    def status(self) -> dict:
        snap = self.link.snapshot()
        with self.lock:
            return {
                "link": self.link.connected,
                "mode": snap.mode,
                "armed": snap.armed,
                "alt_m": None if snap.alt is None else round(snap.alt, 2),
                "climb_ms": None if snap.climb is None else round(snap.climb, 2),
                "battery_v": None if snap.battery_v is None else round(snap.battery_v, 2),
                "landing": self.landing,
                "zone": self.zone,
                "zone_what": self.zone_what,
                "held": self.held,
                "allow_hold": self.allow_hold,
                "alert": self.alert,
                "pad_seen": self.marker is not None,
                "mission": self.mission.status() if self.mission is not None else None,
                "landings": list(self.landings),
            }

    def close(self) -> None:
        self._running = False
        self._thread.join(timeout=2)
        if self._zone_thread is not None:
            self._zone_thread.join(timeout=2)
