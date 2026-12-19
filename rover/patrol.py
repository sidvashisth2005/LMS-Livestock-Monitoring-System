"""Autonomous demo: one minute of driving inside a 5 ft x 5 ft square, without the dashboard.

Put the rover in the MIDDLE of the square. On the Pi (Ctrl+C stops it at any time):

    cd ~/lms-rover && P="$HOME/lms-venv/bin/python -m rover.patrol"
    $P --check                  first time, wheels in the air: every movement for a second
    $P --calibrate forward      then on the floor: measure, and put the result in .env
    $P --calibrate turn
    $P                          the real run
    $P --mock                   on a laptop, nothing moves

It drives forward and backward, spins both ways, drives the square's sides, a circle, and a
one-track turn each way, repeats that until the time is nearly up and returns to the middle.

Where it is comes only from counting motor turns, so slipping tracks add up to an error: that is what
the margin is for. The ultrasonic looks forward only; NOTHING watches behind it. The camera's person
stop does not work here, because lms-rover has to be stopped meanwhile (two programs cannot share the
BrickPi); it is started again at the end.

.env: ROVER_WHEEL_CM, ROVER_TRACK_CM (from --calibrate), ROVER_SIZE_CM (its longest side),
ROVER_DRIVE_SIGN, ROVER_STOP_CM.
"""

import argparse
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from rover.config import RoverConfig
from rover.drivers.brickpi import ULTRASONIC_WARMUP_S, BrickPiHardware, MockHardware
from rover.pose import Odometry, wrap
from rover.safety import Safety

FT = 30.48
SERVICE = "lms-rover"
TICK_S = 0.04
RAMP_DPS_S = 1200.0  # gentle starts: a jerk makes the tracks slip
MARGIN_CM = 10.0
UNCALIBRATED = 0.6  # part of the square to use while the distances are only a guess


class Abort(Exception):
    """Stop for good."""


class Obstacle(Exception):
    """Something ahead: leave this movement."""


class TimeUp(Exception):
    """The run is over, or just long enough is left to go home."""


