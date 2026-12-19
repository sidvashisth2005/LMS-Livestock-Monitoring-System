"""Runs ON ROVER PI #2. Reads the drone's camera over Wi-Fi, runs the YOLO detector, and
serves the annotated picture to the laptop dashboard (through the backend's /api/drone proxy).

On rover Pi #2:
  python -m drone.vision_server --source mjpeg:http://DRONE_PI_IP:8090/stream.mjpg \
      --detector yolo:ml/detection/models/aerial.onnx@416 --mqtt LAPTOP_IP
On a laptop (no drone): --source webcam | synthetic | video:FILE

Endpoints:
  GET /status        drone link, fps, detector, what is in view
  GET /stream.mjpg   annotated stream
  GET /snapshot.jpg  one annotated frame

Detections also go to MQTT  lms/drone/{drone_id}/detections  (stored like the rover's).
With DRONE_TOKEN set, requests need header `X-Drone-Token`; the same token is sent to the drone.
"""

import argparse
import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager

import cv2
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from common import topics
from common.broker_link import keep_connected
from common.schemas import Detection, DetectionsMsg
from drone.camera_stream import token_ok
from rover.drivers.camera import MjpegCamera, make_camera
from rover.vision import IouTracker, annotate, make_detector

log = logging.getLogger("drone.vision")


