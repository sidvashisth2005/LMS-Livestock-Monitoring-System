"""Missions and the follower, with the whole rover program running in a pretend room (tests/sim_world.py)."""

import math
import time

import numpy as np
import pytest
import sim_world
from sim_world import Being, make_rover

from rover.belt_radio import parse_scan
from rover.config import RoverConfig
from rover.controller import Controller
from rover.locate import BeltLocator
from rover.mapping import Grid
from rover.missions import same_movement
from rover.planner import PlannerNavigator, find_path
from rover.vision import Det, IouTracker

W, H = 640, 480


@pytest.fixture
def start(monkeypatch):
    made = []

    def make(**world):
        rover, w = make_rover(monkeypatch, world)
        made.append(rover)
        sim_world.REAL_SLEEP(0.4)
        return rover, w

    yield make
    for rover in made:
        rover.close()


def wait(check, seconds=45.0) -> bool:
    end = sim_world.REAL_TIME() + seconds
    while sim_world.REAL_TIME() < end:
        if check():
            return True
        sim_world.REAL_SLEEP(0.02)
    return False


def test_finds_the_belt_around_obstacles_and_takes_a_photo(start):
    wearer = Being("person", 190, 120, belt="C001")
    rover, world = start(beings=[wearer], things=[(90, 60, 25), (60, -40, 20)], seed=3)
    rover.start_mission("find", {"belt": "C001", "reason": "Fever alert"})
    assert wait(lambda: rover.controller.mode == "idle")
    assert "reached a person" in rover.last_mission["result"]
    assert 80 < math.hypot(190 - world.x, 120 - world.y) < 160
    assert world.closest > 0  # never touched anything
    event = rover.events[-1]
    assert event["kind"] == "found" and "Fever alert" in event["text"] and rover.photos[event["id"]]
    assert world.cmd == [0, 0]


def test_belt_that_is_not_heard_ends_the_mission(start):
    rover, world = start(beings=[Being("person", 150, 0)])
    rover.start_mission("find", {"belt": "C007"})
    assert wait(lambda: rover.controller.mode == "idle", 10)
    assert "C007 not heard" in rover.last_mission["result"]


def test_any_other_command_ends_a_mission_at_once(start):
    rover, world = start()
    rover.start_mission("patrol", {})
    assert wait(lambda: world.cmd != [0, 0], 5)
    with rover.lock:
        rover.controller.set_mode("idle")
    assert wait(lambda: world.cmd == [0, 0], 1)
    sim_world.REAL_SLEEP(0.5)
    assert world.cmd == [0, 0] and rover.controller.mode == "idle"


def test_patrol_counts_who_it_saw_and_comes_back(start):
    rover, world = start(beings=[Being("cow", 260, 20), Being("person", -60, 270, color=(200, 60, 30))])
    rover.start_mission("patrol", {"seconds": 60})
    assert wait(lambda: rover.controller.mode == "idle")
    assert rover.last_mission["result"] == "done: 1 cow, 1 person"
    assert math.hypot(world.x, world.y) < 15 and world.closest > 0


def test_home_goes_back_around_things(start):
    rover, world = start(things=[(80, 0, 20)])
    world.x = 170.0
    rover.odo.x = 170.0
    rover.start_mission("home")
    assert wait(lambda: rover.controller.mode == "idle", 20)
    assert math.hypot(world.x, world.y) < 20 and world.closest > 0


def test_guard_reports_a_person_once(start):
    rover, _ = start(beings=[Being("person", 200, 10)])
    rover.start_mission("guard", {})
    sim_world.REAL_SLEEP(3)  # 18 s
    assert [e["kind"] for e in rover.events] == ["guard"]
    assert rover.events[0]["photo"]


def test_dead_motor_stops_the_mission(start):
    rover, world = start()
    world.dead = 0
    rover.odo.x = 150.0
    rover.start_mission("home")
    assert wait(lambda: world.cmd == [0, 0] and rover.controller.mode == "idle", 10)
    assert "left motor" in rover.events[-1]["text"]


def test_missions_refuse_to_drive_blind_or_uncalibrated(start):
    rover, world = start()
    world.ultrasonic_ok = lambda: False
    with pytest.raises(RuntimeError, match="ultrasonic"):
        rover.start_mission("patrol")
    rover.start_mission("guard")  # standing still is fine
    world.ultrasonic_ok = lambda: True
    rover.cfg.calibrated = False
    with pytest.raises(RuntimeError, match="calibrate"):
        rover.start_mission("find")
    rover.battery = 8.0
    with pytest.raises(RuntimeError, match="battery"):
        rover.start_mission("guard")


def test_follow_drives_around_what_stands_in_between(start):
    rover, world = start(beings=[Being("person", 330, 0)], things=[(100, 4, 18)], half=(400, 300))
    with rover.lock:
        rover.controller.set_target("label", "person")
        rover.controller.set_mode("follow")
    assert wait(lambda: world.x > 130, 20)
    assert world.closest > 0


def test_lost_picture_stops_following(start):
    rover, world = start(beings=[Being("person", 300, 60)], half=(400, 300))
    with rover.lock:
        rover.controller.set_target("label", "person")
        rover.controller.set_mode("follow")
    assert wait(lambda: sum(world.cmd) > 100, 5)
    world.picture = False
    assert wait(lambda: sum(world.cmd) < 1, 1)  # turning on the spot to look for it is allowed


# ---------- parts ----------
def person(cx=320, tid=5, h=200):
    return Det("person", 0.95, (cx - 30, 450 - h, cx + 30, 450), tid)


