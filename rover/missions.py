"""What the rover does on its own: patrol the square, find a belt, go home, stand guard, draw the map of the
room, and measure its own wheels.

A mission runs in its own thread and only asks for track speeds (`Controller.mission_drive`). The server's
control loop stays the one that moves the motors: it applies rover/safety.py and stops when a mission has said
nothing for half a second. Any other command (a drive button, Idle, Follow, another mission) ends it.
"""

import logging
import math
import threading
import time

from rover import calibrate
from rover.controller import ANIMALS, Controller
from rover.locate import BeltLocator
from rover.patrol import FT, MARGIN_CM, UNCALIBRATED, Abort, Obstacle, Patrol
from rover.pose import wrap

log = logging.getLogger("missions")
TICK_S = 0.05
BELT_MOVES_G = 0.05  # belt activity above this: its wearer is moving (lying on a table: ~0.02)
BODY_MOVES = 0.15  # body heights a second in the picture


class Cancelled(Exception):
    """Somebody gave another command."""


class Mission(threading.Thread):
    mode = ""
    drives = True  # needs the ultrasonic
    measures = True  # needs to know its position, so the wheels must be calibrated
    max_s = 300.0

    def __init__(self, rover, options: dict):
        super().__init__(daemon=True, name=f"mission-{self.mode}")
        self.rover, self.opt = rover, options
        self.info: dict = {}  # shown on the dashboard
        self.started = time.time()
        self.doing = ""  # what drive_to() is for, to show again after a wait

    # ---------- life ----------
    def refuse(self) -> str | None:
        """Why it cannot start, in words for the dashboard."""
        r = self.rover
        if r.battery is not None and r.battery < r.cfg.battery_min_v:
            return f"battery low ({r.battery:.1f} V)"
        if r.mock:
            return None
        if self.drives and not r.hw.ultrasonic_ok():
            return f"no ultrasonic on {r.cfg.ultrasonic_port}: it would drive blind"
        if self.measures and not r.cfg.calibrated:
            return "the wheels are not calibrated yet: press Calibrate first"
        return None

    def run(self) -> None:
        result = "done"
        try:
            self.body()
        except Cancelled:
            return  # the new command already set mode and state
        except (Abort, Obstacle) as e:
            result = f"stopped: {e}"
        except Exception as e:
            log.exception("mission %s", self.mode)
            result = f"stopped: {type(e).__name__}"
        finally:
            self.rover.radio_fast(False)
        with self.rover.lock:
            if self.rover.mission is self and self.rover.controller.mode == self.mode:
                self.rover.controller.set_mode("idle")
                result = self.info.get("result", result)
                self.rover.last_mission = {"name": self.mode, "result": result, "ts": time.time()}

    def body(self) -> None:
        raise NotImplementedError

    def say(self, text: str) -> None:
        self.rover.controller.state = f"{self.mode}: {text.strip()}"

    # ---------- driving (the calls rover.patrol.Patrol makes on the hardware) ----------
    def alive(self) -> None:
        if self.rover.mission is not self or self.rover.controller.mode != self.mode:
            raise Cancelled
        if time.time() - self.started > self.max_s + 30:
            raise Abort("took too long")

    def drive(self, left: float, right: float) -> None:
        with self.rover.lock:
            self.alive()
            self.rover.controller.mission_drive(left, right, time.time())

    def stop(self) -> None:
        self.drive(0.0, 0.0)

    def wheel_degrees(self):
        return self.rover.hw.wheel_degrees()

    def battery_v(self):
        return self.rover.battery

    def distance_cm(self):
        return self.rover.safety.distance

    # ---------- moving around ----------
    def wait(self, seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            self.stop()
            time.sleep(TICK_S)

    def turn(self, degrees: float, rate: float = 1.0, each=lambda: False) -> bool:
        """Spin on the spot (left positive). `each()` runs every tick; True from it ends the turn."""
        odo = self.rover.odo
        goal, end = odo.heading + math.radians(degrees), time.time() + 4 + abs(math.radians(degrees)) / rate * 2
        while abs(left := goal - odo.heading) > 0.05:
            if each():
                self.stop()
                return True
            if time.time() > end:
                raise Abort("it does not turn as told: check the motors")
            self.drive(*odo.wheels_for(0, math.copysign(min(rate, max(0.35, 3 * abs(left))), left)))
            time.sleep(TICK_S)
        self.stop()
        return False

    def drive_to(self, goal, seconds: float = 40, each=lambda: False) -> bool:
        """Around obstacles to `goal` (x, y) or to what goal() says now. False when it gave up."""
        r, end = self.rover, time.time() + seconds
        r.nav.reset()
        self.doing = r.controller.state.removeprefix(f"{self.mode}: ")
        while time.time() < end:
            pose, to = r.odo.get(), goal() if callable(goal) else goal
            r.goal = to
            if math.hypot(to[0] - pose[0], to[1] - pose[1]) < 8 or each():
                self.stop()
                return True
            v, w = r.nav.steer(pose, to, r.safety.distance, time.time())
            blocked = v > 0 and r.safety.person_close
            if blocked:
                v = 0.0  # wait until they have gone; turning to go around them is fine
            self.say(f"{r.safety.who} in the way" if blocked else self.doing)
            self.drive(*r.odo.wheels_for(v, w))
            time.sleep(TICK_S)
        self.stop()
        return False


class PatrolMission(Mission):
    """The one-minute square of rover/patrol.py, counting who the camera sees on the way."""

    mode = "patrol"

    def drive(self, left: float, right: float) -> None:
        super().drive(left, right)
        if left + right > 0 and self.rover.safety.person_close:
            raise Obstacle(f"{self.rover.safety.who} close")

    def body(self) -> None:
        r, cfg = self.rover, self.rover.cfg
        seconds = max(15.0, min(float(self.opt.get("seconds") or 60), 300.0))
        self.max_s = seconds
        half = float(self.opt.get("side_ft") or 5) * FT / 2
        reach = half - cfg.size_cm * math.sqrt(0.5) - MARGIN_CM
        if not cfg.calibrated:
            reach *= UNCALIBRATED
        if reach < 15:
            raise Abort("the square is too small for this rover")
        r.tracker_reset()
        counter = threading.Thread(target=self.count, daemon=True)
        counter.start()
        Patrol(self, cfg, reach, 360, seconds, clock=time.monotonic, say=self.say).run()
        seen = self.info.get("counted", {})
        text = ", ".join(f"{n} {label}" for label, n in seen.items()) or "nobody seen"
        self.info["result"] = f"done: {text}"
        r.event("patrol", f"Patrol finished: {text}", photo=False)

    def count(self) -> None:
        known: dict[int, str] = {}
        while self.rover.mission is self and self.rover.controller.mode == self.mode:
            for tid, t in list(self.rover.tracker.tracks.items()):
                if tid not in known and t.hits >= 5 and (t.label == "person" or t.label in ANIMALS):
                    known[tid] = t.label
                    self.rover.event("seen", f"Patrol: {t.label} seen", send=False)
            self.info["counted"] = {lb: list(known.values()).count(lb) for lb in sorted(set(known.values()))}
            time.sleep(0.2)


class HomeMission(Mission):
    mode = "home"

    def body(self) -> None:
        self.say("driving home")
        x, y, _ = self.rover.odo.get()
        there = self.drive_to((0.0, 0.0), 30 + math.hypot(x, y) / 5)
        if not there:
            raise Abort("no way home found")
        self.turn(math.degrees(wrap(-self.rover.odo.heading)))
        self.info["result"] = "home (by wheel counting, so a little off)"


class ScanMission(Mission):
    """Turn once on the spot and draw what stands around it."""

    mode = "scan"

    def body(self) -> None:
        self.say("looking around to draw the map")
        self.turn(375, rate=0.7)
        self.info["result"] = "the map is drawn"


class CalibrateMission(Mission):
    """Measure track width and wheel size with the ultrasonic (rover/calibrate.py)."""

    mode = "calibrate"
    measures = False
    SPIN_DPS = 130.0
    DRIVE_DPS = 110.0

    def turned(self) -> tuple[float, float]:
        """Motor degrees turned (left positive) and driven so far."""
        left, right = self.wheel_degrees()
        return (right - left) / 2, (right + left) / 2

    def body(self) -> None:
        self.say("turning on the spot to measure the track width")
        angles, cms, last, turn = [], [], 0.0, None
        start, end = self.turned()[0], time.time() + 75
        while turn is None:
            if time.time() > end:
                raise Abort("everything around it looks the same: put it where walls or boxes are 40-150 cm away")
            self.drive(-self.SPIN_DPS, self.SPIN_DPS)
            time.sleep(TICK_S)
            now = self.turned()[0] - start
            if now > (angles[-1] if angles else -1):
                angles.append(now)
                cms.append(self.distance_cm())
            if now - last > 60:
                last = now
                turn = calibrate.full_turn(angles, cms)
        self.wait(0.5)
        aim = self.flat_side(angles, cms, turn)
        if aim is None:
            raise Abort("no wall or box 55-170 cm away to drive towards")
        self.say("driving towards a wall and back to measure the wheels")
        here = self.turned()[0] - start
        self.spin_to(start + here + (aim - here + turn / 2) % turn - turn / 2)
        self.wait(0.6)
        slopes, drove = [], 0.0
        for way in (1, -1):
            slope, drove = self.run_straight(way, drove)
            slopes.append(slope)
            self.wait(0.6)
        good = [s for s in slopes if s]
        if not good or max(good) > 1.15 * min(good):
            raise Abort("the distances do not fit a straight drive: is something moving there, or do the tracks slip?")
        slope = sum(good) / len(good)
        wheel, track = calibrate.wheel_size(slope), calibrate.track_width(turn, slope)
        if not (3 < wheel < 15 and 6 < track < 60):
            raise Abort(f"impossible result (wheel {wheel:.1f}, track {track:.1f} cm)")
        self.rover.calibrated(wheel, track)
        self.info["result"] = f"done: wheel {wheel:.1f} cm, track {track:.1f} cm. Home is here now"

    @staticmethod
    def flat_side(angles, cms, turn: float) -> float | None:
        """Where, during the last turn, it faced something squarely: the nearest point of a side."""
        pts = [(a, c) for a, c in zip(angles, cms, strict=True) if a > angles[-1] - turn]
        best = None
        for a, c in pts:
            near = [d for b, d in pts if abs((b - a + turn / 2) % turn - turn / 2) < turn / 24]  # 15 degrees each way
            if c is None or not 55 <= c <= 170 or any(d is None for d in near):
                continue
            low = min(near)
            # a side is nearest where it faces it and gets only a little farther next to that
            if c <= low + 1.5 and max(near) < 1.25 * low + 5 and (best is None or c < best[1]):
                best = (a, c)
        return best[0] if best else None

    def spin_to(self, goal: float) -> None:
        end = time.time() + 25
        while abs(left := goal - self.turned()[0]) > 5:
            if time.time() > end:
                raise Abort("it does not turn as told: check the motors")
            rate = math.copysign(min(self.SPIN_DPS, max(50.0, 2 * abs(left))), left)
            self.drive(-rate, rate)
            time.sleep(TICK_S)
        self.stop()

    def run_straight(self, way: int, limit: float) -> tuple[float | None, float]:
        """Towards the wall until 40 cm are done or it is near; back again by the same motor degrees."""
        side, start = self.turned()
        first, degrees, cms = self.distance_cm(), [], []
        end = time.time() + 15
        while time.time() < end:
            off, now = self.turned()
            drove, cm = abs(now - start), self.distance_cm()
            if cm is not None:
                degrees.append(drove)
                cms.append(cm)
            if way > 0:
                if self.rover.safety.person_close:
                    raise Abort(f"{self.rover.safety.who} in the way")
                near = self.rover.cfg.stop_distance_cm + 8
                if cm is not None and first is not None and (first - cm > 40 or cm < near):
                    break
            elif drove >= limit:
                break
            fix = max(-30.0, min(30.0, 2 * (side - off)))  # keep both tracks even
            self.drive(way * self.DRIVE_DPS - fix, way * self.DRIVE_DPS + fix)
            time.sleep(TICK_S)
        self.stop()
        return calibrate.cm_per_degree(degrees, cms), abs(self.turned()[1] - start)


class GuardMission(Mission):
    """Stand still (or look around slowly) and send a photo when a person or dog shows up."""

    mode = "guard"
    measures = False
    max_s = 12 * 3600.0
    WATCH = ("person", "dog")
    QUIET_S = 120.0

    def __init__(self, rover, options):
        super().__init__(rover, options)
        self.drives = bool(options.get("look_around"))

    def body(self) -> None:
        last, turned = -1e9, time.time()
        while True:
            self.stop()
            self.say("watching")
            for d in self.rover.dets:
                t = self.rover.tracker.tracks.get(d.track_id)
                if d.label in self.WATCH and d.confidence >= 0.5 and t and t.hits >= 3:
                    self.say(f"{d.label} here")
                    if time.time() - last > self.QUIET_S:
                        last = time.time()
                        self.info["alarms"] = self.info.get("alarms", 0) + 1
                        self.rover.event("guard", f"Guard: {d.label} in view")
                    turned = time.time()
            if self.drives and time.time() - turned > 8:
                self.turn(60, rate=0.6)
                turned = time.time()
            time.sleep(0.15)


class FindMission(Mission):
    """Go to the animal (or person) wearing a belt: by signal strength into its area, then by camera."""

    mode = "find"
    LABELS = ("person", *ANIMALS)

    def body(self) -> None:
        r = self.rover
        self.belt = str(self.opt.get("belt") or "C001")
        self.info.update(belt=self.belt, dbm=None)
        self.locator, self._read_at, self._signal_at = BeltLocator(), 0.0, time.time()
        r.radio_fast(True)
        r.controller.set_target("auto")
        self.say(f"listening for {self.belt}")
        end = time.time() + 6
        while r.radio.strength(self.belt) is None:
            if time.time() > end:
                raise Abort(f"belt {self.belt} not heard: is it on and within about 20 m?")
            self.wait(0.2)
        self.say("looking around")
        self.turn(360, each=self.sense)
        tries = 0
        while time.time() - self.started < self.max_s:
            if not self.near():
                self.go_closer()
            if self.near() or tries:
                if self.by_camera():
                    return
                tries += 1
                if tries >= 3:
                    break
        raise Abort(f"the signal of {self.belt} is strong here, but the camera finds nobody" if self.near() else
                    f"did not get to {self.belt}")  # fmt: skip

    # ---------- by signal ----------
    def sense(self) -> bool:
        """Take in a new signal reading if there is one; True when the belt is close."""
        now = time.time()
        if now - self._read_at >= 0.5:
            self._read_at = now
            dbm = self.rover.radio.strength(self.belt)
            self.info["dbm"] = dbm
            if dbm is not None:
                self._signal_at = now
                x, y, _ = self.rover.odo.get()
                self.locator.update(x, y, dbm)
                self.rover.belt_at = self.locator.estimate()
            elif now - self._signal_at > 15:
                raise Abort(f"lost the signal of {self.belt}")
        return False

    def near(self) -> bool:
        dbm = self.info.get("dbm")
        return dbm is not None and dbm >= self.rover.cfg.belt_near_dbm

    def close(self) -> bool:
        self.sense()
        return self.near()

    def go_closer(self) -> None:
        """A short loop, because one spot tells no direction, then towards the best guess."""
        self.say("comparing the signal at a few spots")
        x, y, h = self.rover.odo.get()
        for ahead, left in ((70, 0), (10, 70), (-50, -30)):
            spot = (x + ahead * math.cos(h) - left * math.sin(h), y + ahead * math.sin(h) + left * math.cos(h))
            if self.drive_to(spot, 12, each=self.close) and self.near():
                return
        self.say(f"going towards {self.belt}")
        self.drive_to(lambda: self.locator.estimate()[:2], 45, each=self.close)

    # ---------- by camera ----------
    def in_view(self) -> list[int]:
        tracks = self.rover.tracker.tracks
        ids = [d.track_id for d in self.rover.dets if d.label in self.LABELS]
        return [i for i in ids if i in tracks and tracks[i].hits >= 3]

    def by_camera(self) -> bool:
        self.say(f"{self.belt} is near: looking for who wears it")
        found: list[int] = []
        for _ in range(9):
            self.wait(0.9)
            found = self.in_view()
            if found:
                break
            self.turn(42, rate=0.8, each=self.sense)
        if not found:
            return False
        who = found[0] if len(found) == 1 else self.which(found)
        label = self.rover.tracker.tracks[who].label if who in self.rover.tracker.tracks else "target"
        if not self.approach(who):
            return False
        self.sense()
        why = self.opt.get("reason")
        sure = "only one here" if len(found) == 1 else "moves like the belt"
        if self.info.get("asked"):
            sure = "chosen on the dashboard"
        text = f"{self.belt}: reached a {label} ({sure}, signal {self.info['dbm'] or 0:.0f} dBm)"
        text += f". {why}" if why else ""
        self.info["result"] = text
        self.rover.event("found", text)
        return True

    def which(self, ids: list[int]) -> int:
        """Several in view: who moves when the belt moves? Asks when that does not settle it."""
        self.say("several here: comparing who moves with the belt")
        since = time.time()
        self.wait(12)
        activity = self.rover.belt_activity(self.belt, since)
        moved = {i: self.rover.tracker.moved(i, since) for i in ids}
        match = same_movement(activity, moved)
        if match is not None:
            return match
        self.info["asked"] = True
        self.say("several here, cannot tell who: tap the right one in the video")
        self.rover.event("ask", f"{self.belt}: several in view, tap the right one on the Rover page")
        end = time.time() + 60
        while time.time() < end:
            self.wait(0.2)
            kind, value = self.rover.controller.want
            if kind == "track":
                return value
        raise Abort("several near the belt and nobody chose one")

    def approach(self, track_id: int) -> bool:
        """With the follow controller, until it holds its distance."""
        r = self.rover
        ctl = Controller(r.cfg, r.cfg.visit_gap_cm)
        ctl.set_mode("follow")
        ctl.set_target("track", track_id)
        ctl._target_seen_at = time.time()
        seq, held, raw, end = -1, None, (0.0, 0.0), time.time() + 60
        r.detour = None
        while time.time() < end:
            with r.vlock:
                dets, (h, w), now_seq, seen_from = r.dets, r.frame_hw, r.dets_seq, r.dets_heading
            if now_seq != seq:
                seq = now_seq
                raw = ctl.follow(
                    dets, w, h, time.time(), r.odo.heading, r.safety.distance, seen_from, r.beings.distances()
                )
                r.controller.target = ctl.target
            elif ctl.driving:
                raw = ctl.steer(time.time(), r.odo.heading, r.safety.distance)
            out = r.go_round(ctl, *raw, w, r.safety.distance, time.time())
            self.say(ctl.state.removeprefix("follow: "))
            if ctl.lost and not r.detour:
                return False
            holding = ctl.driving and not r.detour and ("holding" in ctl.state or "too close" in ctl.state)
            held = (held or time.time()) if holding else None
            if held and time.time() - held > 1.0:
                self.stop()
                return True
            if r.safety.person_close and sum(out) > 0:
                out = (0.0, 0.0)
            self.drive(*out)
            time.sleep(TICK_S)
        return False


def same_movement(activity: float | None, moved: dict[int, float | None]) -> int | None:
    """The one track that moves (or rests) like the belt does, or None when it is not clear."""
    if activity is None or any(m is None for m in moved.values()):
        return None
    belt = activity > BELT_MOVES_G
    match = [i for i, m in moved.items() if (m > BODY_MOVES) == belt]
    return match[0] if len(match) == 1 else None


KINDS = {
    m.mode: m for m in (PatrolMission, FindMission, HomeMission, GuardMission, ScanMission, CalibrateMission)
}
