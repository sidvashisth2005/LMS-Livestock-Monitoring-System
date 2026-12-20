"""Camera and ultrasonic working together: who is in front, the map, self-calibration and steady following."""

import dataclasses
import math
import time

import numpy as np
import pytest
import sim_world
from sim_world import FOCAL, Being, make_rover
from test_missions import wait

from rover import calibrate
from rover.beings import Beings
from rover.config import RoverConfig
from rover.controller import Controller
from rover.mapping import Grid
from rover.safety import Safety
from rover.vision import Det, IouTracker

W, H = 640, 480


@pytest.fixture
def start(monkeypatch, tmp_path):
    made = []
    monkeypatch.setattr(calibrate, "FILE", tmp_path / "calibration.json")

    def make(cfg=None, true=None, **world):
        rover, w = make_rover(monkeypatch, world, cfg)
        if true:  # the real wheels differ from what the rover believes
            w.cfg = dataclasses.replace(w.cfg, wheel_cm=true[0], track_cm=true[1])
        made.append(rover)
        sim_world.REAL_SLEEP(0.4)
        return rover, w

    yield make
    for rover in made:
        rover.close()


def person_at(cm, side=0.0, tid=1, label="person"):
    """A detection as the camera would give it for somebody that far away."""
    h = {"person": 75, "dog": 67, "cow": 187}[label] / cm * H
    cx = W / 2 - FOCAL * side / cm
    return Det(label, 0.9, (cx - h * 0.2, H - h, cx + h * 0.2, H), tid)


# ---------- people and animals ----------
def test_the_ultrasonic_gives_the_exact_distance_of_who_is_straight_ahead():
    b = Beings(RoverConfig())
    b.update([person_at(150)], (H, W), FOCAL, (0, 0, 0), 120.0, 1.0)
    assert b.known[1].measured and b.known[1].cm == 120
    b.update([person_at(150, side=80)], (H, W), FOCAL, (0, 0, 0), 60.0, 1.1)  # beside the beam: not theirs
    assert not b.known[1].measured and b.known[1].cm == pytest.approx(120, abs=2)  # but the scale is remembered
    b.clear()
    b.update([person_at(250)], (H, W), FOCAL, (0, 0, 0), 60.0, 1.2)  # a box stands in front of them
    assert not b.known[1].measured and b.known[1].cm == pytest.approx(250, abs=2)


@pytest.mark.parametrize(("speed", "stops"), [(0, False), (40, True)])
def test_somebody_coming_closer_stops_it_earlier(speed, stops):
    b = Beings(RoverConfig())
    for k in range(12):
        cm = 80 + speed * (11 - k) * 0.12
        b.update([person_at(cm, label="dog")], (H, W), FOCAL, (0, 0, 0), cm, 1 + k * 0.12)
    assert b.too_close((0, 0, 0), 2.4) == ("dog" if stops else None)
    assert b.too_close((0, 0, math.pi / 2), 2.4) is None  # it looks elsewhere now


def test_who_sits_beside_the_way_does_not_stop_it():
    b, s = Beings(RoverConfig()), Safety(RoverConfig())
    beside = Det("person", 0.95, (380, 5, 639, 479), 1)  # very near, but on the right
    for k in range(5):
        b.update([beside], (H, W), FOCAL, (0, 0, 0), None, 1 + k * 0.1)
        s.update_people([beside], H, b.too_close((0, 0, 0), 1 + k * 0.1), W)
    s.update(None, 1.5)
    assert s.filter(300, 300, 1.5, 11.0) == (300, 300)
    s.update(18.0, 1.6)  # now the ultrasonic has something
    assert s.filter(300, 300, 1.6, 11.0) == (0, 0)


