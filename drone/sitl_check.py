"""Fly the S550 setup in ArduPilot SITL before flying it for real.

Loads the real parameter files (drone/ardupilot/s550_restore_4.7.1.param + s550_landing.param)
into a simulated hexacopter, runs the Pi's own code (FlightLink, LandingGuard, MissionManager) on a
second MAVLink port exactly as on TELEM2, and checks the things that went wrong in the logs:

  arm_refused_low_battery   a 10.3 V battery must NOT arm (BATT_ARM_VOLT 11.4, pre-arm checks on)
  soft_land                 LAND from 10 m touches down at <= 0.5 m/s, rated OK by the Pi
  battery_failsafe_lands    battery sags to 10.3 V in the air -> ArduPilot switches to LAND itself
  guard_hold_and_resume     a cow on the landing spot at 4 m -> Pi asks BRAKE; spot clear -> LAND again
  mission_hover             Pi uploads hover:alt=8,time=10; arm, AUTO: takes off, hovers, lands itself

Start SITL first (Windows build from firmware.ardupilot.org/Tools/MissionPlanner/sitl/CopterStable,
plus Tools/autotest/default_params/copter.parm from the ArduPilot repo), in its own folder:
    python -m drone.sitl_check --write-defaults s550_sitl.parm
    del eeprom.bin          (fresh start; don't use -w: SITL re-runs it on every reboot and wipes the params)
    ArduCopter.exe --model hexa --defaults copter.parm,s550_sitl.parm -I0 --home -35.363261,149.165230,584,353
then:
    python -m drone.sitl_check                      # all checks, about 10 minutes
    python -m drone.sitl_check soft_land            # just one
"""

import argparse
import logging
import sys
import time
from collections import deque
from pathlib import Path

import numpy as np
from pymavlink import mavutil

from drone.flight import FlightLink
from drone.landing_guard import GuardConfig, LandingGuard
from drone.mission import MissionManager
from rover.vision import Det

log = logging.getLogger("sitl")
PACK_AH: float | None = None  # --pack-ah
HERE = Path(__file__).parent / "ardupilot"

# Taken from the real files, so SITL tests what goes on the Pixhawk. Hardware-only settings (serial
# ports, sensor pins, calibration offsets, IDs) stay at SITL's own values.
FROM_FILES = (
    "FRAME_CLASS", "FRAME_TYPE", "ARMING_SKIPCHK", "BATT_ARM_VOLT", "BATT_LOW_VOLT", "BATT_CRT_VOLT",
    "BATT_LOW_TIMER", "BATT_FS_LOW_ACT", "BATT_FS_CRT_ACT", "LAND_SPD_MS", "LAND_ALT_LOW_M",
    "LAND_SPD_HIGH_MS", "WP_SPD_DN", "PILOT_SPD_DN", "RTL_ALT_M", "RTL_ALT_FINAL_M", "LAND_REPOSITION",
    "FENCE_ENABLE", "FENCE_TYPE", "FENCE_ALT_MAX", "FENCE_RADIUS", "FENCE_ACTION", "FS_THR_ENABLE",
    "MOT_THST_HOVER", "FLTMODE1", "FLTMODE2", "FLTMODE3", "FLTMODE4", "FLTMODE5", "FLTMODE6",
    "RNGFND1_ORIENT", "RNGFND1_MIN", "RNGFND1_MAX", "RNGFND1_GNDCLR",
)  # fmt: skip
SITL_ONLY = {
    "SIM_BATT_VOLTAGE": 12.6,  # a charged 3S
    "SIM_BATT_CAP_AH": 3.3,
    "BATT_CAPACITY": 3300,
    "RNGFND1_TYPE": 100,  # SITL's simulated LiDAR stands in for the Benewake on SERIAL4
    "RC_OVERRIDE_TIME": -1,  # the test's throttle "stick" never times out (it is released explicitly)
}


def read_param_file(path: Path) -> dict[str, float]:
    out = {}
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "," in line:
            k, v = line.split(",", 1)
            out[k.strip()] = float(v)
    return out


def wanted_params() -> dict[str, float]:
    merged = read_param_file(HERE / "s550_restore_4.7.1.param")
    merged.update(read_param_file(HERE / "s550_landing.param"))
    p = {k: merged[k] for k in FROM_FILES if k in merged}
    p.update(SITL_ONLY)
    return p


