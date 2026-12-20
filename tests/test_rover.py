import numpy as np

from rover.config import RoverConfig
from rover.controller import Controller
from rover.safety import Safety
from rover.vision import Det, GreenDetector, IouTracker

W, H = 640, 480


def cow(cx, height, tid=1):
    return Det("cow", 0.9, (cx - 40, 300 - height, cx + 40, 300), tid)


def test_manual_watchdog_stops():
    c = Controller(RoverConfig())
    c.manual("forward", 50, now=100.0)
    assert c.step([], W, H, 100.2) == (300.0, 300.0)
    assert c.step([], W, H, 101.0) == (0.0, 0.0)  # no command for 1 s


def test_follow_steers_towards_target_and_holds_distance():
    c = Controller(RoverConfig())
    c.set_mode("follow")
    left, right = c.step([cow(560, 60)], W, H, 1.0)  # far and to the right
    assert left > right  # turns right while moving forward
    left, right = c.step([cow(320, int(0.9 * H))], W, H, 1.1, sonar=27)  # centred, near enough
    assert (left, right) == (0.0, 0.0)
    left, right = c.step([cow(320, int(0.9 * H))], W, H, 1.2, sonar=14)  # too close
    assert left < 0 and right < 0
    c.set_mode("follow")  # fills the picture and no echo: not nearer, whatever it is
    assert c.step([cow(320, int(0.95 * H))], W, H, 1.3) == (0.0, 0.0)


def test_follow_never_targets_people_and_stops_when_lost():
    c = Controller(RoverConfig())
    c.set_mode("follow")
    person = Det("person", 0.95, (300, 100, 340, 400), 5)
    assert c.step([person], W, H, 1.0) == (0.0, 0.0)
    assert c.target is None


def test_safety_blocks_forward_but_allows_reverse_and_turning():
    s = Safety(RoverConfig())
    s.update(15, 1.0)
    assert s.filter(200, 200, 1.0, 11.0) == (0.0, 0.0)
    assert s.filter(-200, -200, 1.0, 11.0) == (-200, -200)
    assert s.filter(300, 100, 1.0, 11.0) == (100.0, -100.0)


def test_no_echo_right_after_close_reading_is_blocked():
    s = Safety(RoverConfig())
    s.update(4.0, 1.0)
    s.update(None, 1.2)  # EV3 reads 255 when an object is almost touching
    assert s.blocked(1.2)
    assert not s.blocked(5.0)  # long after: no echo means clear


def test_close_person_blocks_forward_far_person_does_not():
    s = Safety(RoverConfig())
    s.update(150, 1.0)  # ultrasonic sees nothing
    near = Det("person", 0.9, (300, 20, 360, 460), 3)  # 440 px of a 480 px frame: about to touch
    one_metre = Det("person", 0.9, (300, 100, 360, 460), 5)  # ~75%: a seated person ~1 m away
    far = Det("person", 0.9, (300, 200, 320, 260), 4)
    s.update_people([far, one_metre], H)
    assert s.filter(200, 200, 1.0, 11.0) == (200, 200)
    s.update_people([near], H)
    assert s.filter(200, 200, 1.0, 11.0) == (0.0, 0.0)
    assert s.reason == "person close"
    assert s.filter(-150, -150, 1.0, 11.0) == (-150, -150)  # can still back away


def test_person_stop_can_be_switched_off():
    s = Safety(RoverConfig(person_stop_frac=0))
    s.update(150, 1.0)
    s.update_people([Det("person", 0.9, (0, 0, 640, 480), 1)], H)
    assert s.filter(200, 200, 1.0, 11.0) == (200, 200)


def test_low_battery_stops_everything():
    s = Safety(RoverConfig())
    s.update(100, 1.0)
    assert s.filter(-200, -200, 1.0, 8.5) == (0.0, 0.0)


def test_green_detector_and_tracker_keep_ids():
    img = np.zeros((H, W, 3), np.uint8)
    img[200:260, 300:360] = (40, 200, 40)
    det = GreenDetector()
    tracker = IouTracker()
    first = tracker.update(det.detect(img))
    img2 = np.zeros_like(img)
    img2[205:265, 305:365] = (40, 200, 40)
    second = tracker.update(det.detect(img2))
    assert len(first) == len(second) == 1
    assert first[0].track_id == second[0].track_id


def test_stuck_ultrasonic_is_set_up_again_and_stays_blocked(monkeypatch):
    import sys
    from types import SimpleNamespace

    from rover.config import RoverConfig
    from rover.drivers import brickpi

    clock, sensor, setups = [1000.0], [0.0], []

    class FakeBrickPi:
        PORT_1, PORT_B, PORT_C = 1, 2, 3
        SENSOR_TYPE = SimpleNamespace(EV3_ULTRASONIC_CM="us")

        def set_sensor_type(self, port, kind):
            setups.append(port)

        def get_sensor(self, port):
            return sensor[0]

    monkeypatch.setitem(sys.modules, "brickpi3", SimpleNamespace(BrickPi3=FakeBrickPi, SensorError=OSError))
    monkeypatch.setattr(brickpi.time, "time", lambda: clock[0])
    hw = brickpi.BrickPiHardware(RoverConfig())
    assert hw.distance_cm() is None  # first warm-up
    for _ in range(60):  # 15 s of zeros after the warm-up
        clock[0] += 0.25
        if clock[0] >= 1004.0:
            assert hw.distance_cm() == 0.0
    assert len(setups) == 2
    sensor[0] = 45.4
    clock[0] += brickpi.ULTRASONIC_WARMUP_S
    assert hw.distance_cm() == 45.4
    clock[0] += 60
    assert hw.distance_cm() == 45.4 and len(setups) == 2


def test_manual_curves_and_obstacle_in_a_curve():
    from rover.config import RoverConfig
    from rover.controller import Controller
    from rover.safety import Safety

    cfg = RoverConfig()
    c = Controller(cfg)

    def drive(direction):
        c.manual(direction, 50, now=1.0)
        return c.step([], 640, 480, 1.1)

    left, right = drive("forward-left")
    assert 0 < left < right
    left, right = drive("forward-right")
    assert 0 < right < left
    left, right = drive("backward-left")
    assert right < left < 0
    left, right = drive("backward-right")
    assert left < right < 0
    safety = Safety(cfg)
    safety.update(10.0, 1.1)
    left, right = safety.filter(*drive("forward-left"), 1.1, 11.0)
    assert left == -right and right > 0  # it may turn away, not drive on