def test_no_twitching_at_the_limits():
    s = Safety(RoverConfig())
    s.update(19.0, 1.0)
    s.update(21.5, 1.1)
    assert s.blocked(1.1)
    s.update(25.0, 1.2)
    assert not s.blocked(1.2)
    c = Controller(RoverConfig())
    c.set_target("track", 1)
    c.set_mode("follow")
    changes, last = 0, None
    for k in range(40):  # the reading jitters around "too close"
        back = sum(c.follow([person_at(76)], W, H, 1 + k * 0.1, 0.0, 17 + 2 * (-1) ** k)) < 0
        changes += last is not None and back != last
        last = back
    assert changes <= 1


def test_driving_by_hand_starts_and_stops_smoothly(start):
    rover, world = start()
    sent, real = [], world.drive
    world.drive = lambda a, b: (sent.append((time.time(), a, b)), real(a, b))[1]
    for _ in range(12):
        with rover.lock:
            rover.controller.manual("backward", 40)
        rover.wake()
        sim_world.REAL_SLEEP(0.02)
    with rover.lock:
        rover.controller.manual("stop", 0)
    sim_world.REAL_SLEEP(0.2)
    for (t0, a0, _), (t1, a1, b1) in zip(sent, sent[1:], strict=False):
        assert abs(a1 - a0) <= 3000 * min(0.1, max(t1 - t0, 0) + 0.03) + 1 and a1 == b1
    assert min(a for _, a, _ in sent) == -240 and world.cmd == [0, 0]


def test_driving_towards_a_standing_person_is_not_them_coming():
    b = Beings(RoverConfig())
    for k in range(12):
        b.update([person_at(250 - 4 * k)], (H, W), FOCAL, (4.0 * k, 0, 0), None, 1 + k * 0.12)
    assert abs(b.known[1].speed) < 5


def test_people_are_never_drawn_as_walls(start):
    rover, world = start(beings=[Being("person", 110, 0)], half=(220, 200))
    assert wait(lambda: rover.beings.known and rover.beings.echo_of(rover.odo.get(), rover.safety.distance, 0) is False
                or rover.grid.living, 5)  # fmt: skip
    sim_world.REAL_SLEEP(1)
    assert not [p for p in rover.map()["obstacles"] if math.hypot(p[0] - 92, p[1]) < 30]
    assert rover.grid.clearance()[Grid.cell(100, 0)] == 0  # but it would drive around them
    assert rover.map()["beings"][0]["label"] == "person" and rover.status()["in_front"]["label"] == "person"


# ---------- map ----------
def test_map_keeps_walls_ignores_single_echoes_and_wipes_what_is_gone():
    g = Grid()
    for k in range(10):
        g.sonar((0, 0, 0), 100.0, 1 + k * 0.05)
    wall = Grid.cell(112, 0)
    assert g.occ[wall] > 0.8
    g.sonar((0, 0, 0), 40.0, 1.55)
    for k in range(3):
        g.sonar((0, 0, 0), 100.0, 1.6 + k * 0.05)
    assert g.occ[Grid.cell(52, 0)] < 0  # one wrong echo
    g.fade(1e2)
    assert g.occ[wall] > 0.8  # still there much later
    for k in range(15):
        g.sonar((0, 0, 0), None, 101 + k * 0.05)
    assert g.occ[Grid.cell(90, 0)] < 0
    pic = g.picture()
    assert pic["png"] and pic["top"] < -80


def test_scan_draws_the_room(start):
    rover, world = start(half=(110, 90))
    rover.start_mission("scan")
    assert wait(lambda: rover.controller.mode == "idle", 20)
    assert rover.last_mission["result"] == "the map is drawn"
    pts = rover.map()["obstacles"]
    for x, y in ((110, 0), (-110, 0), (0, 90), (0, -90)):
        assert min(math.hypot(px - x, py - y) for px, py in pts) < 10


