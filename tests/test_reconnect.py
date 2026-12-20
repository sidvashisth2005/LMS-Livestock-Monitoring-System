"""Devices and sensors come back by themselves after a lost network, cable or picture."""

import importlib.util
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from common import broker_link
from common.broker_link import BrokerLink, beacon_port

spec = importlib.util.spec_from_file_location(
    "broker_beacon", Path(__file__).resolve().parent.parent / "infra" / "broker_beacon.py"
)
beacon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(beacon)


class FakeClient:
    def __init__(self):
        self.connected, self.calls = True, []

    def is_connected(self):
        return self.connected

    def disconnect(self):
        self.connected = False

    def loop_stop(self):
        pass

    def loop_start(self):
        pass

    def connect_async(self, host, port, keepalive):
        self.calls.append((host, port))


def test_announcement_needs_the_password_and_the_real_sender():
    good = beacon.packet("10.0.0.5", 1883, 1_797_000_000, "secret")
    assert beacon_port(good, "10.0.0.5", "secret") == 1883
    assert beacon_port(good, "10.0.0.6", "secret") is None  # repeated by another machine
    assert beacon_port(good, "10.0.0.5", "other") is None
    assert beacon_port(good, "10.0.0.5", "") is None
    for junk in (b"", b"LMS-BROKER x 1 2", b"\xff\xfe", b"LMS-BROKER 1883 1 " + b"0" * 64):
        assert beacon_port(junk, "10.0.0.5", "secret") is None


def test_client_follows_the_laptop_only_when_the_old_address_is_gone(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(broker_link.time, "monotonic", lambda: clock[0])
    client = FakeClient()
    link = BrokerLink(client, "10.0.0.5", 1883, "secret")

    def hear(ip):
        link.on_beacon(beacon.packet(ip, 1883, 1_797_000_000, "secret"), ip)

    hear("10.0.0.5")
    hear("192.168.1.9")  # the same laptop on a second network: stay
    assert client.calls == []
    clock[0] += broker_link.SILENT_S + 0.1  # old address silent, though TCP has not noticed
    hear("192.168.1.9")
    assert client.calls == [("192.168.1.9", 1883)]
    hear("10.0.0.7")  # not connected yet: whichever is heard
    assert client.calls[-1] == ("10.0.0.7", 1883)


def wait_until(check, seconds=3.0):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


def test_camera_is_opened_again_after_it_stops_or_fails(monkeypatch):
    from rover.drivers import camera

    made = []

    class FakeCam:
        name, fps = "fake", 10.0

        def __init__(self):
            self.frame_at, self.closed = time.monotonic(), False

        def read(self):
            return np.zeros((2, 2, 3), np.uint8)

        def close(self):
            self.closed = True

    def make(spec):
        made.append(None)
        if len(made) == 2:
            raise RuntimeError("cable loose")  # the first try to open it again fails
        made[-1] = FakeCam()
        return made[-1]

    monkeypatch.setattr(camera, "make_camera", make)
    cam = camera.SelfHealingCamera("fake", stale_s=0.2, retry_s=0.05)
    try:
        assert cam.read() is not None
        assert wait_until(lambda: cam.read() is None)  # no fresh picture: not the old one again
        assert wait_until(lambda: len(made) >= 3 and cam.read() is not None)
        assert made[0].closed
    finally:
        cam.close()


def test_unknown_camera_is_an_error_at_start():
    from rover.drivers.camera import open_camera

    with pytest.raises(ValueError):
        open_camera("nonsense:1")


def test_unplugged_ultrasonic_blocks_and_comes_back(monkeypatch):
    from rover.config import RoverConfig
    from rover.drivers import brickpi

    clock, sensor, setups = [1000.0], [50.0], []

    class FakeBrickPi:
        PORT_1, PORT_B, PORT_C = 1, 2, 3
        SENSOR_TYPE = SimpleNamespace(EV3_ULTRASONIC_CM="us")

        def set_sensor_type(self, port, kind):
            setups.append(port)

        def get_sensor(self, port):
            if sensor[0] is None:
                raise OSError("no sensor")
            return sensor[0]

    monkeypatch.setitem(sys.modules, "brickpi3", SimpleNamespace(BrickPi3=FakeBrickPi, SensorError=OSError))
    monkeypatch.setattr(brickpi.time, "time", lambda: clock[0])
    hw = brickpi.BrickPiHardware(RoverConfig())
    clock[0] += brickpi.ULTRASONIC_WARMUP_S
    assert hw.distance_cm() == 50.0
    sensor[0] = None
    for _ in range(80):  # 20 s unplugged
        clock[0] += 0.25
        assert hw.distance_cm() == 0.0  # blocked, never "nothing ahead"
    assert len(setups) >= 3
    sensor[0] = 70.0
    clock[0] += brickpi.ULTRASONIC_WARMUP_S
    assert hw.distance_cm() == 70.0


def test_follow_forgets_its_target_without_a_picture():
    from rover.config import RoverConfig
    from rover.server import Rover

    rover = Rover(RoverConfig(), "synthetic", "green", mock=True)
    working = rover.camera
    try:
        rover.camera = SimpleNamespace(read=lambda: None, fps=0.0, name="dead", close=lambda: None)
        time.sleep(0.5)  # the picture it was still working on
        with rover.vlock:
            rover.dets, seq = ["old cow"], rover.dets_seq
        assert wait_until(lambda: rover.dets == [] and rover.dets_seq > seq)
        assert rover.jpeg[:2] == b"\xff\xd8"  # the stream goes on, saying there is no picture
    finally:
        working.close()
        rover.close()