class Patrol:
    """Pose is x forward, y left (cm) and heading (rad, left positive), from where it started."""

    def __init__(
        self, hw, cfg: RoverConfig, reach_cm: float, speed_dps: float, seconds: float, clock=time.monotonic,
        sleep=time.sleep, say=print,
    ):  # fmt: skip
        self.hw, self.cfg, self.safety = hw, cfg, Safety(cfg)
        self.odo = Odometry(cfg)
        self.track, self.reach, self.dps = cfg.track_cm, reach_cm, speed_dps
        self.speed = speed_dps * self.odo.cm_per_deg  # cm/s
        self.clock, self.sleep, self.say = clock, sleep, say
        self.sent = [0.0, 0.0]
        self.encoders = hw.wheel_degrees()
        self.odo.update(self.encoders)
        self.last = self.started = clock()
        self.ends = self.started + seconds
        self.reserve_home = False  # keep enough time to return to the middle
        self.battery, self.battery_at = hw.battery_v(), self.last
        self._expect, self._moved, self._window = [0.0, 0.0], [0.0, 0.0], self.last

    x = property(lambda self: self.odo.x)
    y = property(lambda self: self.odo.y)
    heading = property(lambda self: self.odo.heading)

    # ---------- one step of the loop ----------
    def _odometry(self) -> None:
        now, self.encoders = self.clock(), self.hw.wheel_degrees()
        dt, self.last = now - self.last, now
        d = self.odo.update(self.encoders)
        # a motor that is unplugged, stuck or turning the wrong way makes the position worthless
        for i in (0, 1):
            self._expect[i] += abs(self.sent[i]) * dt
            self._moved[i] += math.copysign(d[i], d[i] * self.sent[i]) if self.sent[i] else 0.0
        if now - self._window >= 1.0:
            for i, side in enumerate(("left", "right")):
                if self._expect[i] > 60 and self._moved[i] < 0.25 * self._expect[i]:
                    raise Abort(f"the {side} motor does not turn as told: check its cable and the battery")
            self._expect, self._moved, self._window = [0.0, 0.0], [0.0, 0.0], now

    def tick(self, v: float, w: float) -> None:
        """Drive at v cm/s while turning at w rad/s for one tick."""
        self._odometry()
        now = self.last
        if now >= self.ends or (self.reserve_home and self.ends - now <= self._time_home()):
            raise TimeUp
        if now - self.battery_at > 2:
            self.battery, self.battery_at = self.hw.battery_v(), now
        want = list(self.odo.wheels_for(v, w))
        top = max(abs(want[0]), abs(want[1]))
        if top > self.dps:  # scale both, so the curve stays the same
            want = [d * self.dps / top for d in want]
        step = RAMP_DPS_S * TICK_S
        cmd = [s + max(-step, min(step, t - s)) for s, t in zip(self.sent, want, strict=True)]
        self.safety.update(self.hw.distance_cm(), now)
        safe = self.safety.filter(cmd[0], cmd[1], now, self.battery)
        if self.safety.reason and "battery" in self.safety.reason:
            raise Abort(self.safety.reason)
        if self.safety.reason and v > 0:
            raise Obstacle(self.safety.reason)
        speed = (safe[0] + safe[1]) / 2 * self.odo.cm_per_deg
        outward = speed * (self.x * math.cos(self.heading) + self.y * math.sin(self.heading)) > 0
        if outward and abs(speed) > 1 and max(abs(self.x), abs(self.y)) > self.reach:
            raise Obstacle("edge of the square")
        self.sent = list(safe)
        self.hw.drive(*safe)
        self.sleep(TICK_S)

    def halt(self, pause: float = 0.25) -> None:
        self.hw.stop()
        self.sent = [0.0, 0.0]
        end = self.clock() + pause
        while self.clock() < end:
            self.sleep(TICK_S)
            self._odometry()

    # ---------- movements ----------
    def straight(self, cm: float) -> None:
        """Forward, or backward when cm is negative, holding the heading."""
        sign = 1 if cm >= 0 else -1
        self.go_to(self.x + cm * math.cos(self.heading), self.y + cm * math.sin(self.heading), sign < 0, False)

    def go_to(self, x: float, y: float, backward: bool = False, face: bool = True) -> None:
        sign = -1 if backward else 1
        bearing = math.atan2(y - self.y, x - self.x)
        if math.hypot(x - self.x, y - self.y) < 2:
            return
        if face:
            self.turn(math.degrees(wrap(bearing + (math.pi if backward else 0) - self.heading)))
            bearing = math.atan2(y - self.y, x - self.x)
        while True:
            # what is left along the line: passing the target ends it too, so it never circles around it
            left = (x - self.x) * math.cos(bearing) + (y - self.y) * math.sin(bearing)
            if left < 0.7:
                break
            aim = math.atan2(y - self.y, x - self.x) if left > 8 else bearing
            error = wrap(aim + (math.pi if backward else 0) - self.heading)
            self.tick(sign * min(self.speed, max(3.0, 2.5 * left)), max(-1.0, min(1.0, 2.5 * error)))
        self.halt()

    def turn(self, degrees: float) -> None:
        """Spin on the spot; left is positive."""
        goal = self.heading + math.radians(degrees)
        top = self._turn_rate()
        while abs(left := goal - self.heading) > math.radians(1.5):
            self.tick(0, math.copysign(min(top, max(0.35, 4 * abs(left))), left))
        self.halt()

    def arc(self, radius: float, degrees: float) -> None:
        """Curve forward; left is positive."""
        goal = self.heading + math.radians(degrees)
        side = math.copysign(1, degrees)
        v = self.speed / (1 + self.track / 2 / radius)  # the outer track then runs at full speed
        while (goal - self.heading) * side > 0.05:
            self.tick(v, side * v / radius)
        self.halt()

    def _turn_rate(self) -> float:
        return min(2.0, 0.7 * self.speed / (self.track / 2))

    def _time_home(self) -> float:
        """Seconds to drive back to the middle and face the way it started."""
        away = math.hypot(self.x, self.y)
        turns = abs(wrap(-self.heading))
        if away > 3:
            back = math.atan2(-self.y, -self.x)
            turns = abs(wrap(back - self.heading)) + abs(wrap(-back))
        return 2.5 + away / self.speed + turns / self._turn_rate()

    def home(self) -> None:
        self.go_to(0, 0)
        self.turn(math.degrees(wrap(-self.heading)))

    # ---------- the run ----------
    def moves(self):
        p = 0.8 * self.reach
        yield "forward", lambda: self.go_to(p, 0)
        yield "backward to the middle", lambda: self.go_to(0, 0, backward=True)
        yield "spin left 360", lambda: self.turn(360)
        yield "spin right 360", lambda: self.turn(-360)
        # left turns here and right turns around the square: a turning error then mostly cancels out
        yield "one-track turn right", lambda: self.arc(self.track / 2, -90)
        yield "one-track turn left", lambda: self.arc(self.track / 2, 90)
        yield "circle", lambda: self.arc(p / 2, 360)
        yield "to the first corner", lambda: self.go_to(p, p)
        for n, (x, y) in enumerate(((p, -p), (-p, -p), (-p, p), (p, p)), 1):
            yield f"square, side {n}", lambda x=x, y=y: self.go_to(x, y)
        yield "backward to the middle", lambda: self.go_to(0, 0, backward=True)

    def back_off(self, why: str) -> None:
        self.halt()
        self.say(f"        {why}: backing off")
        if why != "edge of the square":
            try:
                self.straight(-12)
            except Obstacle:  # the edge is right behind: stay
                self.halt()

    def run(self) -> None:
        self.reserve_home = True
        try:
            while True:
                for name, move in self.moves():
                    self.say(f"{self.clock() - self.started:5.1f} s  {name}")
                    try:
                        move()
                    except Obstacle as e:
                        self.back_off(str(e))
        except TimeUp:
            pass
        self.reserve_home = False
        self.halt()
        self.say(f"{self.clock() - self.started:5.1f} s  back to the middle")
        try:
            self.home()
        except TimeUp:
            pass
        except Obstacle as e:
            self.say(f"        {e}: staying here")
        self.halt()
        self.say(f"{self.clock() - self.started:5.1f} s  done, {math.hypot(self.x, self.y):.0f} cm from the start")

    def check(self) -> None:
        """Wheels in the air: about a second of every movement, to see each one turns the right way."""
        for name, v, w in (
            ("forward: both wheels forward", 1, 0), ("backward: both wheels backward", -1, 0),
            ("left: left wheel backward, right wheel forward", 0, 1),
            ("right: left wheel forward, right wheel backward", 0, -1),
        ):  # fmt: skip
            self.say(name)
            before, end = self.encoders, self.clock() + 1.5
            while self.clock() < end:
                self.tick(v * self.speed / 2, w * self._turn_rate() / 2)
            self.halt(1.0)
            left, right = (self.encoders[i] - before[i] for i in (0, 1))
            self.say(f"    turned: left {left:+.0f}, right {right:+.0f} degrees")