# ---------- calibration ----------
@pytest.mark.parametrize("true", [(7.8, 17.0), (5.6, 24.0)])
def test_measures_its_own_wheels(start, true):
    cfg = RoverConfig(calibrated=False, loop_hz=120)
    rover, world = start(cfg=cfg, true=true, things=[(70, 80, 20), (-90, -60, 25)], half=(120, 160))
    with pytest.raises(RuntimeError, match="Calibrate"):
        rover.start_mission("home")
    rover.start_mission("calibrate")
    assert wait(lambda: rover.controller.mode == "idle", 30)
    assert "done" in rover.last_mission["result"], rover.last_mission
    assert rover.cfg.wheel_cm == pytest.approx(true[0], rel=0.06)
    assert rover.cfg.track_cm == pytest.approx(true[1], rel=0.08)
    assert calibrate.load()["wheel_cm"] == pytest.approx(rover.cfg.wheel_cm, abs=0.01)
    assert RoverConfig.from_env().calibrated and world.closest > 0


def test_calibration_gives_up_in_the_open(start):
    rover, world = start(cfg=RoverConfig(calibrated=False, loop_hz=120), half=(900, 900))
    rover.start_mission("calibrate")
    assert wait(lambda: rover.controller.mode == "idle", 25)
    assert "looks the same" in rover.last_mission["result"] and not rover.cfg.calibrated


# ---------- going home ----------
def test_goes_home_with_its_nose_at_a_wall(start):
    rover, world = start(half=(160, 200), things=[(60, 55, 15)])
    world.x, world.heading = 122.0, 0.35  # 10 cm in front of the wall
    rover.odo.x, rover.odo.heading = 122.0, 0.35
    rover.start_mission("home")
    assert wait(lambda: rover.controller.mode == "idle", 25)
    assert "home" in rover.last_mission["result"], rover.last_mission
    assert math.hypot(world.x, world.y) < 20 and world.closest > 0


# ---------- following ----------
def picture(*people):
    f = np.full((H, W, 3), 120, np.uint8)
    for x, col in people:
        f[100:400, x - 50 : x + 50] = col
    return f


RED, BLUE, GREEN = (30, 30, 200), (200, 60, 20), (40, 180, 40)


def box(x, label="person"):
    return Det(label, 0.9, (x - 50, 100, x + 50, 400))


def test_everybody_gets_a_number():
    t = IouTracker()
    for k in range(4):
        dets = t.update([box(150), box(450)], picture((150, RED), (450, BLUE)), 1 + k * 0.1)
    assert sorted(d.name for d in dets) == ["person 1", "person 2"]
    for k in range(4):
        dets = t.update(
            [box(150), box(450), box(300)], picture((150, RED), (450, BLUE), (300, GREEN)), 1.5 + k * 0.1
        )
    assert dets[2].name == "person 3"
    for k in range(4):
        cow = t.update([box(150, "cow")], picture((150, RED)), 60 + k * 0.1)
    assert cow[0].name == "cow 1"
    horse = t.update([box(152, "horse")], picture((152, RED)), 60.5)  # the detector changes its mind
    assert horse[0].name == "cow 1"


def test_the_followed_one_is_remembered_long():
    t = IouTracker()
    for k in range(4):
        me = t.update([box(150)], picture((150, RED)), 1 + k * 0.1)[0].track_id
    t.pinned = me
    for k in range(4):
        other = t.update([box(450)], picture((450, BLUE)), 40 + k * 0.1)[0]
    assert other.track_id != me and other.name == "person 2"
    assert t.update([box(300)], picture((300, RED)), 60)[0].track_id == me


def test_speed_grows_with_the_distance_and_one_missed_picture_does_not_stop_it():
    c = Controller(RoverConfig())
    c.set_target("track", 1)
    c.set_mode("follow")
    speed = {}
    for k, cm in enumerate((300, 200, 60, 40, 27)):
        speed[cm] = sum(c.follow([person_at(max(76, cm))], W, H, 1 + k, 0.0, cm)) / 2
    assert speed[300] == speed[200] == 800 > speed[60] > speed[40] > speed[27] == 0
    c.follow([person_at(300)], W, H, 10.0, 0.0)
    assert sum(c.follow([], W, H, 10.15, 0.0)) > 600
    assert c.follow([], W, H, 10.6, 0.0) == (0.0, 0.0)