def test_people_are_followed_only_when_chosen():
    c = Controller(RoverConfig())
    c.set_mode("follow")
    assert c.step([person(500)], W, H, 1.0) == (0, 0)
    c.set_target("label", "animal")
    assert c.target is None and c.step([person(500)], W, H, 1.1)[0] <= 150  # looks for an animal, not at them
    assert c.target is None
    c.set_target("label", "person")
    left, right = c.step([person(500)], W, H, 1.2)
    assert left > right and c.target is not None
    c.set_target("track", 9)  # tapped one person: never the other
    c.step([person(500, 5), person(200, 9)], W, H, 1.3)
    assert c.target.track_id == 9
    c.step([person(500, 5)], W, H, 1.4)
    assert c.target is None
    with pytest.raises(ValueError):
        c.set_target("label", "car")


def test_lost_target_is_looked_for_where_it_went_then_it_waits():
    c = Controller(RoverConfig())
    c.set_target("label", "person")
    c.set_mode("follow")
    c.step([person(600)], W, H, 10.0, heading=0.0)
    assert c.step([], W, H, 10.5, heading=0.0) == (0, 0)  # gone for a moment: stand still
    heading, turns = 0.0, 0
    for k in range(400):
        left, right = c.step([], W, H, 11.1 + k * 0.1, heading=heading)
        if c.lost:
            break
        assert left > 0 > right  # it went out on the right
        heading -= 0.1
        turns += 1
    assert 55 < turns < 75 and c.step([], W, H, 99.0, heading=heading) == (0, 0)


def patch(color):
    f = np.full((H, W, 3), 120, np.uint8)
    for x, col in color:
        f[100:400, x - 50 : x + 50] = col
    return f


def test_the_same_person_is_known_again_after_being_hidden():
    red, blue = (30, 30, 200), (200, 60, 20)
    t = IouTracker()
    box = lambda x: Det("person", 0.9, (x - 50, 100, x + 50, 400))  # noqa: E731
    for k in range(5):
        a, b = t.update([box(150), box(450)], patch([(150, red), (450, blue)]), 1 + k * 0.1)
    for k in range(20):  # red walks behind something, blue stays
        t.update([box(450)], patch([(450, blue)]), 1.5 + k * 0.15)
    back = t.update([box(450), box(250)], patch([(450, blue), (250, red)]), 4.7)
    assert [d.track_id for d in back] == [b.track_id, a.track_id]


def test_tracker_allows_for_the_rovers_own_turning():
    t = IouTracker()
    first = t.update([Det("cow", 0.9, (100, 100, 180, 300))], now=1.0)[0].track_id
    again = t.update([Det("cow", 0.9, (200, 100, 280, 300))], now=1.1, shift=100)[0].track_id
    assert first == again


def test_who_moves_like_the_belt():
    assert same_movement(0.2, {1: 0.5, 2: 0.02}) == 1
    assert same_movement(0.01, {1: 0.5, 2: 0.02}) == 2
    assert same_movement(0.2, {1: 0.5, 2: 0.4}) is None  # both move: do not guess
    assert same_movement(None, {1: 0.5, 2: 0.0}) is None
    assert same_movement(0.2, {1: None, 2: 0.5}) is None


def test_path_goes_around_and_into_the_open():
    g = Grid()
    for y in range(-60, 61, 5):
        g.mark(100, y, 5)
    path = find_path(g, (0, 0), (200, 0), 19)
    assert math.hypot(path[-1][0] - 200, path[-1][1]) < 1
    assert all(abs(y) > 75 for x, y in path if 85 < x < 115)
    nav = PlannerNavigator(RoverConfig(), g)
    v, w = nav.steer((0, 0, 0), (200, 0), 85.0, 1.0)
    assert v >= 0 and w != 0


def test_locator_narrows_down_while_moving():
    loc, belt = BeltLocator(seed=1), (200.0, 120.0)
    for k in range(60):
        x, y = 80 * math.cos(k / 8), 80 * math.sin(k / 8)
        loc.update(x, y, -41 - 26 * math.log10(math.hypot(belt[0] - x, belt[1] - y) / 100))
    x, y, _ = loc.estimate()
    assert math.hypot(x - belt[0], y - belt[1]) < 90


def test_scan_output_of_iw():
    text = """BSS 12:b3:ce:2e:21:5d(on wlan0) -- associated
\tsignal: -25.00 dBm
\tSSID: Phone
BSS fe:f5:c4:97:36:1b(on wlan0)
\tsignal: -47.00 dBm
\tSSID: LMS-C001
"""
    assert parse_scan(text) == {"C001": -47.0}


def test_mock_server_endpoints(monkeypatch):
    from fastapi.testclient import TestClient

    from rover.server import Rover, make_app

    rover = Rover(RoverConfig(), "synthetic", "green", mock=True)
    with TestClient(make_app(rover)) as http:
        assert http.post("/target", json={"label": "person"}).json()["target"] == "person"
        assert http.post("/target", json={"label": "car"}).status_code == 400
        assert http.post("/target", json={"x": 0.0, "y": 0.99}).status_code == 400
        assert http.post("/mode", json={"mode": "patrol"}).status_code == 400
        assert http.post("/mission", json={"name": "guard"}).json()["mode"] == "guard"
        assert http.post("/home").status_code == 409
        assert http.post("/mode", json={"mode": "idle"}).json()["ok"]
        assert http.post("/home").json()["ok"]
        assert {"trail", "obstacles", "belt"} <= set(http.get("/map").json())
        assert http.get("/events").json() == []
        assert http.get("/photos/1.jpg").status_code == 404
        status = http.get("/status").json()
        assert status["mode"] == "idle" and status["target"]["kind"] == "auto"
        time.sleep(0.1)
