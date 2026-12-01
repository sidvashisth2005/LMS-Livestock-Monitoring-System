"""Runs ON THE DRONE'S PI. Sends the camera picture over Wi-Fi to rover Pi #2 (which runs the
cow detector for the dashboard).

On the drone Pi:  python -m drone.camera_stream --camera picamera2
  + Pixhawk link: --mavlink /dev/serial0      landing guard (drone/landing_guard.py) on the same frames:
                  --guard-detector yolo:...   stop if a cow/person is on the landing spot (optional)
                  --allow-hold                ...and ask the Pixhawk to hold (else it only warns)
On a laptop:      python -m drone.camera_stream --camera webcam      (or synthetic, video:FILE)
SITL:             ... --mavlink udpin:0.0.0.0:14550

Endpoints:
  GET /stream.mjpg   raw camera stream (rover Pi #2 reads this)
  GET /snapshot.jpg  one frame
  GET /status        camera, fps, resolution, uptime, and `flight` (Pixhawk data, landing guard)

With DRONE_TOKEN set, every request needs header `X-Drone-Token` or `?token=`.
"""

import argparse
import hmac
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import cv2
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from rover.drivers.camera import make_camera

log = logging.getLogger("drone.cam")


class Recorder:
    """One video file per flight (MJPG .avi, plays anywhere and survives a power cut mid-file)."""

    def __init__(self, folder: str, fps: float):
        self.folder = Path(folder)
        self.fps = fps
        self.writer = None
        self.path: str | None = None

    def write(self, frame, on: bool) -> None:
        if not on or frame is None:
            if self.writer is not None:
                self.writer.release()
                log.info("recording saved: %s", self.path)
                self.writer, self.path = None, None
            return
        if self.writer is None:
            self.folder.mkdir(parents=True, exist_ok=True)
            self.path = str(self.folder / time.strftime("flight-%Y%m%d-%H%M%S.avi"))
            h, w = frame.shape[:2]
            self.writer = cv2.VideoWriter(self.path, cv2.VideoWriter_fourcc(*"MJPG"), self.fps, (w, h))
            log.info("recording: %s", self.path)
        self.writer.write(frame)


class Streamer:
    """Grabs frames, JPEG-encodes them at a capped rate, hands the newest one to every client."""

    def __init__(
        self, camera: str, max_fps: float = 15, quality: int = 70, rotate: int = 0, guard=None, record_dir=None
    ):
        self.camera = make_camera(camera)
        self.guard = guard  # LandingGuard: sees every frame, draws the landing spot on it
        self.recorder = Recorder(record_dir, max_fps) if record_dir else None
        self.max_fps = max_fps
        self.quality = quality
        self.rotate = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}.get(
            rotate
        )
        self.jpeg: bytes | None = None
        self.size = (0, 0)
        self.fps = 0.0
        self.started = time.time()
        self.cond = threading.Condition()
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        period = 1.0 / self.max_fps
        count, t0 = 0, time.time()
        while self._running:
            t = time.time()
            frame = self.camera.read()
            if frame is None:
                time.sleep(0.05)
                continue
            if self.rotate is not None:
                frame = cv2.rotate(frame, self.rotate)
            if self.recorder is not None:
                # clean picture (no overlay) for training data; while armed when there is a Pixhawk link
                armed = self.guard.link.snapshot().armed if self.guard is not None else True
                self.recorder.write(frame, armed)
            if self.guard is not None:
                self.guard.offer(frame)  # the guard works in its own thread: the video never waits
                frame = self.guard.draw(frame)
            ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, self.quality])
            if ok:
                with self.cond:
                    self.jpeg = jpg.tobytes()
                    self.size = (frame.shape[1], frame.shape[0])
                    self.cond.notify_all()
                count += 1
            if t - t0 >= 2:
                self.fps = count / (t - t0)
                count, t0 = 0, t
            time.sleep(max(0.0, period - (time.time() - t)))

    def wait_frame(self) -> bytes | None:
        with self.cond:
            self.cond.wait(timeout=2)
            return self.jpeg

    def status(self) -> dict:
        return {
            "camera": self.camera.name,
            "fps": round(self.fps, 1),
            "width": self.size[0],
            "height": self.size[1],
            "uptime_s": round(time.time() - self.started),
            "flight": self.guard.status() if self.guard is not None else None,
            "recording": self.recorder.path if self.recorder is not None else None,
        }

    def close(self) -> None:
        self._running = False
        self._thread.join(timeout=2)
        if self.guard is not None:
            self.guard.close()
            self.guard.link.close()
        if self.recorder is not None:
            self.recorder.write(None, False)
        self.camera.close()


def token_ok(request: Request, token: str) -> bool:
    given = request.headers.get("x-drone-token") or request.query_params.get("token", "")
    return hmac.compare_digest(given, token)


