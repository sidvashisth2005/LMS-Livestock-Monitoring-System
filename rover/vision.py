"""Target detection for the rover camera.

    make_detector("green")                       legacy green-marker tracking (HSV 35-90)
    make_detector("yolo:ml/detection/models/coco_yolo11n.onnx")  YOLO ONNX via OpenCV DNN
    make_detector("ncnn:ml/detection/models/cow_ncnn_model")      YOLO NCNN (faster on the Pi)
    make_detector("ncnn:ml/detection/models/coco_yolo11n_416_ncnn_model@416")   "@SIZE" = export size

Detections get a track id so the follow controller sticks to the same person or animal between
frames, also after it was hidden for a moment.
"""

import json
import math
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

# the COCO classes the rover cares about: people (safety), farm animals and pets/birds around them
COCO_NAMES = {0: "person", 14: "bird", 15: "cat", 16: "dog", 17: "horse", 18: "sheep", 19: "cow"}


@dataclass
class Det:
    label: str
    confidence: float
    box: tuple[float, float, float, float]  # x1, y1, x2, y2 pixels
    track_id: int | None = None
    name: str = ""  # "person 2", once it was seen in a few pictures

    @property
    def cx(self) -> float:
        return (self.box[0] + self.box[2]) / 2

    @property
    def height(self) -> float:
        return self.box[3] - self.box[1]


class GreenDetector:
    """Our first rover's tracker: the biggest green blob."""

    name = "green"
    LOWER = np.array([35, 70, 60])
    UPPER = np.array([90, 255, 255])
    MIN_AREA = 300

    def __init__(self):
        self.kernel = np.ones((5, 5), np.uint8)

    def detect(self, frame: np.ndarray) -> list[Det]:
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, self.LOWER, self.UPPER)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, self.kernel)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, self.kernel)
        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        out = []
        for c in cnts:
            if cv2.contourArea(c) < self.MIN_AREA:
                continue
            x, y, w, h = cv2.boundingRect(c)
            out.append(Det("green_marker", 1.0, (x, y, x + w, y + h)))
        return sorted(out, key=lambda d: -d.height)[:5]


class _YoloBase:
    """Shared letterbox + decode for YOLOv8/YOLO11 exports (output (4+classes) x N)."""

    def __init__(self, names_file: Path, imgsz: int, conf: float, iou: float, labels):
        self.imgsz = imgsz
        self.conf = conf
        self.iou = iou
        if names_file.exists():
            self.names = {int(k): v for k, v in json.loads(names_file.read_text()).items()}
        else:
            self.names = COCO_NAMES  # stock COCO model
        self.keep = set(labels) if labels else set(self.names.values())

    def _letterbox(self, frame: np.ndarray):
        h, w = frame.shape[:2]
        scale = self.imgsz / max(h, w)
        nh, nw = round(h * scale), round(w * scale)
        canvas = np.full((self.imgsz, self.imgsz, 3), 114, np.uint8)
        top, left = (self.imgsz - nh) // 2, (self.imgsz - nw) // 2
        canvas[top : top + nh, left : left + nw] = cv2.resize(frame, (nw, nh))
        return canvas, scale, top, left

    def _decode(self, out: np.ndarray, frame_shape, scale, top, left) -> list[Det]:
        """`out`: N x (4 + classes) rows of (cx, cy, w, h, class scores...) in letterbox pixels."""
        h, w = frame_shape[:2]
        scores = out[:, 4:]
        cls = scores.argmax(1)
        conf = scores[np.arange(len(cls)), cls]
        ids = [i for i in np.flatnonzero(conf >= self.conf) if self.names.get(int(cls[i])) in self.keep]
        if not ids:
            return []
        boxes = []
        for i in ids:
            cx, cy, bw, bh = out[i, :4]
            boxes.append(
                [
                    float((cx - bw / 2 - left) / scale),
                    float((cy - bh / 2 - top) / scale),
                    float(bw / scale),
                    float(bh / scale),
                ]
            )
        picked = cv2.dnn.NMSBoxes(boxes, [float(conf[i]) for i in ids], self.conf, self.iou)
        dets = []
        for k in np.array(picked).flatten():
            x, y, bw, bh = boxes[k]
            i = ids[k]
            dets.append(
                Det(
                    self.names[int(cls[i])],
                    round(float(conf[i]), 3),
                    (max(0, x), max(0, y), min(w, x + bw), min(h, y + bh)),
                )
            )
        return dets


