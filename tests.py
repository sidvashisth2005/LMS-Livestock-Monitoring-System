"""Checks that the parts do what they should, without any hardware.   Run:  python -m pytest tests.py

Each test sets something up, does one thing, and uses `assert` to say what must be true afterwards.
"""

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).parent
sys.path += [str(ROOT / "laptop"), str(ROOT / "rover"), str(ROOT / "barn")]
os.environ.update(DEVICE_KEY="test-key", DASHBOARD_PASSWORD="test-password", ROVER_URL="", LMS_DB=":memory:")
os.environ.update(TELEGRAM_TOKEN="", TELEGRAM_CHAT_ID="")  # tests must not send messages

import alerts
import barn
import database
import disease
import pytest
import rover as rover_program
import server
import simulator
from driving import Driver, Safety, Thing
from fastapi.testclient import TestClient
from motors import FakeMotors, RealMotors
from vision import PretendFinder

NOW = 1_800_000_000.0
MINUTE, HOUR, DAY = 60, 3600, 86400
KEY, LOGIN = {"X-LMS-Key": "test-key"}, ("me", "test-password")


@pytest.fixture(autouse=True)
def empty_database():
    database.open_file(":memory:")


@pytest.fixture
def website():
    return TestClient(server.app)  # without "with", so the alert loop doesn't start


def belt(minutes_ago, animal="C001", **values):
    database.save_belt(NOW - minutes_ago * MINUTE, animal, values)


def open_kinds(who="C001"):
    alerts.check_all(NOW)
    return {alert["kind"] for alert in database.all_alerts() if alert["who"] == who and not alert["closed_at"]}


# ---------------------------------------------------------------- server
def test_belt_reading_is_saved_at_the_time_it_was_taken(website):
    message = {"id": "C001", "readings": [{"age_s": 600, "heart_rate": 70}, {"age_s": 0, "heart_rate": 72}]}
    assert website.post("/api/belt", json=message, headers=KEY).status_code == 200
    animal = website.get("/api/animals", auth=LOGIN).json()[0]
    assert (animal["animal"], animal["heart_rate"], animal["body_temp"]) == ("C001", 72, None)
    times = [t for t, _ in database.values("belt", "heart_rate", "C001", 0)]
    assert 599 < times[1] - times[0] < 601


def test_impossible_values_are_thrown_away(website):
    message = {"id": "C001", "readings": [{"heart_rate": 0, "body_temp": 85, "oxygen": "x", "steps": 4}]}
    website.post("/api/belt", json=message, headers=KEY)
    animal = website.get("/api/animals", auth=LOGIN).json()[0]
    assert (animal["heart_rate"], animal["body_temp"], animal["oxygen"], animal["steps"]) == (None, None, None, 4)


def test_nobody_gets_in_without_the_key_or_password(website):
    message = {"id": "C001", "readings": [{"heart_rate": 70}]}
    assert website.post("/api/belt", json=message).status_code == 401
    assert website.post("/api/belt", json=message, headers={"X-LMS-Key": "wrong"}).status_code == 401
    for address in ("/", "/api/animals", "/api/alerts", "/api/rover/status", "/api/rover/video"):
        assert website.get(address).status_code == 401
    assert website.post("/api/rover/drive", json={}, auth=("me", "wrong")).status_code == 401


def test_pages_and_history(website):
    assert "Disease checker" in website.get("/", auth=LOGIN).text
    for name in ("/style.css", "/dashboard.js"):
        assert website.get(name).status_code == 200
    message = {"id": "barn1", "readings": [{"age_s": 60, "temp": 30, "humidity": 60, "pressure": 1000}]}
    website.post("/api/barn", json=message, headers=KEY)
    assert website.get("/api/history/barn/barn1?hours=1", auth=LOGIN).json()[0]["temp"] == 30
    assert website.get("/api/barns", auth=LOGIN).json()[0]["heat_index"] == 79.8
    assert website.get("/api/rover/status", auth=LOGIN).status_code == 503  # no rover set


# ---------------------------------------------------------------- alerts
def test_fever_needs_20_minutes_and_one_wild_value_is_no_fever():
    for minute in range(0, 25, 5):
        belt(minute, body_temp=38.6 if minute else 43.0)
    assert open_kinds() == set()


