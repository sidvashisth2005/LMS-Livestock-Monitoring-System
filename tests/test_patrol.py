"""The autonomous run (rover/patrol.py) on a simulated rover that has its own, true position."""

import math

import pytest

from rover.config import RoverConfig
from rover.patrol import Abort, Patrol

WHEEL, TRACK, REACH = 5.6, 12.0, 45.0


class SimRover:
    """Motors that take 80 ms to follow, tracks that slip, and a wall the ultrasonic can see."""

    def __init__(self, slip=1.0, wall_x=None, dead=None):
        self.now, self.slip, self.wall_x, self.dead = 0.0, slip, wall_x, dead
        self.cmd, self.real, self.enc = [0.0, 0.0], [0.0, 0.0], [0.0, 0.0]
        self.x = self.y = self.heading = 0.0
        self.path, self.battery = [], 11.4

    def clock(self):
        return self.now

    def sleep(self, seconds):
        dt = 0.01
        for _ in range(round(seconds / dt)):
            self.now += dt
            for i in (0, 1):
                self.real[i] += (self.cmd[i] - self.real[i]) * dt / 0.08
                if i == self.dead:
                    self.real[i] = 0.0
                self.enc[i] += self.real[i] * dt
            k = math.pi * WHEEL / 360 * dt
            left, right = self.real[0] * k, self.real[1] * k
            self.heading += (right - left) / TRACK * self.slip
            self.x += (left + right) / 2 * math.cos(self.heading)
            self.y += (left + right) / 2 * math.sin(self.heading)
        self.path.append((self.now, self.x, self.y, self.heading, *self.cmd))

    def drive(self, left, right):
        self.cmd = [left, right]

    def stop(self):
        self.drive(0, 0)

    def wheel_degrees(self):
        return tuple(self.enc)

    def battery_v(self):
        return self.battery

    def distance_cm(self):
        if self.wall_x is None or math.cos(self.heading) < 0.5:
            return None
        return max(3.0, (self.wall_x - self.x) / math.cos(self.heading))


def patrol(sim, seconds=60):
    said = []
    p = Patrol(sim, RoverConfig(wheel_cm=WHEEL, track_cm=TRACK), REACH, 360, seconds, sim.clock, sim.sleep, said.append)
    return p, said


def test_one_minute_inside_the_square_with_every_movement_and_back_to_the_middle():
    sim = SimRover()
    p, said = patrol(sim)
    p.run()
    assert 50 < sim.now < 61
    assert max(max(abs(x), abs(y)) for _, x, y, *_ in sim.path) < REACH + 2
    assert math.hypot(sim.x, sim.y) < 6
    text = "\n".join(said)
    for move in ("forward", "backward", "spin left", "spin right", "square, side 4", "circle"):
        assert move in text
    assert sim.cmd == [0, 0]


def test_stays_in_five_feet_even_when_tracks_slip_in_turns():
    for slip in (0.93, 1.07):
        sim = SimRover(slip=slip)
        patrol(sim)[0].run()
        body = 30 * math.sqrt(0.5)
        assert max(max(abs(x), abs(y)) for _, x, y, *_ in sim.path) + body < 2.5 * 30.48


def test_stops_for_what_is_ahead_and_carries_on():
    sim = SimRover(wall_x=40)
    p, said = patrol(sim)
    p.run()
    forward = [(x, h) for _, x, _, h, left, right in sim.path if left > 60 and right > 60 and abs(math.sin(h)) < 0.7]
    # it looks straight ahead only, so this holds for what it drives towards, not for what is beside it
    assert min((40 - x) / math.cos(h) for x, h in forward if math.cos(h) > 0) > 15
    assert any("obstacle ahead" in s for s in said)
    assert sim.now < 61 and sim.cmd == [0, 0]


def test_dead_motor_and_low_battery_end_the_run():
    p, _ = patrol(SimRover(dead=1))
    with pytest.raises(Abort, match="right motor"):
        p.run()
    sim = SimRover()
    sim.battery = 8.5
    with pytest.raises(Abort, match="battery"):
        patrol(sim)[0].run()


def test_turn_and_straight_are_accurate():
    sim = SimRover()
    p, _ = patrol(sim)
    p.turn(-90)
    assert math.degrees(sim.heading) == pytest.approx(-90, abs=4)
    p.straight(30)
    assert sim.y == pytest.approx(-30, abs=2)
    p.straight(-30)
    assert math.hypot(sim.x, sim.y) < 3