class YoloOnnxDetector(_YoloBase):
    """YOLO ONNX export run with OpenCV DNN (laptop and Pi; ~8 fps on a Pi 4 at 320 px)."""

    def __init__(self, path: str, imgsz: int = 320, conf: float = 0.35, iou: float = 0.45, labels=None):
        self.path = Path(path)
        self.name = f"yolo {self.path.name}"
        self.net = cv2.dnn.readNetFromONNX(str(self.path))
        super().__init__(self.path.with_suffix(".names.json"), imgsz, conf, iou, labels)

    def detect(self, frame: np.ndarray) -> list[Det]:
        canvas, scale, top, left = self._letterbox(frame)
        self.net.setInput(cv2.dnn.blobFromImage(canvas, 1 / 255.0, swapRB=True))
        out = self.net.forward()[0].T  # N x (4 + classes)
        return self._decode(out, frame.shape, scale, top, left)


class YoloNcnnDetector(_YoloBase):
    """YOLO NCNN export (a folder with model.ncnn.param/.bin), usually faster than ONNX on the Pi.

    Needs `pip install ncnn`. The folder sits next to `<name>.names.json`, e.g.
    ml/detection/models/cow_ncnn_model  +  ml/detection/models/cow.names.json.
    """

    def __init__(self, folder: str, imgsz: int = 320, conf: float = 0.35, iou: float = 0.45, labels=None, threads=4):
        import ncnn  # only needed for this backend

        self.folder = Path(folder)
        self.name = f"ncnn {self.folder.name}"
        self.net = ncnn.Net()
        self.net.opt.num_threads = threads
        self.net.load_param(str(self.folder / "model.ncnn.param"))
        self.net.load_model(str(self.folder / "model.ncnn.bin"))
        self._ncnn = ncnn
        stem = self.folder.name.removesuffix("_ncnn_model")
        super().__init__(self.folder.parent / f"{stem}.names.json", imgsz, conf, iou, labels)

    def detect(self, frame: np.ndarray) -> list[Det]:
        canvas, scale, top, left = self._letterbox(frame)
        rgb = np.ascontiguousarray(canvas[:, :, ::-1].transpose(2, 0, 1), dtype=np.float32) / 255.0
        ex = self.net.create_extractor()
        ex.input("in0", self._ncnn.Mat(rgb))
        _, out = ex.extract("out0")
        out = np.array(out).reshape(-1, np.array(out).shape[-1]).T  # (4+classes) x N -> N x (4+classes)
        return self._decode(out, frame.shape, scale, top, left)


