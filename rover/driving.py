"""Decides how fast each track turns. No hardware in this file, only arithmetic.

It always goes in two steps:
  1. Driver.decide()   what we WANT: what the person says, or going after a cow
  2. make_safe()       what is ALLOWED: it has the last word before every motor command

Speeds come in pairs, (left, right). Same speed = straight on. Left faster = it turns right.
"""

import time
from dataclasses import dataclass

TOP_SPEED = 600
FOLLOW_SPEED = 260
TURN_SPEED = 320
STEERING = 100  # how hard it steers when the animal is at the edge of the picture

STOP_CM = 20  # no driving forward when something is nearer than this
LOWEST_BATTERY_V = 9.0
PERSON_TOO_CLOSE = 0.85  # a person who fills this much of the picture's height is about a step away

COMMAND_LASTS_S = 0.5  # a driving command runs out after this, so broken Wi-Fi means: stop
PICTURE_LASTS_S = 0.7  # never steer by a picture older than this

ANIMALS = ("cow", "sheep", "horse")

DIRECTIONS = {"forward": (1, 1), "backward": (-1, -1), "left": (-0.6, 0.6), "right": (0.6, -0.6), "stop": (0, 0)}


@dataclass
class Thing:
    """Something the camera recognised. All numbers are parts of the picture, from 0 to 1."""

    label: str  # "cow", "person", ...
    sure: float  # how sure the detector is
    middle: float  # 0 = left edge, 0.5 = straight ahead, 1 = right edge
    height: float  # 1 = as tall as the picture. Taller means nearer
    box: tuple = (0, 0, 0, 0)  # left, top, right, bottom in pixels, for drawing


class Driver:
    def __init__(self):
        self.mode = "stop"  # "stop", "manual" or "follow"
        self.who = "animal"  # in follow mode: "animal" or "person"
        self.doing = "waiting"  # shown on the dashboard
        self.command = (0, 0)
        self.command_at = 0

    def set_mode(self, mode, who="animal"):
        if mode not in ("stop", "follow") or who not in ("animal", "person"):
            raise ValueError("mode must be stop or follow, who must be animal or person")
        self.mode, self.who, self.command = mode, who, (0, 0)

    def drive(self, direction, speed, now=None):
        """A command from the dashboard's buttons; speed is 0 to 100."""
        left, right = DIRECTIONS[direction]
        speed = max(0, min(100, speed)) / 100 * TOP_SPEED
        self.mode = "manual"
        self.command = (left * speed, right * speed)
        self.command_at = now or time.monotonic()

    def decide(self, things, picture_at, now):
        if self.mode == "manual":
            if now - self.command_at > COMMAND_LASTS_S:
                self.doing = "waiting for a command"
                return 0, 0
            self.doing = "driven by you"
            return self.command
        if self.mode == "follow":
            if now - picture_at > PICTURE_LASTS_S:
                self.doing = "no fresh camera picture"
                return 0, 0
            return self.follow(things)
        self.doing = "waiting"
        return 0, 0

    def follow(self, things):
        wanted = ANIMALS if self.who == "animal" else ("person",)
        seen = [thing for thing in things if thing.label in wanted]
        if not seen:
            self.doing = f"looking for a{'n animal' if self.who == 'animal' else ' person'}"
            return 0, 0
        target = max(seen, key=lambda thing: thing.height)  # the nearest one looks tallest

        # Steering: the further it is from the middle, the harder we turn ("proportional control").
        off_centre = (target.middle - 0.5) * 2  # -1 = left edge, 0 = middle, 1 = right edge
        turn = STEERING * off_centre if abs(off_centre) > 0.15 else 0
        turn = max(-TURN_SPEED, min(TURN_SPEED, turn))

        # Speed: fast while it is far away, slower when nearer, then stand still.
        near, very_near = (0.35, 0.55) if target.label != "person" else (0.45, 0.62)
        if target.height < near:
            speed = FOLLOW_SPEED
        elif target.height < very_near:
            speed = FOLLOW_SPEED / 2
        else:
            speed = 0
        self.doing = f"following a {target.label}" if speed else f"next to a {target.label}"
        return speed + turn, speed - turn


class Safety:
    """Remembers the last distance, because very near things (under 3 cm) give no echo at all."""

    def __init__(self):
        self.last_distance = None
        self.last_distance_at = 0

    def blocked(self, distance, now):
        if distance is not None:
            self.last_distance, self.last_distance_at = distance, now
            return distance < STOP_CM
        # No echo. A moment ago something was close? Then it is now too close to measure, not gone.
        was_close = self.last_distance is not None and self.last_distance < 2 * STOP_CM
        return was_close and now - self.last_distance_at < 1

    def make_safe(self, wanted, distance, battery, things, now):
        """Returns (speeds that are allowed, reason why they were changed or None)."""
        left, right = wanted
        is_blocked = self.blocked(distance, now)  # always ask, so it remembers every distance
        if battery is not None and battery < LOWEST_BATTERY_V:
            return (0, 0), f"battery low ({battery} V)"
        person = any(thing.label == "person" and thing.height >= PERSON_TOO_CLOSE for thing in things)
        going_forward = left + right > 0
        if going_forward and (is_blocked or person):
            turn = (left - right) / 2  # turning away on the spot stays allowed
            return (turn, -turn), "person close" if person else "something is in the way"
        return (left, right), None