def test_fever_opens_once_gets_critical_and_closes():
    for minute in range(0, 25, 5):
        belt(minute, body_temp=39.7)
    assert open_kinds() == {"fever"} and open_kinds() == {"fever"}
    assert len(database.all_alerts()) == 1 and database.all_alerts()[0]["level"] == "warning"
    database.run("UPDATE belt SET body_temp = 40.6")
    assert open_kinds() == {"fever"} and database.all_alerts()[0]["level"] == "critical"
    database.run("UPDATE belt SET body_temp = 38.5")
    assert open_kinds() == set()


def test_silent_belt_gives_an_offline_alert():
    belt(30, body_temp=41)
    assert open_kinds() == {"offline"}
    belt(0, body_temp=38.5)
    assert open_kinds() == set()


@pytest.mark.parametrize(("factor", "expected"), [(1, set()), (0.4, {"low_movement"}), (2.5, {"high_movement"})])
def test_movement_is_compared_with_the_days_before(factor, expected):
    for minute in range(0, 4 * 24 * 60, 10):
        belt(minute, movement=0.08 * (factor if minute < 8 * 60 else 1))
    assert open_kinds() == expected


def test_heat_and_bad_weather():
    for minute in range(0, 181, 30):
        database.save_barn(NOW - minute * MINUTE, "barn1", {"temp": 34, "humidity": 60, "pressure": 1000 + minute / 36})
    assert open_kinds("barn1") == {"heat_stress", "bad_weather"}
    assert alerts.heat_index(20, 50) < 72 < alerts.heat_index(30, 50)


def test_simulated_sick_cows_are_found_and_healthy_ones_are_not(monkeypatch):
    monkeypatch.setattr(simulator, "STARTED", NOW)
    for minute in range(0, 3 * 24 * 60 + 6 * 60, 10):
        moment = NOW - minute * MINUTE
        for cow in simulator.COWS:
            database.save_belt(moment, cow, simulator.cow_reading(cow, moment))
    alerts.check_all(NOW)
    found = {(alert["who"], alert["kind"]) for alert in database.all_alerts()}
    assert found == {("SIM02", "fever"), ("SIM05", "low_movement"), ("SIM08", "high_movement")}


# ---------------------------------------------------------------- disease checker
def test_known_diseases_come_first():
    for species, signs, expected in (
        ("goat", ["high_fever", "mouth_sores", "diarrhoea"], "ppr"),
        ("dog", ["vomiting", "bloody_diarrhoea", "young_unvaccinated"], "parvo"),
        ("cow", ["after_birth_down", "cannot_stand", "low_temp"], "milk_fever"),
        ("cow", ["high_fever", "throat_swelling", "fast_breathing"], "hs"),
    ):
        assert disease.check(species, signs)[0]["id"] == expected
    assert disease.check("cow", []) == [] and disease.check("cat", ["no_such_sign"]) == []


@pytest.mark.parametrize("species", disease.SPECIES)
def test_every_disease_is_found_by_its_own_signs(species):
    known = {sign["id"] for sign in disease.signs_of(species)}
    for one in disease.diseases_of(species):
        signs = [sign for sign, often in one["symptoms"].items() if often >= 2 and sign in known]
        assert one["id"] in [result["id"] for result in disease.check(species, signs)[:3]]


# ---------------------------------------------------------------- rover
def cow(middle=0.5, height=0.2):
    return Thing("cow", 0.9, middle, height)


def test_rover_goes_to_the_nearest_animal_and_stops_next_to_it():
    driver = Driver()
    driver.set_mode("follow")
    left, right = driver.decide([cow()], 10, 10)
    assert left == right > 0
    left, right = driver.decide([cow(middle=0.9)], 10, 10)
    assert left > right  # it is on the right, so turn right
    left, right = driver.decide([cow(middle=0.9, height=0.1), cow(middle=0.1, height=0.3)], 10, 10)
    assert left < right  # the taller one is nearer
    assert driver.decide([cow(height=0.8)], 10, 10) == (0, 0)
    assert driver.decide([], 10, 10) == (0, 0)
    assert driver.decide([cow()], 10, 11) == (0, 0)  # the picture is old
    assert driver.decide([Thing("person", 0.9, 0.5, 0.2)], 10, 10) == (0, 0)  # people only when asked for


