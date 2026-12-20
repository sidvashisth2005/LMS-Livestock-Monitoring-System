"""The rover's main program. Start this one.

    python rover/rover.py                                  on the rover
    python rover/rover.py --fake-motors --camera drawn     on a laptop, without any hardware
    python rover/rover.py --fake-motors --camera webcam    on a laptop, with its webcam

Two loops run side by side (each in its own "thread"):
    look()    picture -> find animals -> draw boxes        about 8 times a second
    move()    decide -> make safe -> motors                20 times a second
They are separate because finding animals is slow, and stopping must never wait for it.

The laptop's server talks to this program over Wi-Fi, through the addresses at the bottom.
"""

import argparse
import os
import secrets
import signal
import subprocess
import threading
import time
from collections import Counter
from pathlib import Path

import uvicorn
from dotenv import load_dotenv
from driving import DIRECTIONS, Driver, Safety
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from motors import FakeMotors, RealMotors
from pydantic import BaseModel
from vision import CAMERAS, Finder, PretendFinder, draw


class Rover:
    def __init__(self, motors, camera_name, finder):
        self.motors = motors
        self.camera_name = camera_name
        self.finder = finder
        self.driver = Driver()
        self.safety = Safety()
        self.things = []  # what the camera saw last
        self.picture_at = 0  # when that picture was taken
        self.jpeg = None  # the same picture with boxes, for the video
        self.new_jpeg = threading.Condition()  # lets the video wait for the next picture
        self.distance = self.battery = self.stopped_by = None
        self.running = True
        self.threads = [threading.Thread(target=loop, daemon=True) for loop in (self.look, self.move)]
        for thread in self.threads:
            thread.start()

    def look(self):
        camera = None
        while self.running:
            try:
                camera = camera or CAMERAS[self.camera_name]()
                picture = camera.read()
                taken_at = time.monotonic()
                things = self.finder.find(picture)
                self.things, self.picture_at = things, taken_at
                jpeg = draw(picture, things, self.stopped_by or self.driver.doing)
                with self.new_jpeg:
                    self.jpeg = jpeg
                    self.new_jpeg.notify_all()
            except Exception as error:  # for example a loose camera cable: try again every second
                print("camera:", repr(error))
                if camera:
                    camera.close()
                camera = None
                time.sleep(1)
        if camera:
            camera.close()

    def move(self):
        battery_at = 0
        while self.running:
            now = time.monotonic()
            try:
                if now - battery_at > 2:
                    self.battery, battery_at = self.motors.battery_v(), now
                self.distance = self.motors.distance_cm()
                fresh = self.things if now - self.picture_at < 1 else []
                wanted = self.driver.decide(fresh, self.picture_at, now)
                allowed, self.stopped_by = self.safety.make_safe(wanted, self.distance, self.battery, fresh, now)
                self.motors.drive(*allowed)
            except Exception as error:  # whatever went wrong: stop
                print("motors:", repr(error))
                try:
                    self.motors.drive(0, 0)
                except Exception as stop_error:  # this loop must never end, or nobody could stop the motors
                    print("could not stop, trying again:", repr(stop_error))
            time.sleep(0.05)

    def status(self):
        return {
            "mode": self.driver.mode,
            "doing": self.driver.doing,
            "stopped_by": self.stopped_by,
            "distance_cm": self.distance,
            "battery_v": self.battery,
            "sees": Counter(thing.label for thing in self.things),
        }

    def close(self):
        self.running = False
        for thread in self.threads:
            thread.join(timeout=2)
        self.motors.close()


# ---------------------------------------------------------------- what the laptop can ask
class Drive(BaseModel):
    direction: str
    speed: float = 40


class Mode(BaseModel):
    mode: str
    who: str = "animal"


def make_app(rover, key):
    def laptop_only(x_lms_key: str = Header("")):
        if not secrets.compare_digest(x_lms_key.encode(), key.encode()):
            raise HTTPException(401, "wrong key")

    app = FastAPI(title="LMS rover", dependencies=[Depends(laptop_only)])

    @app.get("/status")
    def status():
        return rover.status()

    @app.post("/drive")
    def drive(body: Drive):
        if body.direction not in DIRECTIONS:
            raise HTTPException(400, f"direction must be one of {list(DIRECTIONS)}")
        rover.driver.drive(body.direction, body.speed)
        return {"ok": True}

    @app.post("/mode")
    def mode(body: Mode):
        try:
            rover.driver.set_mode(body.mode, body.who)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        return {"ok": True}

    @app.get("/video")
    def video():
        """A video is many pictures after each other, with a separating line in between ("MJPEG")."""

        def pictures():
            while rover.running:
                with rover.new_jpeg:
                    rover.new_jpeg.wait(timeout=2)
                    jpeg = rover.jpeg
                if jpeg:
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"

        return StreamingResponse(pictures(), media_type="multipart/x-mixed-replace; boundary=frame")

    @app.post("/power-off")
    def power_off():
        if isinstance(rover.motors, FakeMotors):
            raise HTTPException(403, "this is a laptop pretending to be the rover")
        rover.driver.set_mode("stop")
        # Switching off properly protects the memory card. Wait a second, to answer first.
        threading.Timer(1, subprocess.run, [["sudo", "-n", "systemctl", "poweroff"]]).start()
        return {"ok": True}

    return app


if __name__ == "__main__":
    options = argparse.ArgumentParser()
    options.add_argument("--fake-motors", action="store_true")
    options.add_argument("--camera", choices=CAMERAS, default="pi")
    chosen = options.parse_args()

    load_dotenv(Path(__file__).parent.parent / ".env")
    key = os.environ.get("DEVICE_KEY")
    if not key:
        raise SystemExit("DEVICE_KEY is missing in .env (copy .env.example to .env)")

    finder = PretendFinder() if chosen.camera == "drawn" else Finder()
    rover = Rover(FakeMotors() if chosen.fake_motors else RealMotors(), chosen.camera, finder)
    # The motor board keeps the last speed for ever, so however this program ends, "finally" below must run.
    # Without this, "systemctl stop" (SIGTERM) or a lost SSH connection (SIGHUP) would skip it.
    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):  # Windows has no SIGHUP
            signal.signal(getattr(signal, name), lambda *_: signal.raise_signal(signal.SIGINT))
    print("Rover is ready on port 8080")
    try:
        uvicorn.run(make_app(rover, key), host="0.0.0.0", port=8080, log_level="warning", timeout_graceful_shutdown=1)
    finally:
        rover.close()  # always stops the motors