def iou(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def looks(frame: np.ndarray, box) -> np.ndarray | None:
    """Colour signature of the middle of a box (clothes, coat), to know someone again."""
    x1, y1, x2, y2 = box
    w, h = x2 - x1, y2 - y1
    part = frame[
        max(0, int(y1 + 0.1 * h)) : max(0, int(y1 + 0.75 * h)), max(0, int(x1 + 0.2 * w)) : max(0, int(x2 - 0.2 * w))
    ]
    if part.shape[0] < 8 or part.shape[1] < 8:
        return None
    hsv = cv2.cvtColor(cv2.resize(part, (32, 48), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1, 2], None, [12, 6, 4], [0, 180, 0, 256, 0, 256])
    return cv2.normalize(hist, None, 1.0, 0.0, cv2.NORM_L1).astype(np.float32)


def likeness(a: np.ndarray | None, b: np.ndarray | None) -> float | None:
    """1 = same colours, 0 = nothing in common."""
    if a is None or b is None:
        return None
    return 1.0 - float(cv2.compareHist(a, b, cv2.HISTCMP_BHATTACHARYYA))


@dataclass
class Track:
    label: str
    box: tuple
    seen_at: float
    look: np.ndarray | None = None
    speed: tuple[float, float] = (0.0, 0.0)  # of the box centre, pixels a second
    hits: int = 1
    num: int = 0  # person 1, person 2, ...; 0 = not sure yet that it is one
    path: deque = field(default_factory=lambda: deque(maxlen=200))  # (time, centre x, centre y, height)


@dataclass
class IouTracker:
    """Keeps ids stable: a box goes to the track whose predicted place and colours fit best. Someone who
    was hidden gets the same id back within `keep_s` when the colours clearly match one lost track."""

    min_iou: float = 0.3
    keep_s: float = 10.0
    same_look: float = 0.6  # likeness needed to take up a lost track again
    pinned_s: float = 120.0
    pinned: int | None = None  # the one being followed: remembered for much longer
    _next: int = 1
    tracks: dict[int, Track] = field(default_factory=dict)

    def update(self, dets: list[Det], frame: np.ndarray | None = None, now: float | None = None, shift: float = 0.0):
        """`shift`: how far the rover's own turning moved the picture since the last frame (pixels, right +)."""
        now = time.time() if now is None else now
        sigs = [looks(frame, d.box) if frame is not None else None for d in dets]
        if shift:
            for t in self.tracks.values():
                t.box = (t.box[0] + shift, t.box[1], t.box[2] + shift, t.box[3])
        pairs = []
        for tid, t in self.tracks.items():
            dt = min(now - t.seen_at, 0.6)
            dx, dy = t.speed[0] * dt, t.speed[1] * dt
            guess = (t.box[0] + dx, t.box[1] + dy, t.box[2] + dx, t.box[3] + dy)
            if now - t.seen_at > 2.0:  # gone for a while: its old place says nothing
                continue
            for i, d in enumerate(dets):
                overlap, like = iou(guess, d.box), likeness(t.look, sigs[i])
                if d.label != t.label and (overlap < 0.6 or "person" in (d.label, t.label)):
                    continue  # the detector may call the same animal a cow now and a horse then
                if overlap >= self.min_iou and (like is None or like > 0.25 or overlap > 0.7):
                    pairs.append((overlap + 0.5 * (like or 0.0), tid, i))
        free_tracks, free = set(self.tracks), set(range(len(dets)))
        for _, tid, i in sorted(pairs, reverse=True):
            if tid in free_tracks and i in free:
                self._join(tid, dets[i], sigs[i], now)
                free_tracks.discard(tid)
                free.discard(i)
        for i in sorted(free, key=lambda i: -dets[i].confidence):
            lost = []
            for tid in free_tracks:
                t = self.tracks[tid]
                like = likeness(t.look, sigs[i])
                if t.label == dets[i].label and t.hits >= 3 and like is not None:
                    lost.append((like, tid))
            lost.sort(reverse=True)
            if lost and lost[0][0] >= self.same_look and (len(lost) == 1 or lost[0][0] - lost[1][0] > 0.1):
                tid = lost[0][1]
                self._join(tid, dets[i], sigs[i], now)
                free_tracks.discard(tid)
            else:
                dets[i].track_id = self._next
                self.tracks[self._next] = t = Track(dets[i].label, dets[i].box, now, sigs[i])
                t.path.append((now, dets[i].cx, (dets[i].box[1] + dets[i].box[3]) / 2, dets[i].height))
                self._next += 1
        for tid, t in list(self.tracks.items()):
            keep = self.pinned_s if tid == self.pinned else self.keep_s if t.hits >= 3 else 1.0
            if now - t.seen_at > keep:
                del self.tracks[tid]
        for d in dets:
            t = self.tracks[d.track_id]
            if not t.num and t.hits >= 3:
                taken = {o.num for o in self.tracks.values() if o.label == t.label}
                t.num = next(n for n in range(1, len(taken) + 2) if n not in taken)
            d.name = f"{t.label} {t.num}" if t.num else ""
        return dets

    def _join(self, tid: int, d: Det, sig, now: float) -> None:
        t = self.tracks[tid]
        d.track_id, d.label = tid, t.label
        dt = now - t.seen_at
        if 0 < dt < 1:
            vx = ((d.box[0] + d.box[2]) - (t.box[0] + t.box[2])) / 2 / dt
            vy = ((d.box[1] + d.box[3]) - (t.box[1] + t.box[3])) / 2 / dt
            t.speed = (0.6 * t.speed[0] + 0.4 * vx, 0.6 * t.speed[1] + 0.4 * vy)
        else:
            t.speed = (0.0, 0.0)
        if sig is not None:
            t.look = sig if t.look is None else 0.9 * t.look + 0.1 * sig
        t.box, t.seen_at, t.hits = d.box, now, t.hits + 1
        t.path.append((now, d.cx, (d.box[1] + d.box[3]) / 2, d.height))

    def moved(self, tid: int, since: float) -> float | None:
        """How much this one moved since then: mean speed in body heights a second (rover standing still)."""
        t = self.tracks.get(tid)
        pts = [p for p in t.path if p[0] >= since] if t else []
        if len(pts) < 4 or pts[-1][0] - pts[0][0] < 2:
            return None
        # one point every ~0.5 s: jitter of the boxes from frame to frame is not movement
        kept = [pts[0]]
        for p in pts[1:]:
            if p[0] - kept[-1][0] >= 0.5:
                kept.append(p)
        way = sum(math.hypot(b[1] - a[1], b[2] - a[2]) for a, b in zip(kept, kept[1:], strict=False))
        return way / (sum(p[3] for p in kept) / len(kept)) / max(0.5, kept[-1][0] - kept[0][0])


def make_detector(spec: str):
    """`green`, `yolo:PATH.onnx[@SIZE]` or `ncnn:FOLDER[@SIZE]`; SIZE = the export's input size (320)."""
    if spec == "green":
        return GreenDetector()
    kind, _, rest = spec.partition(":")
    path, _, size = rest.partition("@")
    imgsz = int(size) if size else 320
    if kind == "yolo":
        return YoloOnnxDetector(path, imgsz=imgsz)
    if kind == "ncnn":
        return YoloNcnnDetector(path, imgsz=imgsz)
    raise ValueError(f"unknown detector {spec!r}")


def annotate(frame: np.ndarray, dets: list[Det], target: Det | None, lines: list[str]) -> np.ndarray:
    for d in dets:
        followed = target is not None and d.track_id == target.track_id
        color = (0, 200, 255) if followed else (60, 220, 60)
        x1, y1, x2, y2 = map(int, d.box)
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, 2)
        tag = (d.name or d.label) + (" - following" if followed else "")
        (tw, th), _ = cv2.getTextSize(tag, cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2)
        y = max(th + 8, y1)
        cv2.rectangle(frame, (x1, y - th - 8), (x1 + tw + 6, y), color, -1)
        cv2.putText(frame, tag, (x1 + 3, y - 5), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (20, 20, 20), 2, cv2.LINE_AA)
    if lines:
        # dark translucent strip behind the status text so it reads on any background
        bar_h = 8 + 20 * len(lines)
        strip = frame[:bar_h].copy()
        cv2.rectangle(strip, (0, 0), (frame.shape[1], bar_h), (0, 0, 0), -1)
        frame[:bar_h] = cv2.addWeighted(strip, 0.55, frame[:bar_h], 0.45, 0)
        for i, text in enumerate(lines):
            cv2.putText(frame, text, (8, 20 + 20 * i), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (255, 255, 255), 1, cv2.LINE_AA)
    return frame
