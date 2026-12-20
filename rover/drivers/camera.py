"""Camera sources. All return BGR frames from `read()` (latest frame, never blocks long).

make_camera("webcam")          laptop/USB camera 0   ("webcam:1" for another index)
make_camera("video:cows.mp4")  loop a video file (testing detection without a barn)
make_camera("synthetic")       a green ball wandering over a field (tests follow mode)
make_camera("picamera2")       Pi Camera (final build)
"""

import logging
import math
import threading
import time

import cv2
import numpy as np

log = logging.getLogger("camera")


class Camera:
    name = "camera"

    def __init__(self):
        self._frame: np.ndarray | None = None
        self._lock = threading.Lock()
        self._running = True
        self.fps = 0.0
        self.frame_at = time.monotonic()  # when the last picture came
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _grab(self) -> np.ndarray | None:
        raise NotImplementedError

    def _loop(self) -> None:
        count, t0 = 0, time.time()
        while self._running:
            frame = self._grab()
            if frame is None:
                time.sleep(0.05)
                continue
            with self._lock:
                self._frame = frame
                self.frame_at = time.monotonic()
            count += 1
            if time.time() - t0 >= 2:
                self.fps = count / (time.time() - t0)
                count, t0 = 0, time.time()

    def read(self) -> np.ndarray | None:
        with self._lock:
            return None if self._frame is None else self._frame.copy()

    def close(self) -> None:
        self._running = False
        self._thread.join(timeout=2)


class OpenCVCamera(Camera):
    """Webcam/USB camera or a video file (looped)."""

    def __init__(self, source: int | str, width: int = 640, height: int = 480):
        self.source = source
        self.name = f"webcam {source}" if isinstance(source, int) else f"video {source}"
        self.cap = cv2.VideoCapture(source)
        if not self.cap.isOpened():
            raise RuntimeError(f"cannot open camera/video {source!r}")
        if isinstance(source, int):
            self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, width)
            self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
            self._delay = 0.0
        else:
            fps = self.cap.get(cv2.CAP_PROP_FPS) or 25
            self._delay = 1.0 / fps  # play files at their own speed
        super().__init__()

    def _grab(self):
        ok, frame = self.cap.read()
        if not ok and not isinstance(self.source, int):
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = self.cap.read()
        if self._delay:
            time.sleep(self._delay)
        return frame if ok else None

    def close(self):
        super().close()
        self.cap.release()


class SyntheticCamera(Camera):
    """A green ball drifting over a barn floor, for testing follow mode anywhere.

    (Not grass: the legacy green detector would lock onto a green field. Real fields are why
    the final rover uses YOLO cow detection.)
    """

    name = "synthetic"

    def __init__(self, width: int = 640, height: int = 480):
        self.w, self.h = width, height
        self.t0 = time.time()
        super().__init__()

    def _grab(self):
        time.sleep(1 / 30)
        t = time.time() - self.t0
        frame = np.full((self.h, self.w, 3), (70, 100, 135), np.uint8)  # dirt floor (BGR)
        frame[: self.h // 3] = (200, 170, 120)  # sky
        x = int(self.w / 2 + self.w * 0.35 * math.sin(t * 0.5))
        r = int(30 + 25 * (1 + math.sin(t * 0.23)))  # approaches and recedes
        cv2.circle(frame, (x, int(self.h * 0.6)), r, (40, 200, 40), -1)
        return frame


class Picamera2Camera(Camera):
    name = "picamera2"

    def __init__(self, width: int = 640, height: int = 480):
        from picamera2 import Picamera2  # only on the Pi

        self.cam = Picamera2()
        # "RGB888" in picamera2 is BGR byte order in memory, which is what OpenCV expects
        self.cam.configure(self.cam.create_video_configuration(main={"format": "RGB888", "size": (width, height)}))
        self.cam.start()
        super().__init__()

    def _grab(self):
        return self.cam.capture_array()

    def close(self):
        super().close()
        self.cam.stop()
        self.cam.close()  # or it cannot be opened again in this process


class SelfHealingCamera:
    """A camera that opens itself again: a loose cable, or one that stops sending pictures, must not
    need a restart. read() is None (not an old picture) while there is nothing fresh."""

    def __init__(self, spec: str, stale_s: float = 3.0, retry_s: float = 1.0):
        self.spec, self.stale_s, self.retry_s = spec, stale_s, retry_s
        self.name = spec
        self._cam: Camera | None = None
        self._running = True
        self._why = ""
        self._open()  # at once, so a wrong `spec` is reported at start
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def _open(self) -> None:
        try:
            cam = make_camera(self.spec)
        except ValueError:
            raise  # not a camera that failed: a spec that can never work
        except Exception as e:
            if str(e) != self._why:
                self._why = str(e)
                log.warning("camera %s does not open (%s); trying every %.0f s", self.spec, e, self.retry_s)
            return
        log.info("camera %s open", self.spec)
        self._why = ""
        self._cam, self.name = cam, cam.name

    def _watch(self) -> None:
        while self._running:
            time.sleep(self.retry_s)
            cam = self._cam
            if cam is None:
                try:
                    self._open()
                except Exception:
                    log.exception("camera")
            elif not self._fresh(cam):
                log.warning("camera %s stopped sending pictures; opening it again", self.spec)
                self._cam = None
                # a hung driver can hang in close() too: do not wait for it forever
                closer = threading.Thread(target=self._close, args=(cam,), daemon=True)
                closer.start()
                closer.join(timeout=5)

    @staticmethod
    def _close(cam: Camera) -> None:
        try:
            cam.close()
        except Exception as e:
            log.warning("closing the camera: %s", e)

    def _fresh(self, cam: Camera) -> bool:
        return time.monotonic() - cam.frame_at < self.stale_s

    @property
    def fps(self) -> float:
        cam = self._cam
        return cam.fps if cam is not None and self._fresh(cam) else 0.0

    def read(self) -> np.ndarray | None:
        cam = self._cam
        return cam.read() if cam is not None and self._fresh(cam) else None

    def close(self) -> None:
        self._running = False
        self._thread.join(timeout=2)
        if self._cam is not None:
            self._close(self._cam)


def open_camera(spec: str) -> SelfHealingCamera:
    """make_camera(), but it keeps itself going (for the servers)."""
    return SelfHealingCamera(spec)


def make_camera(spec: str) -> Camera:
    if spec == "synthetic":
        return SyntheticCamera()
    if spec == "picamera2":
        return Picamera2Camera()
    if spec.startswith("webcam"):
        _, _, idx = spec.partition(":")
        return OpenCVCamera(int(idx or 0))
    if spec.startswith("video:"):
        return OpenCVCamera(spec[len("video:") :])
    raise ValueError(f"unknown camera {spec!r}")