class Gcs:
    """The test's own ground-station link (SERIAL0). Single-threaded: call pump() to read."""

    def __init__(self, url: str):
        self.url = url
        self.texts: deque[tuple[float, str]] = deque(maxlen=200)
        self.connect()

    def connect(self, timeout: float = 60) -> None:
        end = time.time() + timeout
        while True:
            try:
                self.m = mavutil.mavlink_connection(self.url, source_system=255, source_component=190)
                if self.m.wait_heartbeat(timeout=10):
                    break
            except OSError:
                pass
            if time.time() > end:
                raise SystemExit(f"no SITL on {self.url}: start ArduCopter.exe first")
            time.sleep(2)
        self.armed, self.mode, self.alt, self.volt, self.landed = False, "", 0.0, None, None
        self._thr: int | None = None
        self._thr_sent = 0.0
        self.m.mav.request_data_stream_send(self.m.target_system, self.m.target_component, 0, 5, 1)

    def pump(self, secs: float = 0.0) -> None:
        end = time.time() + secs
        while True:
            if self._thr and time.time() - self._thr_sent > 0.1:  # 0.1 s here = 0.8 s at --speedup 8
                self._send_thr(self._thr)
            msg = self.m.recv_match(blocking=secs > 0, timeout=0.2)
            if msg is not None:
                self._handle(msg)
            elif time.time() >= end:
                return
            if time.time() >= end and secs > 0:
                return

    def _handle(self, msg) -> None:
        k = msg.get_type()
        if k == "HEARTBEAT" and msg.get_srcComponent() == 1 and msg.type != mavutil.mavlink.MAV_TYPE_GCS:
            self.armed = bool(msg.base_mode & mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
            self.mode = mavutil.mode_string_v10(msg)
        elif k == "GLOBAL_POSITION_INT":
            self.alt = msg.relative_alt / 1000.0
        elif k == "SYS_STATUS" and msg.voltage_battery not in (0, 65535):
            self.volt = msg.voltage_battery / 1000.0
        elif k == "EXTENDED_SYS_STATE":
            self.landed = msg.landed_state
        elif k == "STATUSTEXT":
            self.texts.append((time.time(), msg.text))
            log.info("autopilot: %s", msg.text)

    def wait(self, cond, timeout: float, what: str) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            self.pump(0.2)
            if cond():
                return True
        log.warning("timed out after %.0f s waiting for %s", timeout, what)
        return False

    def set_param(self, name: str, value: float) -> bool:
        for _ in range(3):
            self.m.param_set_send(name, value)
            end = time.time() + 2
            while time.time() < end:
                msg = self.m.recv_match(type="PARAM_VALUE", blocking=True, timeout=0.5)
                if msg is not None and msg.param_id == name:
                    return abs(msg.param_value - value) < 1e-3 * max(1, abs(value))
        return False

    def set_mode(self, mode: str) -> bool:
        self.m.set_mode(self.m.mode_mapping()[mode])
        return self.wait(lambda: self.mode == mode, 5, f"mode {mode}")

    def arm(self, timeout: float = 5) -> bool:
        self.m.mav.command_long_send(
            self.m.target_system, self.m.target_component, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
            0, 1, 0, 0, 0, 0, 0, 0,
        )  # fmt: skip
        return self.wait(lambda: self.armed, timeout, "arming")

    def takeoff(self, alt: float) -> bool:
        if not (self.set_mode("GUIDED") and self.arm()):
            return False
        self.m.mav.command_long_send(
            self.m.target_system, self.m.target_component, mavutil.mavlink.MAV_CMD_NAV_TAKEOFF,
            0, 0, 0, 0, 0, 0, 0, alt,
        )  # fmt: skip
        return self.wait(lambda: self.alt >= alt * 0.9, 60, f"climb to {alt} m")

    def rc_throttle(self, pwm: int) -> None:
        """Hold the throttle stick at `pwm` (0 = give it back). ArduPilot drops an override after
        RC_OVERRIDE_TIME (3 s), so pump() keeps resending it."""
        self._thr = pwm or None
        self._send_thr(pwm)

    def _send_thr(self, pwm: int) -> None:
        v = [65535] * 8
        v[2] = pwm
        self.m.mav.rc_channels_override_send(self.m.target_system, self.m.target_component, *v)
        self._thr_sent = time.time()

    def used_mah(self) -> float:
        msg = self.m.recv_match(type="BATTERY_STATUS", blocking=True, timeout=5)
        return float(msg.current_consumed) if msg is not None and msg.current_consumed >= 0 else 0.0

    def said(self, text: str, since: float) -> bool:
        return any(t >= since and text.lower() in s.lower() for t, s in self.texts)

    def reboot(self) -> None:
        self.m.reboot_autopilot()
        time.sleep(3)
        self.m.close()
        self.connect()


class ScriptedDetector:
    """Stands in for YOLO: reports a cow in the middle of the picture while `cow` is True."""

    name = "scripted"

    def __init__(self):
        self.cow = False

    def detect(self, frame):
        if not self.cow:
            return []
        h, w = frame.shape[:2]
        return [Det("cow", 0.9, (w * 0.4, h * 0.4, w * 0.6, h * 0.6))]


class Pi:
    """The drone Pi's code on SITL's second port, fed blank camera frames."""

    def __init__(self, url: str, mission: str | None = None):
        self.link = FlightLink(url)
        self.detector = ScriptedDetector()
        self.mission = MissionManager(self.link, mission, pad=False) if mission else None
        self.guard = LandingGuard(self.link, self.detector, True, GuardConfig(marker_ids=()), mission=self.mission)
        self.frame = np.full((480, 640, 3), (40, 120, 40), np.uint8)  # grass

    def feed(self) -> None:
        self.guard.offer(self.frame)

    def close(self) -> None:
        self.guard.close()
        self.link.close()


def write_defaults(path: Path) -> None:
    """SITL defaults file with the S550 settings: start SITL with --defaults copter.parm,<path>, so
    they are there from boot (and after every reboot) without a parameter upload."""
    path.write_text("".join(f"{k},{v:g}\n" for k, v in wanted_params().items()))
    print(f"wrote {path}")


def setup(g: Gcs) -> None:
    params = wanted_params()
    wrong = []
    for k, v in params.items():
        g.m.param_fetch_one(k)
        msg = g.m.recv_match(type="PARAM_VALUE", blocking=True, timeout=3)
        while msg is not None and msg.param_id != k:
            msg = g.m.recv_match(type="PARAM_VALUE", blocking=True, timeout=3)
        if msg is None or abs(msg.param_value - v) > 1e-3 * max(1, abs(v)):
            wrong.append(k)
    if wrong:  # SITL started without the defaults file: set them, reboot (RNGFND1_* appear after it)
        log.info("setting %d parameters: %s", len(wrong), wrong)
        for _ in range(2):
            for k in wrong:
                g.set_param(k, params[k])
            g.reboot()
    else:
        log.info("all %d S550 parameters already loaded", len(params))
    ready(g)


def ready(g: Gcs) -> None:
    """Wait until it would arm (EKF has GPS, all pre-arm checks pass): arm, then disarm at once."""

    def try_arm() -> bool:
        if g.mode != "LOITER":  # refused until the EKF has a position: keep asking
            g.m.set_mode(g.m.mode_mapping()["LOITER"])
            g.pump(1)
            return False
        return g.arm(2)

    if not g.wait(try_arm, 180, "pre-arm checks to pass"):
        raise SystemExit("SITL never became ready to arm: " + "; ".join(s for _, s in list(g.texts)[-5:]))
    g.m.arducopter_disarm()
    g.wait(lambda: not g.armed, 10, "disarm")


def wait_landed(g: Gcs, pi: Pi | None, timeout: float) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pi is not None:
            pi.feed()
        g.pump(0.1)
        if not g.armed:
            return True
    return False


def last_touchdown(pi: Pi) -> dict | None:
    time.sleep(1.5)  # the guard records ~0.5 s after the Pixhawk says "on ground"
    return pi.guard.landings[0] if pi.guard.landings else None


# ---------------- checks ----------------


def arm_refused_low_battery(g: Gcs, pi: Pi) -> tuple[bool, str]:
    g.set_param("SIM_BATT_VOLTAGE", 10.3)
    g.pump(3)
    t0 = time.time()
    g.set_mode("LOITER")
    armed = g.arm(4)
    volt = g.volt
    if armed:
        g.m.arducopter_disarm()
        g.wait(lambda: not g.armed, 10, "disarm")
    g.set_param("SIM_BATT_VOLTAGE", 12.6)
    g.pump(3)
    reason = next((s for t, s in g.texts if t >= t0 and "arm" in s.lower()), "no message")
    return (not armed), f"battery {volt} V ->{'ARMED (bad)' if armed else 'refused'}: {reason}"


def soft_land(g: Gcs, pi: Pi) -> tuple[bool, str]:
    if not g.takeoff(10):
        return False, "takeoff failed"
    g.set_mode("LAND")
    if not wait_landed(g, pi, 120):
        return False, "did not land in 120 s"
    td = last_touchdown(pi)
    ok = td is not None and td["verdict"] == "OK" and (td["descent_ms"] or 9) <= 0.5
    return ok, f"touchdown {td}"


def battery_failsafe_lands(g: Gcs, pi: Pi) -> tuple[bool, str]:
    """Hover until the battery runs down on its own (as in a real flight, not a sudden drop): the
    failsafe must switch to LAND early enough that it still lands softly. A shrunk simulated pack
    (what is already used + 0.5 Ah) makes that take a couple of minutes instead of fifteen."""
    if not g.takeoff(10):
        return False, "takeoff failed"
    g.set_mode("LOITER")
    g.rc_throttle(1500)  # stick centred: hold height
    if PACK_AH is None:  # quick: a pack with only 0.5 Ah left (its voltage falls ~6x faster than real)
        g.set_param("SIM_BATT_CAP_AH", round(g.used_mah() / 1000.0 + 0.5, 3))
    else:  # realistic: the whole pack (run SITL with --speedup 8 or so, or it takes the full flight time)
        g.set_param("SIM_BATT_CAP_AH", PACK_AH)
    t0 = time.time()
    volts, sink_v = [], None
    end = time.time() + 600
    while time.time() < end and g.mode != "LAND" and g.armed:
        pi.feed()
        g.pump(0.2)
        if g.volt:
            volts.append(g.volt)
        if g.alt < 0.5:
            break  # already down: the failsafe never got a chance
        if sink_v is None and g.alt < 7.0:  # 3 m below the hover: not just Loiter settling
            sink_v = g.volt  # the pack can no longer hold it up: the failsafe came too late
    switched = g.mode == "LAND"
    took, at_v, at_alt = time.time() - t0, g.volt, g.alt
    landed = wait_landed(g, pi, 180) if switched else False
    g.rc_throttle(0)
    g.set_param("SIM_BATT_CAP_AH", 3.3)
    # SITL's own "SIM Hit ground at X m/s" is the truth here: at --speedup 8 the Pi's touchdown
    # windows (wall-clock seconds) cover 8x more flight and blend in the faster descent above
    # LAND_ALT_LOW_M, so its rating is only meaningful at speedup 1.
    hits = [float(s.split("at ")[1].split()[0]) for t, s in g.texts if t >= t0 and s.startswith("SIM Hit ground")]
    impact = max(hits, default=None)
    ok = switched and sink_v is None and landed and impact is not None and impact <= 0.5
    sink = f"started sinking at {sink_v} V before it, " if sink_v is not None else ""
    return ok, (
        f"failsafe LAND after {took:.0f} s of hover at {at_v} V ({at_alt:.1f} m up), {sink}"
        f"lowest {min(volts, default=0):.2f} V, hit the ground at {impact} m/s (SITL)"
    )


def guard_hold_and_resume(g: Gcs, pi: Pi) -> tuple[bool, str]:
    if not g.takeoff(10):
        return False, "takeoff failed"
    g.set_mode("LAND")
    pi.detector.cow = True
    held = False
    end = time.time() + 90
    while time.time() < end and not held:  # descends to 5 m, guard sees the cow, asks BRAKE
        pi.feed()
        g.pump(0.1)
        held = g.mode == "BRAKE"
    hold_alt = g.alt
    if not held:
        pi.detector.cow = False
        wait_landed(g, pi, 120)
        return False, f"never held (alt {g.alt:.1f} m, guard {pi.guard.status().get('alert')})"
    t_hold = time.time()
    while time.time() - t_hold < 8:  # cow stays 8 s; it must keep holding
        pi.feed()
        g.pump(0.1)
    still = g.mode == "BRAKE"
    pi.detector.cow = False
    t_clear = time.time()
    resumed = False
    while time.time() - t_clear < 15 and not resumed:
        pi.feed()
        g.pump(0.1)
        resumed = g.mode == "LAND"
    resume_s = time.time() - t_clear
    landed = wait_landed(g, pi, 120) if resumed else False
    td = last_touchdown(pi) if landed else None
    ok = still and resumed and landed and td is not None and td["verdict"] == "OK"
    return ok, (
        f"BRAKE at {hold_alt:.1f} m, held {'8 s' if still else 'NOT kept'}, LAND again "
        f"{resume_s:.0f} s after clear: {resumed}, touchdown {td}"
    )


def mission_hover(g: Gcs, pi: Pi) -> tuple[bool, str]:
    m = pi.mission
    end = time.time() + 30
    while time.time() < end and not m.state.startswith("ready"):
        pi.feed()
        g.pump(0.2)
    if not m.state.startswith("ready"):
        return False, f"mission not uploaded: {m.state}"
    if not (g.set_mode("LOITER") and g.arm()):
        return False, "could not arm in LOITER"
    g.set_mode("AUTO")
    g.rc_throttle(1600)  # ArduPilot starts an AUTO take-off from the ground once throttle is raised
    climbed = g.wait(lambda: g.alt > 7, 60, "mission climb")
    g.rc_throttle(0)
    landed = wait_landed(g, pi, 150) if climbed else False
    td = last_touchdown(pi) if landed else None
    ok = climbed and landed and td is not None and td["verdict"] == "OK"
    return ok, f"climbed {climbed}, landed itself {landed}, touchdown {td}"


CHECKS = {
    "arm_refused_low_battery": arm_refused_low_battery,
    "soft_land": soft_land,
    "guard_hold_and_resume": guard_hold_and_resume,
    "mission_hover": mission_hover,
    "battery_failsafe_lands": battery_failsafe_lands,
}
# Every check after the first starts on a fresh pack, as in the field: a reboot restarts SITL's
# battery at 12.6 V (and clears a latched battery failsafe). Without it, two flights leave the
# pack under BATT_ARM_VOLT and the third check is (rightly) refused.


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("checks", nargs="*", help=f"default: all ({', '.join(CHECKS)})")
    ap.add_argument("--gcs", default="tcp:127.0.0.1:5760", help="SITL SERIAL0 (this script)")
    ap.add_argument("--pi", default="tcp:127.0.0.1:5762", help="SITL SERIAL1 (the Pi's code, like TELEM2)")
    ap.add_argument("--no-setup", action="store_true", help="skip the parameter check")
    ap.add_argument("--write-defaults", metavar="FILE", help="write the SITL defaults file and exit")
    ap.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                    help="try a different value in SITL only (e.g. BATT_LOW_VOLT=11.0); repeatable")  # fmt: skip
    ap.add_argument("--pack-ah", type=float, help="battery_failsafe_lands: drain the whole pack of this size "
                    "(realistic; start SITL with --speedup 8) instead of a nearly empty one")  # fmt: skip
    args = ap.parse_args(argv)
    global PACK_AH
    PACK_AH = args.pack_ah
    if args.write_defaults:
        write_defaults(Path(args.write_defaults))
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    names = args.checks or list(CHECKS)
    unknown = [n for n in names if n not in CHECKS]
    if unknown:
        ap.error(f"unknown check(s) {unknown}; choose from {list(CHECKS)}")
    g = Gcs(args.gcs)
    if not args.no_setup:
        setup(g)
    for item in args.set:
        k, v = item.split("=", 1)
        ok = g.set_param(k.strip(), float(v))
        log.info("trying %s = %s in SITL: %s", k, v, "set" if ok else "REFUSED")
    results = []
    for i, name in enumerate(names):
        if i > 0:
            log.info("fresh battery: rebooting SITL")
            g.reboot()
            ready(g)
        log.info("==== %s ====", name)
        pi = Pi(args.pi, mission="hover:alt=8,time=10" if name == "mission_hover" else None)
        g.pump(3)
        try:
            ok, detail = CHECKS[name](g, pi)
        except Exception as e:  # noqa: BLE001 - report and carry on with the next check
            ok, detail = False, f"error: {e!r}"
        finally:
            if g.armed:  # leave the next check a drone on the ground
                g.set_mode("LAND")
                wait_landed(g, pi, 120)
            pi.close()
        results.append((name, ok, detail))
        log.info("%s %s: %s", "PASS" if ok else "FAIL", name, detail)
    print("\n==== SITL results ====")
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
