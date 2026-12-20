"""Rover server: camera + detection + follow controller + safety, with an HTTP API.

On the Pi:     python -m rover.server --camera picamera2 --detector yolo:ml/detection/models/coco_yolo11n.onnx
On a laptop:   python -m rover.server --mock --camera webcam      (or --camera synthetic)

Endpoints (the dashboard reaches them through the backend's /api/rover proxy):
  GET  /status        mode, distance, battery, motor speeds, what the camera sees
  POST /control       {"direction": "forward|backward|left|right|stop|forward-left|...", "speed": 0-100}
  POST /mode          {"mode": "idle|manual|follow"}
  POST /target        {"label": "person|cow|dog|animal|..."} or {"track": id from /status who}
                      or {"x": 0-1, "y": 0-1} (tapped in the video) or {} = auto
  POST /mission       {"name": "patrol|find|home|guard", "options": {...}} (rover/missions.py; also scan, calibrate)
  POST /home          this spot is home from now on
  GET  /map           position, path driven, map, people and animals, goal, where the belt seems to be
  GET  /events        what it did and saw by itself; /photos/{id}.jpg
  GET  /stream.mjpg   annotated camera stream
  GET  /snapshot.jpg  one annotated frame
  POST /mock          {"distance_cm": 12, "battery_v": 11} (only with --mock, for testing safety)
  POST /power-off     stop the motors and shut the Pi down cleanly (dashboard "Stop" button)
"""

import argparse
import base64
import hmac
import logging
import math
import os
import subprocess
import threading
import time
from collections import deque
from contextlib import asynccontextmanager

import cv2
import numpy as np
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from common import topics
from common.broker_link import keep_connected
from common.schemas import Detection, DetectionsMsg, RoverEventMsg, RoverStatusMsg, VitalsMsg
from rover import calibrate
from rover.beings import Beings
from rover.belt_radio import BeltRadio, MockRadio
from rover.config import RoverConfig
from rover.controller import DIRECTIONS, MISSIONS, Controller
from rover.drivers.brickpi import BrickPiHardware, MockHardware
from rover.drivers.camera import open_camera
from rover.mapping import Grid
from rover.missions import KINDS, Mission
from rover.planner import PlannerNavigator, PolicyNavigator
from rover.pose import Odometry
from rover.safety import Safety
from rover.vision import IouTracker, annotate, make_detector

log = logging.getLogger("rover")


