"""Drone camera pipeline: drone Pi stream -> rover Pi #2 vision -> annotated stream.

Runs the real camera server on a local port with the synthetic camera (a green ball), so no
Pi, camera or Wi-Fi is needed.
"""

import socket
import threading
import time
import urllib.error
import urllib.request

import pytest
import uvicorn
from fastapi.testclient import TestClient

from backend.workers.ingest import parse
from drone import camera_stream, vision_server
from drone.flight import IN_AIR, Sample
from drone.landing_guard import GuardConfig, LandingGuard

TOKEN = "drone-secret"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakePixhawk:
    """Stands in for drone.flight.FlightLink: landing at 3 m."""

    connected = True

    def snapshot(self):
        return Sample(time.time(), True, "LAND", IN_AIR, 3.0, -0.3, 1.0, 11.5)

    def drain_samples(self):
        return []

    mission_seq = None

    def hold(self):
        return False

    def set_mode(self, mode):
        return False

    def send_landing_target(self, *a):
        pass

    def close(self):
        pass


@pytest.fixture(scope="module")
def drone_cam():
    """The drone Pi's camera server (with a landing guard on a fake Pixhawk), for real, on 127.0.0.1."""
    guard = LandingGuard(FakePixhawk(), None, False, GuardConfig(marker_ids=()))
    streamer = camera_stream.Streamer("synthetic", max_fps=20, guard=guard)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(camera_stream.make_app(streamer, TOKEN), port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(timeout=5)


def wait_for(cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


def test_camera_stream_needs_token(drone_cam):
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(drone_cam + "/status", timeout=3)
    assert e.value.code == 401
    req = urllib.request.Request(drone_cam + "/snapshot.jpg", headers={"X-Drone-Token": TOKEN})
    body = urllib.request.urlopen(req, timeout=5).read()
    assert body[:2] == b"\xff\xd8"  # a JPEG


def test_vision_reads_drone_stream_and_detects(drone_cam):
    vision = vision_server.DroneVision("drone1", f"mjpeg:{drone_cam}/stream.mjpg", "green", TOKEN)
    try:
        assert wait_for(lambda: vision.link_ok() and vision.seen().get("green_marker"))
        with TestClient(vision_server.make_app(vision, TOKEN)) as c:
            assert c.get("/status").status_code == 401
            s = c.get("/status", headers={"X-Drone-Token": TOKEN}).json()
            assert s["link"] is True and s["remote"] is True
            assert s["seen"]["green_marker"] >= 1
            # the drone Pi's flight data comes through to the dashboard
            assert wait_for(lambda: (vision.status()["flight"] or {}).get("mode") == "LAND")
            assert vision.status()["flight"]["landing"] is True
            r = c.get("/snapshot.jpg", headers={"X-Drone-Token": TOKEN})
            assert r.status_code == 200 and r.content[:2] == b"\xff\xd8"
    finally:
        vision.close()


def test_vision_reports_link_down_when_drone_is_unreachable():
    vision = vision_server.DroneVision("drone1", f"mjpeg:http://127.0.0.1:{free_port()}/stream.mjpg", "green")
    try:
        time.sleep(1.5)
        s = vision.status()
        assert s["link"] is False and s["seen"] == {}
        assert vision.wait_frame() is None  # no stale picture
    finally:
        vision.close()


def test_drone_detections_are_ingested_like_the_rover():
    name, msg = parse(
        "lms/drone/drone1/detections",
        b'{"frame_w": 640, "frame_h": 480, "detections": [{"label": "cow", "confidence": 0.8, "box": [1, 2, 3, 4]}]}',
    )
    assert name == "detections" and msg.rover_id == "drone1"


def test_flight_video_is_recorded_to_a_file(tmp_path):
    streamer = camera_stream.Streamer("synthetic", max_fps=20, record_dir=str(tmp_path))
    try:
        assert wait_for(lambda: streamer.recorder.path is not None, 5)
        time.sleep(0.5)
    finally:
        streamer.close()
    files = list(tmp_path.glob("flight-*.avi"))
    assert len(files) == 1 and files[0].stat().st_size > 10_000
    import cv2

    cap = cv2.VideoCapture(str(files[0]))
    ok, frame = cap.read()
    cap.release()
    assert ok and frame.shape[:2] == (480, 640)