def test_steers_by_the_wheels_between_two_pictures():
    c = Controller(RoverConfig())
    c.set_target("track", 1)
    c.set_mode("follow")
    left, right = c.follow([person_at(200, side=-60)], W, H, 1.0, 0.0)
    assert left > right  # they are on the right
    angle = math.atan2(-60, 200)
    left, right = c.steer(1.1, angle)  # has turned there meanwhile
    assert left == pytest.approx(right)


def test_follows_the_chosen_one_of_two_and_switches(start):
    a = Being("person", 260, 90, color=RED)
    b = Being("person", 260, -90, color=BLUE)
    rover, world = start(beings=[a, b], half=(500, 400))
    assert wait(lambda: len(rover.who()) == 2, 5)
    right, left = sorted((p["id"] for p in rover.who()), key=lambda k: rover.beings.known[k].y)
    assert {p["name"] for p in rover.who()} == {"person 1", "person 2"}
    rover.follow_track(left)
    with rover.lock:
        rover.controller.set_mode("follow")
    assert wait(lambda: world.x > 30, 10) and rover.controller.target.track_id == left and world.y > -2
    rover.follow_track(right)  # switch while driving
    assert wait(lambda: rover.controller.target is not None and rover.controller.target.track_id == right, 10)
    assert wait(lambda: math.hypot(260 - world.x, -90 - world.y) < 70, 15)
    assert world.closest > 0


def test_stays_within_30_cm_also_when_the_camera_sees_only_legs(start):
    rover, world = start(beings=[Being("person", 250, 20)], half=(500, 400))
    real = world.detect
    world.detect = lambda f: [d for d in real(f) if d.box[3] - d.box[1] < 0.9 * H]  # too near to be recognised
    with rover.lock:
        rover.controller.set_target("label", "person")
        rover.controller.set_mode("follow")
    assert wait(lambda: "holding" in rover.controller.state and rover.controller.touching, 15)
    sim_world.REAL_SLEEP(0.5)
    before = len(world.trail), world.x, world.y
    gap = rover.safety.distance
    assert 20 < gap < 34 and world.closest > 12
    sim_world.REAL_SLEEP(1.5)  # nine seconds: it just stands there
    assert math.hypot(world.x - before[1], world.y - before[2]) < 4 and rover.controller.touching
    b = world.beings[0]
    for _ in range(30):  # walks on slowly: it comes along
        b.x += 4
        sim_world.REAL_SLEEP(0.05)
    sim_world.REAL_SLEEP(0.8)
    assert rover.safety.distance < 36 and world.closest > 12
    b.y += 150  # gone, all at once: no driving on into the empty room
    x = world.x
    sim_world.REAL_SLEEP(0.4)
    assert abs(world.x - x) < 25


def test_no_echo_after_a_person_does_not_stop_the_motors():
    g = Grid(12)
    for k, (cm, alive) in enumerate([(50, True), (None, True), (None, False), (None, True), (40, True)]):
        g.sonar((0, 0, 0), cm, 1 + k * 0.05, alive)


def test_keeps_up_with_a_walking_person(start):
    # 35 cm/s along a curve
    walk = lambda t: (200 + 35 * t, 60 * math.sin(t / 6))  # noqa: E731
    cfg = RoverConfig(calibrated=True, loop_hz=120, wheel_cm=7.8, track_cm=17)
    rover, world = start(cfg=cfg, beings=[Being("person", 0, 0, path=walk)], half=(2500, 2500))
    with rover.lock:
        rover.controller.set_target("label", "person")
        rover.controller.set_mode("follow")
    lost = 0
    for _ in range(60):
        sim_world.REAL_SLEEP(0.1)
        lost += rover.controller.target is None
    px, py = walk(world.t - world.start)
    assert math.hypot(px - world.x, py - world.y) < 115 and lost < 6
