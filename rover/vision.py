"""The rover's eyes: gets a picture from the camera and finds animals and people in it.

The finding is done by YOLO11n, a small neural network. We did not train it: it comes ready-made
and knows 80 everyday things. We keep the few that matter on a farm. The file yolo11n.onnx holds the
network; OpenCV (cv2) runs it. On a Raspberry Pi 4 that takes about an eighth of a second per picture.
"""

import time
from pathlib import Path

import cv2
import numpy as np
from driving import Thing

NAMES = {0: "person", 16: "dog", 17: "horse", 18: "sheep", 19: "cow"}  # YOLO's numbers for them
SIZE = 320  # the network wants a square picture of 320 x 320
SURE_ENOUGH = 0.35  # ignore anything it is less sure about


# ---------------------------------------------------------------- cameras
class PiCamera:
    def __init__(self):
        from picamera2 import Picamera2  # only exists on a Raspberry Pi

        self.camera = Picamera2()
        setup = self.camera.create_video_configuration(main={"format": "RGB888", "size": (640, 480)})
        self.camera.configure(setup)
        self.camera.start()

    def read(self):
        return self.camera.capture_array()

    def close(self):
        self.camera.stop()
        self.camera.close()


class Webcam:
    def __init__(self):
        self.camera = cv2.VideoCapture(0)

    def read(self):
        worked, picture = self.camera.read()
        if not worked:
            raise OSError("the webcam gives no picture")
        return picture

    def close(self):
        self.camera.release()


class DrawnCamera:
    """For trying the program without any camera: a brown "cow" walking from side to side."""

    def read(self):
        time.sleep(0.1)
        picture = np.full((480, 640, 3), (90, 150, 110), np.uint8)
        self.middle = 0.5 + 0.35 * np.sin(time.monotonic() / 3)
        x = int(640 * self.middle)
        cv2.rectangle(picture, (x - 80, 200), (x + 80, 320), (40, 70, 120), -1)
        cv2.putText(picture, "drawn test picture", (12, 465), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)
        return picture

    def close(self):
        pass


CAMERAS = {"pi": PiCamera, "webcam": Webcam, "drawn": DrawnCamera}


# ---------------------------------------------------------------- finding things
class Finder:
    def __init__(self):
        self.network = cv2.dnn.readNetFromONNX(str(Path(__file__).parent / "yolo11n.onnx"))

    def find(self, picture):
        # 1. Shrink the picture and put it in the middle of a grey square.
        height, width = picture.shape[:2]
        scale = SIZE / max(height, width)
        small = cv2.resize(picture, (round(width * scale), round(height * scale)))
        square = np.full((SIZE, SIZE, 3), 114, np.uint8)
        left, top = (SIZE - small.shape[1]) // 2, (SIZE - small.shape[0]) // 2
        square[top : top + small.shape[0], left : left + small.shape[1]] = small

        # 2. Run the network. It answers with 2100 guesses. Each is a row: middle x, middle y, width,
        #    height, and then 80 numbers saying how sure it is of each kind of thing.
        self.network.setInput(cv2.dnn.blobFromImage(square, 1 / 255, swapRB=True))
        guesses = self.network.forward()[0].T

        # 3. Keep the guesses that are sure enough and of a kind we care about.
        boxes, sures, labels = [], [], []
        for guess in guesses[guesses[:, 4:].max(axis=1) >= SURE_ENOUGH]:
            kind = int(guess[4:].argmax())
            if kind in NAMES:
                x, y, w, h = (guess[:4] - (left, top, 0, 0)) / scale
                boxes.append([float(x - w / 2), float(y - h / 2), float(w), float(h)])
                sures.append(float(guess[4 + kind]))
                labels.append(NAMES[kind])

        # 4. Many guesses are about the same cow. NMSBoxes keeps the best one of each pile.
        things = []
        for i in np.array(cv2.dnn.NMSBoxes(boxes, sures, SURE_ENOUGH, 0.45)).flatten():
            x, y, w, h = boxes[i]
            y1, y2 = max(0, y), min(height, y + h)  # the part inside the picture
            things.append(Thing(labels[i], sures[i], (x + w / 2) / width, (y2 - y1) / height, (x, y1, x + w, y2)))
        return things


class PretendFinder:
    """Goes with DrawnCamera: knows where the drawn cow is."""

    def find(self, picture):
        x = 640 * (0.5 + 0.35 * np.sin(time.monotonic() / 3))
        return [Thing("cow", 1.0, x / 640, 0.25, (x - 80, 200, x + 80, 320))]


# ---------------------------------------------------------------- drawing for the video
def draw(picture, things, text):
    for thing in things:
        left, top, right, bottom = map(int, thing.box)
        cv2.rectangle(picture, (left, top), (right, bottom), (60, 220, 60), 2)
        name = f"{thing.label} {thing.sure:.0%}"
        cv2.putText(picture, name, (left, max(14, top - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (60, 220, 60), 1, cv2.LINE_AA)
    cv2.rectangle(picture, (0, 0), (picture.shape[1], 26), (0, 0, 0), -1)
    cv2.putText(picture, text, (8, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)
    return cv2.imencode(".jpg", picture)[1].tobytes()