def load_env() -> None:
    """The service gets .env from systemd; this is started by hand."""
    env = Path(__file__).resolve().parent.parent / ".env"
    for line in env.read_text(encoding="utf-8").splitlines() if env.exists() else ():
        key, eq, value = line.partition("=")
        if eq and key.strip().startswith("ROVER_"):
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def stop_signal(num, _frame):
    raise Abort(f"stopped ({signal.Signals(num).name})")


def main() -> int:
    load_env()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=float, default=60)
    ap.add_argument("--side-ft", type=float, default=5, help="side of the square")
    ap.add_argument("--speed", type=float, default=360, help="motor degrees a second, 100-400")
    ap.add_argument("--check", action="store_true", help="short test of every movement, wheels in the air")
    ap.add_argument("--calibrate", choices=["forward", "turn"])
    ap.add_argument("--no-ultrasonic", action="store_true", help="drive blind: only on an empty floor, watching it")
    ap.add_argument("--mock", action="store_true", help="simulated motors")
    args = ap.parse_args()

    cfg = RoverConfig.from_env()
    size = cfg.size_cm
    half = args.side_ft * FT / 2
    reach = half - size * math.sqrt(0.5) - MARGIN_CM  # for the rover's middle, corners of its body inside
    if not cfg.calibrated:
        print("Not calibrated (ROVER_WHEEL_CM, ROVER_TRACK_CM): distances are a guess, using less of the square.")
        reach *= UNCALIBRATED
    if reach < 15:
        ap.error("the square is too small for this rover")

    # A dropped SSH session must stop the motors too: the BrickPi keeps the last speed for ever.
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop_signal)

    hw = None
    service = not args.mock and subprocess.run(["systemctl", "is-active", "-q", SERVICE], check=False).returncode == 0
    try:
        if service:
            subprocess.run(["sudo", "-n", "systemctl", "stop", SERVICE], check=True)
        hw = MockHardware(cfg) if args.mock else BrickPiHardware(cfg)
        blind = args.no_ultrasonic or args.check or args.mock
        if not blind:
            print("waiting for the ultrasonic ...", flush=True)
            end = time.monotonic() + ULTRASONIC_WARMUP_S + 4
            while not hw.ultrasonic_ok() and time.monotonic() < end:
                hw.distance_cm()
                time.sleep(0.2)
            if not hw.ultrasonic_ok():
                raise Abort(f"no ultrasonic on {cfg.ultrasonic_port}: plug it in, or use --no-ultrasonic")
        print(f"battery {hw.battery_v()} V, stays within {reach + size / 2:.0f} cm of the middle. Starting in", end="")
        for n in (3, 2, 1):
            print(f" {n}", end="", flush=True)
            time.sleep(1)
        print(flush=True)
        seconds = max(5.0, min(args.seconds, 300.0))
        p = Patrol(
            hw, cfg, reach, max(100.0, min(args.speed, 400.0)), seconds,
            say=lambda s: print(s, flush=True),
        )  # fmt: skip
        if args.check:
            p.check()
        elif args.calibrate == "forward":
            p.reach = 60
            p.straight(50)
            print("Measure how far it went. New value for .env:")
            print(f"  ROVER_WHEEL_CM = {cfg.wheel_cm} x measured cm / 50")
        elif args.calibrate == "turn":
            p.turn(720)
            print("It should have turned exactly twice. New value for .env:")
            print(f"  ROVER_TRACK_CM = {cfg.track_cm} x 720 / degrees it really turned")
        else:
            p.run()
        return 0
    except (Abort, Obstacle, TimeUp) as e:
        print(f"\nSTOPPED: {e or 'time is up'}", file=sys.stderr)
        return 1
    finally:
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):  # nothing may interrupt the stopping
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), signal.SIG_IGN)
        try:
            if hw:
                hw.stop()
                hw.close()
        finally:
            if service:
                subprocess.run(["sudo", "-n", "systemctl", "start", SERVICE], check=False)


if __name__ == "__main__":
    sys.exit(main())