class DroneVision:
    def __init__(self, drone_id: str, source: str, detector: str, token: str | None = None, mqtt_client=None):
        self.drone_id = drone_id
        self.camera = make_camera(source, {"X-Drone-Token": token} if token else None)
        self.detector = make_detector(detector)
        self.tracker = IouTracker()
        self.mqtt = mqtt_client
        self.dets = []
        self.jpeg: bytes | None = None
        self.vision_fps = 0.0
        self.last_frame = 0.0
        self.cond = threading.Condition()
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        # flight data (Pixhawk + landing guard) from the drone Pi's /status, passed on to the dashboard
        self.token = token
        self.flight: dict | None = None
        self._flight_t = 0.0
        if isinstance(self.camera, MjpegCamera):
            self._status_url = self.camera.url.split("?")[0].rsplit("/", 1)[0] + "/status"
            threading.Thread(target=self._flight_loop, daemon=True).start()

    def _flight_loop(self) -> None:
        import urllib.request

        headers = {"X-Drone-Token": self.token} if self.token else {}
        while self._running:
            try:
                req = urllib.request.Request(self._status_url, headers=headers)
                with urllib.request.urlopen(req, timeout=2) as r:
                    data = json.loads(r.read())
                    self.flight = data.get("flight")
                    if self.flight is not None:
                        self.flight["recording"] = data.get("recording")
                    self._flight_t = time.time()
            except Exception:
                pass  # drone out of range: the status says link false
            time.sleep(1)

    def link_ok(self) -> bool:
        return time.time() - self.last_frame < 3

    def _loop(self) -> None:
        count, t0 = 0, time.time()
        while self._running:
            try:
                if self._step():
                    count += 1
            except Exception:
                log.exception("vision error")
                time.sleep(0.5)
            t = time.time()
            if t - t0 >= 2:
                self.vision_fps = count / (t - t0)
                count, t0 = 0, t

    def _step(self) -> bool:
        frame = self.camera.read()
        if frame is None:
            time.sleep(0.1)
            return False
        self.last_frame = time.time()
        h, w = frame.shape[:2]
        dets = self.tracker.update(self.detector.detect(frame))
        self.dets = dets
        if dets and self.mqtt is not None:
            msg = DetectionsMsg(
                rover_id=self.drone_id,
                ts=self.last_frame,
                frame_w=w,
                frame_h=h,
                detections=[
                    Detection(label=d.label, confidence=d.confidence, box=d.box, track_id=d.track_id) for d in dets
                ],
            )
            self.mqtt.publish(topics.drone_detections(self.drone_id), msg.model_dump_json(), qos=0)
        counts = self.seen()
        lines = [
            f"DRONE {self.drone_id}   {self.vision_fps:.1f} fps",
            "in view: " + (", ".join(f"{n} {k}" for k, n in counts.items()) if counts else "nothing"),
        ]
        out = annotate(frame, dets, None, lines)
        ok, jpg = cv2.imencode(".jpg", out, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ok:
            with self.cond:
                self.jpeg = jpg.tobytes()
                self.cond.notify_all()
        return True

    def seen(self) -> dict[str, int]:
        dets = self.dets
        return {label: sum(1 for d in dets if d.label == label) for label in sorted({d.label for d in dets})}

    def wait_frame(self) -> bytes | None:
        with self.cond:
            self.cond.wait(timeout=2)
            # don't keep serving the last picture once the drone link is gone
            return self.jpeg if self.link_ok() else None

    def status(self) -> dict:
        return {
            "drone_id": self.drone_id,
            "link": self.link_ok(),
            "source": self.camera.name,
            "detector": self.detector.name,
            "fps": round(self.camera.fps, 1),
            "vision_fps": round(self.vision_fps, 1),
            "seen": self.seen() if self.link_ok() else {},
            "last_frame_age_s": round(time.time() - self.last_frame, 1) if self.last_frame else None,
            "remote": isinstance(self.camera, MjpegCamera),
            "flight": self.flight if time.time() - self._flight_t < 3 else None,
        }

    def close(self) -> None:
        self._running = False
        self._thread.join(timeout=2)
        self.camera.close()


def make_app(vision: DroneVision, token: str | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        vision.close()

    app = FastAPI(title="LMS drone vision", lifespan=lifespan)

    if token:

        @app.middleware("http")
        async def require_token(request: Request, call_next):
            if not token_ok(request, token):
                return JSONResponse({"detail": "drone token required"}, status_code=401)
            return await call_next(request)

    @app.get("/status")
    def status():
        return vision.status()

    @app.get("/snapshot.jpg")
    def snapshot():
        jpg = vision.wait_frame()
        if jpg is None:
            raise HTTPException(503, "no frame from the drone")
        return Response(jpg, media_type="image/jpeg")

    @app.get("/stream.mjpg")
    def stream():
        def frames():
            while True:
                jpg = vision.wait_frame()
                if jpg:
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"

        return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame")

    return app


def mqtt_connect(host: str):
    import paho.mqtt.client as mqtt

    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"lms-drone-{os.getpid()}")
    c.username_pw_set(os.environ.get("MQTT_USER", ""), os.environ.get("MQTT_PASSWORD", ""))
    keep_connected(c, host, int(os.environ.get("MQTT_PORT", 1883)), os.environ.get("MQTT_PASSWORD", ""))
    return c


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "--source",
        default=os.environ.get("DRONE_SOURCE", "synthetic"),
        help="mjpeg:URL (the drone) | webcam[:N] | video:PATH | synthetic",
    )
    ap.add_argument(
        "--detector", default=os.environ.get("DRONE_DETECTOR", "green"), help="yolo:PATH.onnx | ncnn:FOLDER | green"
    )
    ap.add_argument("--drone-id", default=os.environ.get("DRONE_ID", "drone1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("DRONE_VISION_PORT", 8081)))
    ap.add_argument("--mqtt", default=os.environ.get("MQTT_HOST"), help="broker host for detections")
    ap.add_argument("--token", default=os.environ.get("DRONE_TOKEN"), help="shared secret (env DRONE_TOKEN)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    client = mqtt_connect(args.mqtt) if args.mqtt else None
    vision = DroneVision(args.drone_id, args.source, args.detector, args.token, client)
    log.info(
        "drone vision up on :%d source=%s detector=%s token=%s",
        args.port,
        vision.camera.name,
        vision.detector.name,
        "on" if args.token else "OFF",
    )
    uvicorn.run(make_app(vision, args.token), host="0.0.0.0", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