def make_app(streamer: Streamer, token: str | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        streamer.close()

    app = FastAPI(title="LMS drone camera", lifespan=lifespan)

    if token:

        @app.middleware("http")
        async def require_token(request: Request, call_next):
            if not token_ok(request, token):
                return JSONResponse({"detail": "drone token required"}, status_code=401)
            return await call_next(request)

    @app.get("/status")
    def status():
        return streamer.status()

    @app.get("/snapshot.jpg")
    def snapshot():
        jpg = streamer.wait_frame()
        if jpg is None:
            raise HTTPException(503, "no camera frame yet")
        return Response(jpg, media_type="image/jpeg")

    @app.get("/stream.mjpg")
    def stream():
        def frames():
            while True:
                jpg = streamer.wait_frame()
                if jpg:
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"

        return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame")

    return app


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "--camera",
        default=os.environ.get("DRONE_CAMERA", "picamera2"),
        help="picamera2 | webcam[:N] | video:PATH | synthetic",
    )
    ap.add_argument("--port", type=int, default=int(os.environ.get("DRONE_CAM_PORT", 8090)))
    ap.add_argument("--fps", type=float, default=float(os.environ.get("DRONE_CAM_FPS", 15)), help="max frames/s sent")
    ap.add_argument("--quality", type=int, default=int(os.environ.get("DRONE_CAM_QUALITY", 70)), help="JPEG 1-100")
    ap.add_argument(
        "--rotate",
        type=int,
        choices=[0, 90, 180, 270],
        default=int(os.environ.get("DRONE_CAM_ROTATE", 0)),
        help="if the camera is mounted turned",
    )
    ap.add_argument("--token", default=os.environ.get("DRONE_TOKEN"), help="shared secret (env DRONE_TOKEN)")
    ap.add_argument(
        "--mavlink",
        default=os.environ.get("DRONE_MAVLINK"),
        help="Pixhawk link: /dev/serial0 (TELEM2) | udpin:0.0.0.0:14550 (SITL); empty = no guard",
    )
    ap.add_argument("--baud", type=int, default=int(os.environ.get("DRONE_MAVLINK_BAUD", 115200)))
    ap.add_argument(
        "--guard-detector",
        default=os.environ.get("DRONE_GUARD_DETECTOR", ""),
        help="landing-spot check detector, e.g. yolo:ml/detection/models/coco_yolo11n.onnx (close-up people, animals)",
    )
    ap.add_argument(
        "--allow-hold",
        action="store_true",
        default=os.environ.get("DRONE_ALLOW_HOLD") == "1",
        help="ask the Pixhawk to hold (BRAKE) when the landing spot is blocked; else only warn",
    )
    ap.add_argument(
        "--pad-markers",
        default=os.environ.get("DRONE_PAD_MARKERS", "0"),
        help="ArUco DICT_4X4_50 ids on the landing pad, e.g. 0,1 (big + small); empty = no pad",
    )
    ap.add_argument(
        "--calib",
        default=os.environ.get("DRONE_CAM_CALIB") or None,
        help="camera calibration .npz (camera_matrix, dist_coeffs); optional",
    )
    ap.add_argument(
        "--mission",
        default=os.environ.get("DRONE_MISSION", ""),
        help="autonomous mission kept on the Pixhawk: hover:alt=10,time=30 | square:alt=12,side=20",
    )
    ap.add_argument(
        "--record",
        default=os.environ.get("DRONE_RECORD_DIR", ""),
        help="save the video of every flight (armed) to this folder",
    )
    ap.add_argument(
        "--hfov",
        type=float,
        default=float(os.environ.get("DRONE_CAM_HFOV", 62.2)),
        help="camera field of view, degrees (Pi Camera v2 62.2 x 48.8)",
    )
    ap.add_argument("--vfov", type=float, default=float(os.environ.get("DRONE_CAM_VFOV", 48.8)))
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    guard = None
    if args.mavlink:
        from drone.flight import FlightLink
        from drone.landing_guard import GuardConfig, LandingGuard
        from drone.mission import MissionManager
        from rover.vision import make_detector

        ids = tuple(int(x) for x in args.pad_markers.replace(" ", "").split(",") if x)
        cfg = GuardConfig(hfov_deg=args.hfov, vfov_deg=args.vfov, marker_ids=ids, calib=args.calib)
        detector = make_detector(args.guard_detector) if args.guard_detector else None
        link = FlightLink(args.mavlink, args.baud)
        mission = MissionManager(link, args.mission, pad=bool(ids)) if args.mission else None
        guard = LandingGuard(link, detector, args.allow_hold, cfg, mission=mission)
        log.info(
            "landing guard on: mavlink=%s detector=%s hold=%s pad=%s",
            args.mavlink,
            detector.name if detector else "none",
            "allowed" if args.allow_hold else "warn only",
            ids or "none",
        )
        if mission:
            log.info("autonomous mission %s: arm, then switch to AUTO", args.mission)
    streamer = Streamer(args.camera, args.fps, args.quality, args.rotate, guard, args.record or None)
    log.info(
        "drone camera up on :%d camera=%s token=%s", args.port, streamer.camera.name, "on" if args.token else "OFF"
    )
    uvicorn.run(make_app(streamer, args.token), host="0.0.0.0", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