class Rover:
    def __init__(self, cfg: RoverConfig, camera: str, detector: str, mock: bool, mqtt_client=None):
        self.cfg = cfg
        self.mock = mock
        self.hw = MockHardware(cfg) if mock else BrickPiHardware(cfg)
        self.camera = open_camera(camera)
        self._no_picture_at = 0.0
        self.detector = make_detector(detector)
        self.tracker = IouTracker()
        self.controller = Controller(cfg)
        self.safety = Safety(cfg)
        self.odo = Odometry(cfg)
        self.grid = Grid(cfg.size_cm / 2 - 3)
        self.beings = Beings(cfg)
        self.nav = PolicyNavigator(cfg) if cfg.navigator == "learned" else PlannerNavigator(cfg, self.grid)
        self.radio = MockRadio(self.odo.get) if mock else BeltRadio()
        self.mission: Mission | None = None
        self.last_mission: dict | None = None
        self.goal: tuple[float, float] | None = None
        self.belt_at: tuple[float, float, float] | None = None
        self.trail: deque = deque(maxlen=400)  # where it has been, every 5 cm
        self.events: deque = deque(maxlen=50)
        self.photos: dict[int, bytes] = {}
        self._event_id = 0
        self._activity: dict[str, deque] = {}  # belt -> (reading's time, movement in g)
        self.detour: tuple[tuple[float, float], float] | None = None  # (way round to, give up at)
        self._frame_heading: float | None = None
        self._expect, self._moved, self._window = [0.0, 0.0], [0.0, 0.0], 0.0
        self._tick_at = self._smooth_at = time.time()
        self.mqtt = mqtt_client
        if mqtt_client is not None:
            mqtt_client.message_callback_add(topics.COLLAR_VITALS_SUB, self._on_vitals)
        self.lock = threading.Lock()  # guards controller commands vs the loop
        self.left = self.right = 0.0
        self.battery: float | None = None
        # latest detections from the vision thread (guarded by vlock)
        self.vlock = threading.Lock()
        self.dets = []
        self.frame_hw = (480, 640)
        self.dets_seq = 0
        self.dets_heading = 0.0  # where the rover pointed when that picture was taken
        self._raw = (0.0, 0.0)  # controller output before safety
        self._raw_seq = -1
        self.jpeg: bytes | None = None
        self.photo: bytes | None = None  # last picture with somebody in it, without the boxes
        self.frame_cond = threading.Condition()
        self.loop_fps = 0.0
        self.vision_fps = 0.0
        self._wake = threading.Event()  # a new command or new detections: run the control loop now
        self._running = True
        # Motors and camera run apart: YOLO takes ~120 ms a frame on the Pi 4, and a dashboard
        # command must not wait for it. The control loop runs at loop_hz and wakes on commands.
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._vision = threading.Thread(target=self._vision_loop, daemon=True)
        self.radio.start()
        self._thread.start()
        self._vision.start()

    def wake(self) -> None:
        self._wake.set()

    # ---------- loop ----------
    def _loop(self) -> None:
        period = 1.0 / self.cfg.loop_hz
        last_battery = last_status = 0.0
        count, t_fps = 0, time.time()
        while self._running:
            t = time.time()
            try:
                self._tick(t, last_battery_due=t - last_battery > 2.0)
                if t - last_battery > 2.0:
                    last_battery = t
                if t - last_status >= self.cfg.status_publish_s:
                    self._publish_status(t)
                    last_status = t
            except Exception:
                log.exception("control loop error; stopping motors")
                self.hw.stop()
                self.left = self.right = 0.0
            count += 1
            if t - t_fps >= 2:
                self.loop_fps = count / (t - t_fps)
                count, t_fps = 0, t
            self._wake.wait(max(0.0, period - (time.time() - t)))
            self._wake.clear()

    def _tick(self, now: float, last_battery_due: bool) -> None:
        if last_battery_due:
            self.battery = self.hw.battery_v()
        sonar = self.hw.distance_cm()
        self.safety.update(sonar, now)
        self._where(now, sonar)
        with self.vlock:
            dets, (h, w), seq, seen_from = self.dets, self.frame_hw, self.dets_seq, self.dets_heading
        with self.lock:
            # follow mode decides once per picture and steers in between; manual and idle are
            # evaluated every tick so commands and the watchdog act at once
            if self.controller.mode != "follow" or seq != self._raw_seq:
                self._raw = self.controller.step(
                    dets, w, h, now, self.odo.heading, sonar, seen_from, self.beings.distances()
                )
                self._raw_seq = seq
            elif self.controller.driving:
                self._raw = self.controller.steer(now, self.odo.heading, sonar)
            left, right = self._raw
            if self.controller.mode == "follow":
                left, right = self.go_round(self.controller, left, right, w, sonar, now)
            elif self.controller.mode != "find":  # the find mission calls go_round itself
                self.detour = None
        if left + right > 0 and sonar is not None:  # slow down on the way to an obstacle, not only at it
            ahead, turn = (left + right) / 2, (right - left) / 2
            brake = 12 if self.controller.mode != "follow" else 24
            ahead = min(ahead, max(60.0, brake * (sonar - self.cfg.stop_distance_cm)))
            left, right = ahead - turn, ahead + turn
        left, right = self._smooth(left, right, now)
        left, right = self.safety.filter(left, right, now, self.battery)
        cap = self.cfg.follow_max_dps if self.controller.mode == "follow" else self.cfg.max_dps
        if (top := max(abs(left), abs(right))) > cap:  # scale both, so a curve stays the same curve
            left, right = left * cap / top, right * cap / top
        left, right = max(-cap, min(cap, left)), max(-cap, min(cap, right))
        if left == 0 and right == 0:
            self.hw.stop()
        else:
            self.hw.drive(left, right)
        self.left, self.right = left, right

    def _smooth(self, left: float, right: float, now: float) -> tuple[float, float]:
        """Towards the wanted speeds without a jerk, both tracks in step so that it does not swerve."""
        dt, self._smooth_at = min(0.1, now - self._smooth_at), now
        faster = abs(left) + abs(right) > abs(self.left) + abs(self.right)
        step = (self.cfg.ramp_dps_s if faster else self.cfg.brake_dps_s) * dt
        change = max(abs(left - self.left), abs(right - self.right))
        if change <= step:
            return left, right
        k = step / change
        return self.left + (left - self.left) * k, self.right + (right - self.right) * k

    def _where(self, now: float, sonar: float | None) -> None:
        """Position, map, and whether the motors do what they are told."""
        turned = self.odo.update(self.hw.wheel_degrees())
        pose = self.odo.get()
        if self.hw.ultrasonic_ok():
            self.grid.sonar(pose, sonar, now, self.controller.touching or self.beings.echo_of(pose, sonar, now))
            target = self.controller.target
            self.grid.living = self.beings.places(skip=target.track_id if target else None)
            if not isinstance(self.nav, PlannerNavigator):
                self.nav.observe(pose, sonar, now)
        if not self.trail or math.hypot(pose[0] - self.trail[-1][0], pose[1] - self.trail[-1][1]) > 5:
            self.trail.append((round(pose[0]), round(pose[1])))
        dt, self._tick_at = now - self._tick_at, now
        for i, sent in enumerate((self.left, self.right)):
            self._expect[i] += abs(sent) * dt
            self._moved[i] += turned[i] * math.copysign(1, sent) if sent else 0.0
        if now - self._window >= 1.5:
            stuck = [s for i, s in enumerate(("left", "right")) if self._moved[i] < 0.2 * self._expect[i] > 20]
            self._expect, self._moved, self._window = [0.0, 0.0], [0.0, 0.0], now
            if stuck and self.controller.mode in ("follow", *MISSIONS):
                with self.lock:
                    self.controller.set_mode("idle")
                self.event("stopped", f"The {' and '.join(stuck)} motor does not turn as told: stopped", photo=False)

    def go_round(
        self, c: Controller, left: float, right: float, w: int, sonar: float | None, now: float
    ) -> tuple[float, float]:
        """Following with something between the rover and its target: drive around it."""
        pose = self.odo.get()
        if not (self.cfg.calibrated or self.mock):
            self.detour = None
            return left, right
        if self.detour is None:
            hidden = sonar is not None and sonar < self.cfg.stop_distance_cm + 35
            if not (hidden and left + right > 0 and c.target is not None and (c.target_cm or 0) > sonar + 60):
                return left, right
            at = pose[2] - math.atan((c.target.cx - w / 2) / self._focal(w))
            far = min(c.target_cm - 80, 200)
            self.detour = ((pose[0] + far * math.cos(at), pose[1] + far * math.sin(at)), now + 12)
            self.nav.reset()
        to, until = self.detour
        self.goal = to
        if now > until or math.hypot(to[0] - pose[0], to[1] - pose[1]) < 15:
            self.detour = None
            c._searched, c.lost = 0.0, False  # look for it from here
            return 0.0, 0.0
        c.state = "follow: going round something"
        return self.odo.wheels_for(*self.nav.steer(pose, to, sonar, now))

    def _focal(self, w: int) -> float:
        return w / 2 / math.tan(math.radians(self.cfg.hfov_deg) / 2)

    def _vision_loop(self) -> None:
        count, t_fps = 0, time.time()
        while self._running:
            started = time.time()
            try:
                self._vision_step()
            except Exception:
                log.exception("vision loop error")
                time.sleep(0.5)
            count += 1
            if self.controller.mode == "idle":  # detecting flat out heats a Pi 4 to 76 C for nothing
                time.sleep(max(0.0, 0.25 - (time.time() - started)))
            t = time.time()
            if t - t_fps >= 2:
                self.vision_fps = count / (t - t_fps)
                count, t_fps = 0, t

    def _no_picture(self, now: float) -> None:
        """No fresh camera picture: forget what it last saw, so follow mode stops instead of steering
        at an old picture, and show that on the stream (which also keeps the stream alive)."""
        with self.vlock:
            self.dets = []
            self.dets_seq += 1
        self.safety.update_people([], 1)
        self.beings.clear()
        if now - self._no_picture_at < 1.0:
            return
        self._no_picture_at = now
        blank = np.zeros((480, 640, 3), np.uint8)
        ok, jpg = cv2.imencode(".jpg", annotate(blank, [], None, ["NO CAMERA PICTURE", "trying again"]))
        if ok:
            with self.frame_cond:
                self.jpeg = jpg.tobytes()
                self.frame_cond.notify_all()

    def _vision_step(self) -> None:
        frame = self.camera.read()
        if frame is None:
            self._no_picture(time.time())
            time.sleep(0.05)
            return
        h, w = frame.shape[:2]
        # of this picture, not of when the detector is ready
        pose, sonar = self.odo.get(), self.safety.distance
        before, self._frame_heading = self._frame_heading, pose[2]
        shift = math.tan(max(-1.0, min(1.0, pose[2] - before))) * self._focal(w) if before is not None else 0.0
        self.tracker.pinned = self.controller.followed()
        dets = self.tracker.update(self.detector.detect(frame), frame, time.time(), shift)
        now = time.time()
        self.beings.update(dets, (h, w), self._focal(w), pose, sonar, now)
        c = self.controller
        heard = c.mode == "follow" and c.driving and c.hears
        near = None
        if not (heard and c.touching):
            near = self.beings.too_close(self.odo.get(), now, c.followed() if heard else None)
        self.safety.update_people(dets, h, near, w, heard)
        with self.vlock:
            self.dets, self.frame_hw, self.dets_heading = dets, (h, w), pose[2]
            self.dets_seq += 1
        if self.controller.mode == "follow":
            self._wake.set()  # steer on the new detections right away
        if dets and self.mqtt is not None:
            self._publish_detections(time.time(), w, h, dets)
        lines = [
            f"{self.controller.mode.upper()}  {self.controller.state}",
            f"L {self.left:+.0f}  R {self.right:+.0f} dps   dist "
            + ("--" if self.safety.distance is None else f"{self.safety.distance:.0f} cm"),
        ]
        if self.safety.reason:
            lines.append(f"STOP: {self.safety.reason}")
        clean = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])[1] if dets else None
        out = annotate(frame, dets, self.controller.target, lines)
        self.photo = clean.tobytes() if clean is not None else None
        ok, jpg = cv2.imencode(".jpg", out, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ok:
            with self.frame_cond:
                self.jpeg = jpg.tobytes()
                self.frame_cond.notify_all()

    # ---------- missions ----------
    def start_mission(self, name: str, options: dict | None = None) -> None:
        if name not in KINDS:
            raise ValueError(f"mission must be one of {tuple(KINDS)}")
        mission = KINDS[name](self, options or {})
        if why := mission.refuse():
            raise RuntimeError(why)
        with self.lock:
            self.controller.set_target("auto")
            self.controller.set_mode(name)
            self.mission, self.goal, self.belt_at = mission, None, None
        mission.start()

    def tap(self, x: float, y: float) -> str:
        """Follow whoever is at this place in the picture (0-1 from the top left)."""
        with self.vlock:
            dets, (h, w) = list(self.dets), self.frame_hw
        px, py = x * w, y * h
        hit = [d for d in dets if d.box[0] - 8 <= px <= d.box[2] + 8 and d.box[1] - 8 <= py <= d.box[3] + 8]
        if not hit:
            raise ValueError("nobody recognised there")
        d = min(hit, key=lambda d: (d.box[2] - d.box[0]) * d.height)
        with self.lock:
            self.controller.set_target("track", d.track_id)
        return d.label

    def follow_track(self, track_id: int) -> str:
        """Follow this one from now on, and nobody else."""
        t = self.tracker.tracks.get(track_id)
        if t is None:
            raise ValueError("that one is gone")
        b, (x, y, heading) = self.beings.known.get(track_id), self.odo.get()
        side = -math.sin(math.atan2(b.y - y, b.x - x) - heading) if b else 0.0
        with self.lock:
            self.controller.set_target("track", track_id, side)
        return f"{t.label} {t.num}" if t.num else t.label

    def who(self) -> list[dict]:
        """Everybody in the picture, for choosing whom to follow; also the one it follows while that is hidden."""
        now, followed, out = time.time(), self.controller.followed(), []
        for k, t in list(self.tracker.tracks.items()):
            in_view = now - t.seen_at < 1.0
            if t.num and (in_view or k == followed):
                b = self.beings.known.get(k)
                out.append(
                    {"id": k, "name": f"{t.label} {t.num}", "in_view": in_view, "followed": k == followed,
                     "cm": round(b.cm) if b and in_view else None,
                     "by_sonar": k == followed and self.controller.touching}
                )  # fmt: skip
        return sorted(out, key=lambda p: p["name"])

    def radio_fast(self, on: bool) -> None:
        self.radio.fast = on

    def tracker_reset(self) -> None:
        self.tracker = IouTracker()

    def event(self, kind: str, text: str, photo: bool = True, send: bool = True) -> None:
        """Note it for the dashboard, and (send) tell the laptop, which passes it on to Telegram."""
        picture = (self.photo or self.jpeg) if photo else None
        self._event_id += 1
        self.events.append(
            {"id": self._event_id, "ts": time.time(), "kind": kind, "text": text, "photo": picture is not None}
        )
        if picture is not None:
            self.photos[self._event_id] = picture
            for old in sorted(self.photos)[:-20]:
                del self.photos[old]
        log.info("event %s: %s", kind, text)
        if send and self.mqtt is not None:
            msg = RoverEventMsg(
                rover_id=self.cfg.rover_id, kind=kind, text=text[:300],
                photo=base64.b64encode(picture).decode() if picture else None,
            )  # fmt: skip
            self.mqtt.publish(topics.rover_event(self.cfg.rover_id), msg.model_dump_json(), qos=1)

    def _on_vitals(self, _client, _userdata, message) -> None:
        try:
            v = VitalsMsg.model_validate_json(message.payload)
        except ValueError:
            return
        if v.activity is not None:
            self._activity.setdefault(v.animal_id, deque(maxlen=20)).append((v.ts, v.activity))

    def belt_activity(self, belt: str, since: float) -> float | None:
        """Mean movement (g) the belt reported for the time after `since`."""
        got = [a for ts, a in list(self._activity.get(belt, ())) if ts >= since + 3]  # each covers the 5 s before it
        return sum(got) / len(got) if got else None

    def map(self) -> dict:
        x, y, heading = self.odo.get()
        return {
            "x": round(x), "y": round(y), "heading": round(math.degrees(heading)), "size_cm": self.cfg.size_cm,
            "trail": list(self.trail), "obstacles": self.grid.obstacles(), "goal": self.goal,
            "picture": self.grid.picture(), "sonar": self.safety.distance, "view_deg": self.cfg.hfov_deg,
            "beings": [
                {"id": k, "label": b.label, "x": round(b.x), "y": round(b.y), "cm": round(b.cm),
                 "measured": b.measured, "coming": self.beings.coming(b), "age": round(time.time() - b.seen_at, 1)}
                for k, b in self.beings.known.items()
            ],
            "path": [(round(a), round(b)) for a, b in getattr(self.nav, "path", [])],
            "belt": [round(v) for v in self.belt_at] if self.belt_at else None, "calibrated": self.cfg.calibrated,
        }  # fmt: skip

    def set_home(self) -> None:
        self.odo.set_home()
        self.grid.clear()
        self.trail.clear()
        self.beings.clear()
        self.goal = self.belt_at = None
        self.nav.reset()

    def calibrated(self, wheel_cm: float, track_cm: float) -> None:
        """New wheel measurements: everything drawn so far had the wrong scale, so start again from here."""
        with self.lock:
            self.cfg.wheel_cm, self.cfg.track_cm, self.cfg.calibrated = wheel_cm, track_cm, True
            self.odo.measure(self.cfg)
            self.set_home()
        calibrate.save(wheel_cm, track_cm)
        log.info("calibrated: wheel %.2f cm, track %.2f cm", wheel_cm, track_cm)

    def in_front(self) -> dict | None:
        b = self.beings.in_the_way(self.odo.get(), time.time())
        return {"label": b.label, "cm": round(b.cm), "coming": self.beings.coming(b)} if b else None

    # ---------- MQTT ----------
    def status(self) -> dict:
        return {
            **RoverStatusMsg(
                rover_id=self.cfg.rover_id,
                mode=self.controller.mode,
                battery=self.battery,
                distance_cm=self.safety.distance,
                blocked=self.safety.reason is not None or self.safety.blocked(time.time()) or self.safety.person_close,
                left_dps=round(self.left, 1),
                right_dps=round(self.right, 1),
            ).model_dump(),
            "state": self.controller.state,
            "safety": self.safety.reason,
            "camera": self.camera.name,
            "detector": self.detector.name,
            "targets": sum(1 for d in self.dets if d.label != "person"),
            "seen": {label: sum(1 for d in self.dets if d.label == label) for label in {d.label for d in self.dets}},
            "fps": round(self.camera.fps, 1),
            "loop_hz": round(self.loop_fps, 1),
            "vision_fps": round(self.vision_fps, 1),
            "mock": self.mock,
            "stop_cm": self.cfg.stop_distance_cm,
            "person_close": self.safety.person_close,
            "in_front": self.in_front(),
            "ultrasonic": self.hw.ultrasonic_ok(),
            "calibrated": self.cfg.calibrated or self.mock,
            "navigator": self.nav.name,
            "target": {"kind": self.controller.want[0], "value": self.controller.want[1]},
            "who": self.who(),
            "mission": self.mission.info if self.mission and self.controller.mode in MISSIONS else None,
            "last_mission": self.last_mission,
            "belts": self.radio.heard(),
        }

    def _publish_status(self, now: float) -> None:
        if self.mqtt is None:
            return
        s = self.status()
        msg = RoverStatusMsg(**{k: s[k] for k in RoverStatusMsg.model_fields if k in s})
        self.mqtt.publish(topics.rover_status(self.cfg.rover_id), msg.model_dump_json(), qos=0)

    def _publish_detections(self, now, w, h, dets) -> None:
        msg = DetectionsMsg(
            rover_id=self.cfg.rover_id,
            ts=now,
            frame_w=w,
            frame_h=h,
            detections=[
                Detection(label=d.label, confidence=d.confidence, box=d.box, track_id=d.track_id) for d in dets
            ],
        )
        self.mqtt.publish(topics.rover_detections(self.cfg.rover_id), msg.model_dump_json(), qos=0)

    def wait_frame(self) -> bytes | None:
        with self.frame_cond:
            self.frame_cond.wait(timeout=2)
            return self.jpeg

    def close(self) -> None:
        self._running = False
        self._wake.set()
        self.radio.close()
        self._thread.join(timeout=2)
        self._vision.join(timeout=2)
        self.hw.close()
        self.camera.close()


class ControlIn(BaseModel):
    direction: str
    speed: float = Field(40, ge=0, le=100)


class ModeIn(BaseModel):
    mode: str


class TargetIn(BaseModel):
    label: str | None = None
    track: int | None = None
    x: float | None = Field(None, ge=0, le=1)
    y: float | None = Field(None, ge=0, le=1)


class MissionIn(BaseModel):
    name: str
    options: dict = {}


class MockIn(BaseModel):
    distance_cm: float | None = None
    battery_v: float | None = None


def make_app(rover: Rover, token: str | None = None) -> FastAPI:
    """`token`: when set, every request must carry header `X-Rover-Token: <token>` (the
    laptop backend adds it). Keeps people on the same Wi-Fi from driving the rover."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        rover.close()

    app = FastAPI(title="LMS rover", lifespan=lifespan)

    if token:

        @app.middleware("http")
        async def require_token(request: Request, call_next):
            given = request.headers.get("x-rover-token", "")
            if not hmac.compare_digest(given, token):
                return JSONResponse({"detail": "rover token required"}, status_code=401)
            return await call_next(request)

    @app.get("/status")
    def status():
        return rover.status()

    @app.post("/control")
    def control(body: ControlIn):
        if body.direction not in DIRECTIONS:
            raise HTTPException(400, f"direction must be one of {DIRECTIONS}")
        with rover.lock:
            rover.controller.manual(body.direction, body.speed)
        rover.wake()  # apply now instead of at the next tick
        return {"ok": True, "mode": rover.controller.mode}

    @app.post("/mode")
    def mode(body: ModeIn):
        if body.mode in MISSIONS:
            raise HTTPException(400, "start missions with POST /mission")
        try:
            with rover.lock:
                rover.controller.set_mode(body.mode)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        rover.wake()
        return {"ok": True, "mode": rover.controller.mode}

    @app.post("/target")
    def target(body: TargetIn):
        try:
            if body.x is not None and body.y is not None:
                return {"ok": True, "target": rover.tap(body.x, body.y)}
            if body.track is not None:
                return {"ok": True, "target": rover.follow_track(body.track)}
            with rover.lock:
                rover.controller.set_target("label" if body.label else "auto", body.label)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True, "target": body.label or "auto"}

    @app.post("/mission")
    def mission(body: MissionIn):
        try:
            rover.start_mission(body.name, body.options)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except RuntimeError as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True, "mode": rover.controller.mode}

    @app.post("/home")
    def home():
        with rover.lock:
            if rover.controller.mode in MISSIONS:
                raise HTTPException(409, "not while a mission is running")
            rover.set_home()
        return {"ok": True}

    @app.get("/map")
    def get_map():
        return rover.map()

    @app.get("/events")
    def events():
        return list(rover.events)[::-1]

    @app.get("/photos/{photo_id}.jpg")
    def photo(photo_id: int):
        jpg = rover.photos.get(photo_id)
        if jpg is None:
            raise HTTPException(404, "that photo is gone")
        return Response(jpg, media_type="image/jpeg")

    @app.get("/snapshot.jpg")
    def snapshot():
        jpg = rover.wait_frame()
        if jpg is None:
            raise HTTPException(503, "no camera frame yet")
        return Response(jpg, media_type="image/jpeg")

    @app.get("/stream.mjpg")
    def stream():
        def frames():
            while True:
                jpg = rover.wait_frame()
                if jpg:
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"

        return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame")

    @app.post("/power-off")
    def power_off():
        if rover.mock:
            raise HTTPException(403, "not on a mock rover (it would shut down this computer)")
        with rover.lock:
            rover.controller.set_mode("idle")
        rover.hw.stop()
        log.warning("power-off requested from the dashboard")

        def shutdown():
            # a clean shutdown flushes the SD card; pulling the power has left empty files before
            subprocess.run(["sudo", "-n", "/usr/bin/systemctl", "poweroff"], check=False)

        threading.Timer(1.0, shutdown).start()  # answer the request first
        return {"ok": True, "powering_off": True}

    @app.post("/mock")
    def mock(body: MockIn):
        if not rover.mock:
            raise HTTPException(403, "only available with --mock")
        rover.hw.mock_distance = body.distance_cm
        if body.battery_v is not None:
            rover.hw.mock_battery = body.battery_v
        return {"distance_cm": rover.hw.mock_distance, "battery_v": rover.hw.mock_battery}

    return app


def mqtt_connect(host: str):
    """Optional: publish status/detections to the backend broker (MQTT_USER/MQTT_PASSWORD env)."""
    import paho.mqtt.client as mqtt

    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"lms-rover-{os.getpid()}")
    c.username_pw_set(os.environ.get("MQTT_USER", ""), os.environ.get("MQTT_PASSWORD", ""))
    c.on_connect = lambda client, *_: client.subscribe(topics.COLLAR_VITALS_SUB)  # rover/missions.py which()
    keep_connected(c, host, int(os.environ.get("MQTT_PORT", 1883)), os.environ.get("MQTT_PASSWORD", ""))
    return c


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mock", action="store_true", help="no BrickPi: simulated motors and ultrasonic")
    ap.add_argument("--camera", default="synthetic", help="webcam[:N] | video:PATH | synthetic | picamera2")
    ap.add_argument("--detector", default="green", help="green | yolo:PATH.onnx | ncnn:FOLDER")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--mqtt", default=os.environ.get("ROVER_MQTT_HOST"), help="broker host for status/detections")
    ap.add_argument("--turn-sign", type=int, choices=[-1, 1], default=int(os.environ.get("ROVER_TURN_SIGN", 1)))
    ap.add_argument("--drive-sign", type=int, choices=[-1, 1], default=int(os.environ.get("ROVER_DRIVE_SIGN", 1)))
    ap.add_argument(
        "--stop-cm", type=float, default=float(os.environ.get("ROVER_STOP_CM", 20)), help="obstacle stop distance"
    )
    ap.add_argument("--token", default=os.environ.get("ROVER_TOKEN"), help="shared secret (env ROVER_TOKEN)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    cfg = RoverConfig.from_env(turn_sign=args.turn_sign, drive_sign=args.drive_sign, stop_distance_cm=args.stop_cm)
    client = mqtt_connect(args.mqtt) if args.mqtt else None
    rover = Rover(cfg, args.camera, args.detector, args.mock, client)
    log.info(
        "rover up: camera=%s detector=%s mock=%s token=%s",
        rover.camera.name,
        rover.detector.name,
        args.mock,
        "on" if args.token else "OFF (anyone on the network can drive)",
    )
    # an open video stream never ends by itself: without the limit a stop hangs 90 s and then kills this
    # process before rover.close() has stopped the motors
    uvicorn.run(
        make_app(rover, args.token), host="0.0.0.0", port=args.port, log_level="warning", timeout_graceful_shutdown=3
    )


if __name__ == "__main__":
    main()