def test_rover_stops_when_commands_stop_coming():
    driver = Driver()
    driver.drive("forward", 50, now=10)
    assert driver.decide([], 0, 10.4) == (300, 300)
    assert driver.decide([], 0, 10.6) == (0, 0)


def test_safety_has_the_last_word():
    safety = Safety()
    assert safety.make_safe((200, 200), 100, 11, [], 1) == ((200, 200), None)
    assert safety.make_safe((200, 200), 15, 11, [], 2)[0] == (0, 0)
    assert safety.make_safe((200, 200), None, 11, [], 2.5)[0] == (0, 0)  # so near that the echo is gone
    assert safety.make_safe((200, 200), None, 11, [], 9)[0] == (200, 200)
    assert safety.make_safe((-200, -200), 15, 11, [], 10)[0] == (-200, -200)  # backing away is fine
    assert safety.make_safe((200, 200), 0, 11, [], 11)[0] == (0, 0)  # sensor lost
    assert safety.make_safe((200, 200), 100, 8.5, [], 20)[0] == (0, 0)  # battery
    person = Thing("person", 0.9, 0.5, 0.95)
    assert safety.make_safe((200, 200), 100, 11, [person], 21) == ((0, 0), "person close")


def test_distance_sensor_that_says_nothing_useful_blocks_the_way(monkeypatch):
    class Board:  # stands in for the BrickPi3 board
        PORT_B, PORT_C, PORT_1 = 2, 4, 1
        SENSOR_TYPE = SimpleNamespace(EV3_ULTRASONIC_CM=1)
        answer = None

        def set_sensor_type(self, port, kind):
            pass

        def get_sensor(self, port):
            if self.answer is None:
                raise OSError
            return self.answer

    monkeypatch.setitem(sys.modules, "brickpi3", SimpleNamespace(BrickPi3=Board, SensorError=OSError))
    motors = RealMotors()
    motors.sensor_ready = 0
    assert motors.distance_cm() is None  # no sensor fitted
    for answer, expected in ((0, 0), (42, 42), (255, None), (None, 0)):  # the last one: cable came loose
        motors.board.answer = answer
        assert motors.distance_cm() == expected


def test_whole_rover_program_with_fake_motors():
    rover = rover_program.Rover(FakeMotors(), "drawn", PretendFinder())
    app = TestClient(rover_program.make_app(rover, "test-key"), headers=KEY)
    try:
        assert TestClient(app.app).get("/status").status_code == 401
        app.post("/mode", json={"mode": "follow"})
        time.sleep(0.6)
        assert sum(rover.motors.speeds) > 0 and app.get("/status").json()["sees"] == {"cow": 1}
        rover.motors.fake_distance = 10
        time.sleep(0.2)
        assert sum(rover.motors.speeds) == 0 and app.get("/status").json()["stopped_by"]
        assert app.post("/drive", json={"direction": "up"}).status_code == 400
        assert app.post("/power-off").status_code == 403
        assert rover.jpeg.startswith(b"\xff\xd8")
    finally:
        rover.close()
    assert rover.motors.speeds == (0, 0)


# ---------------------------------------------------------------- barn station
def test_barn_keeps_readings_until_the_laptop_has_them(monkeypatch):
    sent = []

    class Answer:
        def raise_for_status(self):
            pass

    def post(url, json, headers, timeout):
        sent.append(len(json["readings"]))
        if len(sent) == 2:
            raise barn.requests.ConnectionError("Wi-Fi gone")
        return Answer()

    monkeypatch.setattr(barn.requests, "post", post)
    waiting = barn.deque((0, {"temp": 20}) for _ in range(120))
    with pytest.raises(barn.requests.ConnectionError):
        barn.send(waiting, "http://laptop", "key")
    assert len(waiting) == 70  # the first 50 were saved, the others still wait
    barn.send(waiting, "http://laptop", "key")
    assert not waiting
    assert barn.air_temperature(35, 50) == 25
    assert barn.heat_colour(20, 50) == barn.GREEN and barn.heat_colour(40, 80) == barn.RED
