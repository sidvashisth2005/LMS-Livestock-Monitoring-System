"""Flight report from Pixhawk DataFlash logs (.bin): did it fly, how did each landing go, and why.

    python -m drone.log_report "Documents/Mission Planner/logs/HEXAROTOR/1"      # a folder or one .bin
    python -m drone.log_report flight.bin --json report.json

Each touchdown is rated with the same rules the Pi's landing guard uses in the air
(drone/landing_guard.py: OK <= 0.5 m/s and <= 2.5 g, BAD > 1.5 m/s or > 4 g, HARD in between),
so a log read on the laptop and the record the Pi made in flight agree.

Per flight it also lists what usually explains a hard landing on this drone:
- battery voltage before take-off and the lowest in the air (a sagging 3S cannot brake)
- crash, failsafe and "arming checks disabled" messages from the autopilot
- vibration while airborne (median, so the impact itself doesn't count), GPS satellites
- the highest motor output in the last seconds (near 2000 = motors at their limit)

Units come from the log itself (FMTU/MULT), so old logs with climb rate in cm/s and Copter 4.7
logs in m/s read the same.
"""

import argparse
import json
import math
import statistics
import sys
from dataclasses import dataclass, field
from pathlib import Path

from drone.flight import Sample
from drone.landing_guard import GuardConfig, TouchdownMonitor, rate_touchdown

# ArduCopter flight mode numbers (MODE.Mode)
COPTER_MODES = {
    0: "STABILIZE",
    1: "ACRO",
    2: "ALT_HOLD",
    3: "AUTO",
    4: "GUIDED",
    5: "LOITER",
    6: "RTL",
    7: "CIRCLE",
    9: "LAND",
    11: "DRIFT",
    13: "SPORT",
    14: "FLIP",
    15: "AUTOTUNE",
    16: "POSHOLD",
    17: "BRAKE",
    18: "THROW",
    21: "SMART_RTL",
    22: "FLOWHOLD",
    23: "FOLLOW",
    24: "ZIGZAG",
}
EV_ARMED, EV_DISARMED = 10, 11
# The barometer says "down" before the legs actually hit (and a tip-over comes later still), so a
# log, unlike the live guard, looks for the impact up to this long after the touchdown moment.
IMPACT_AFTER_S = 2.0
NOTABLE = ("crash", "failsafe", "arming checks disabled", "prearm", "is low", "is critical", "glitch", "vibration")
TYPES = ["FMT", "FMTU", "MULT", "CTUN", "IMU", "BAT", "ARM", "EV", "MODE", "MSG", "VIBE", "GPS", "RCOU"]


@dataclass
class Flight:
    """One armed period."""

    start: float
    end: float = 0.0
    max_alt: float = 0.0
    volt_before: float | None = None
    volt_min_air: float | None = None
    airborne_s: float = 0.0
    modes: list = field(default_factory=list)
    touchdowns: list = field(default_factory=list)
    messages: list = field(default_factory=list)
    vibe_median: list | None = None
    max_sats: int = 0


class LogAnalyser:
    """Feed it log records in time order (type name + field dict); read `flights` at the end.
    Kept separate from the file reader so tests can drive it with made-up records."""

    def __init__(self, cfg: GuardConfig | None = None):
        self.cfg = cfg or GuardConfig()
        self.monitor = TouchdownMonitor(self.cfg)
        self._g_hist: list[tuple[float, float]] = []  # (t, peak g per CTUN step), last ~10 s
        self._pending: list[tuple[dict, Flight]] = []  # touchdowns waiting for the impact window
        self.flights: list[Flight] = []
        self.messages: list[tuple[float, str]] = []  # all notable autopilot messages, armed or not
        self.armed = False
        self.mode: str | None = None
        self.volt: float | None = None
        self.peak_acc = 0.0  # largest |accel| since the last CTUN sample, m/s/s
        self.rcou_max: list[tuple[float, int]] = []
        self._vibe: list[tuple[float, float, float]] = []
        self._last_ctun_t: float | None = None
        self.crt_scale = 1.0  # CTUN.CRt -> m/s
        self.volt_scale = 1.0  # --volt-scale: logs flown before the 1 Dec 2026 voltage calibration read low

    @property
    def flight(self) -> Flight | None:
        return self.flights[-1] if self.flights and self.armed else None

    def set_armed(self, t: float, armed: bool) -> None:
        if armed and not self.armed:
            self.flights.append(Flight(start=t, volt_before=self.volt, modes=[self.mode] if self.mode else []))
            self._vibe = []
        elif not armed and self.armed:
            f = self.flights[-1]
            f.end = t
            if self._vibe:
                f.vibe_median = [round(statistics.median(v[i] for v in self._vibe), 1) for i in range(3)]
        self.armed = armed
        if not armed:  # disarming ends any landing in progress: let the monitor record it
            self._feed(t, alt=0.0, climb=0.0)

    def add(self, t: float, kind: str, d: dict) -> None:
        if kind == "ARM":
            self.set_armed(t, bool(d.get("ArmState")))
        elif kind == "EV" and d.get("Id") in (EV_ARMED, EV_DISARMED):
            self.set_armed(t, d["Id"] == EV_ARMED)
        elif kind == "MODE":
            self.mode = COPTER_MODES.get(int(d.get("Mode", -1)), str(d.get("Mode")))
            if self.flight is not None:
                self.flight.modes.append(self.mode)
        elif kind == "BAT" and d.get("Inst", 0) == 0:
            self.volt = d.get("Volt") * self.volt_scale if d.get("Volt") else d.get("Volt")
            f = self.flight
            if f is not None and self.volt and (f.volt_min_air is None or self.volt < f.volt_min_air):
                if f.max_alt > 0.5:  # only count voltage once it has actually lifted off
                    f.volt_min_air = round(self.volt, 2)
        elif kind == "IMU" and d.get("I", 0) == 0:
            acc = math.sqrt(d.get("AccX", 0) ** 2 + d.get("AccY", 0) ** 2 + d.get("AccZ", 0) ** 2)
            self.peak_acc = max(self.peak_acc, acc)
        elif kind == "VIBE" and d.get("IMU", 0) == 0 and self.flight is not None and self.flight.max_alt > 0.8:
            self._vibe.append((d.get("VibeX", 0), d.get("VibeY", 0), d.get("VibeZ", 0)))
        elif kind == "GPS" and self.flight is not None:
            self.flight.max_sats = max(self.flight.max_sats, int(d.get("NSats", 0) or 0))
        elif kind == "RCOU":
            outs = [d.get(f"C{i}", 0) for i in range(1, 7)]
            self.rcou_max.append((t, max(outs)))
            if len(self.rcou_max) > 200:
                del self.rcou_max[:100]
        elif kind == "MSG":
            text = str(d.get("Message", ""))
            if any(k in text.lower() for k in NOTABLE):
                self.messages.append((round(t, 1), text))
                if self.flights and (self.armed or t - (self.flights[-1].end or t) < 5):
                    self.flights[-1].messages.append(text)
        elif kind == "CTUN":
            alt, crt = d.get("Alt"), d.get("CRt")
            if not self.armed and (d.get("ThO") or 0) > 0.1:
                self.set_armed(t, True)  # log began while armed (no ARM record): motors are pushing
            f = self.flight
            if f is not None and alt is not None:
                f.max_alt = max(f.max_alt, round(alt, 1))
                if alt > 0.5 and self._last_ctun_t is not None:
                    f.airborne_s += t - self._last_ctun_t
            self._last_ctun_t = t
            self._feed(t, alt, None if crt is None else crt * self.crt_scale)

    def _feed(self, t: float, alt: float | None, climb: float | None) -> None:
        g = self.peak_acc / 9.81 if self.peak_acc else None
        self.peak_acc = 0.0
        if g is not None:
            self._g_hist.append((t, g))
            if len(self._g_hist) > 400:
                del self._g_hist[:200]
        s = Sample(t, self.armed, self.mode, None, alt, climb, g, self.volt)
        rec = self.monitor.feed(s)
        if rec and self.flights:
            near = [v for (tt, v) in self.rcou_max if rec["ts"] - 3 <= tt <= rec["ts"]]
            rec["motor_max_pwm"] = max(near) if near else None
            self._pending.append((rec, self.flights[-1]))
        self.flush(t)

    def flush(self, now: float | None = None) -> None:
        """Finish touchdowns whose impact window has passed (all of them when `now` is None)."""
        keep = []
        for rec, f in self._pending:
            if now is not None and now < rec["ts"] + IMPACT_AFTER_S:
                keep.append((rec, f))
                continue
            gs = [g for (tt, g) in self._g_hist if rec["ts"] - 3 <= tt <= rec["ts"] + IMPACT_AFTER_S]
            if gs:
                rec["peak_g"] = round(max(gs), 2)
            rec["verdict"] = rate_touchdown(rec["descent_ms"], rec["peak_g"], self.cfg)
            f.touchdowns.append(rec)
        self._pending = keep


def read_bin(path: Path, cfg: GuardConfig | None = None, volt_scale: float = 1.0) -> LogAnalyser:
    from pymavlink import mavutil

    a = LogAnalyser(cfg)
    a.volt_scale = volt_scale
    m = mavutil.mavlink_connection(str(path), dialect="ardupilotmega")
    fmt_names, mults, crt_mult_id = {}, {}, None
    while (r := m.recv_match(type=TYPES)) is not None:
        kind, d = r.get_type(), r.to_dict()
        if kind == "FMT":
            fmt_names[d["Type"]] = (d["Name"], d["Columns"].split(","))
        elif kind == "MULT":
            mults[chr(d["Id"])] = d["Mult"]
        elif kind == "FMTU":
            name, cols = fmt_names.get(d["FmtType"], (None, []))
            if name == "CTUN" and "CRt" in cols:
                crt_mult_id = d["MultIds"][cols.index("CRt")]
        else:
            if crt_mult_id is not None and crt_mult_id in mults:
                a.crt_scale = mults[crt_mult_id] or 1.0
            a.add(d.get("TimeUS", 0) / 1e6, kind, d)
    if a.armed:  # log ended while armed (battery pulled, crash)
        a.set_armed(a._last_ctun_t or 0.0, False)
    a.flush()
    return a


def summarise(path: Path, a: LogAnalyser) -> dict:
    flights = []
    for f in a.flights:
        if f.max_alt < 0.5 and not f.touchdowns:
            continue  # armed on the bench, never left the ground
        flights.append(
            {
                "armed_s": round((f.end or f.start) - f.start, 1),
                "airborne_s": round(f.airborne_s, 1),
                "max_alt_m": f.max_alt,
                "modes": list(dict.fromkeys(m for m in f.modes if m)),
                "battery_before_v": round(f.volt_before, 2) if f.volt_before else None,
                "battery_min_in_air_v": f.volt_min_air,
                "vibe_median_xyz": f.vibe_median,
                "gps_max_sats": f.max_sats,
                "touchdowns": f.touchdowns,
                "messages": list(dict.fromkeys(f.messages))[:12],
            }
        )
    return {"file": path.name, "flights": flights, "arm_count": len(a.flights)}


def advice(rep: dict) -> list[str]:
    """Plain reasons, worst first, for the hard landings in one report."""
    out = []
    for f in rep["flights"]:
        bad = [t for t in f["touchdowns"] if t["verdict"] in ("HARD", "BAD")]
        if not bad:
            continue
        v0 = f["battery_before_v"]
        if v0 is not None and v0 < 11.4:
            out.append(f"took off on a {v0} V battery (3S: 12.6 V full, under 11.4 V is under ~40 %)")
        if f["battery_min_in_air_v"] is not None and f["battery_min_in_air_v"] < 10.5:
            out.append(f"battery sagged to {f['battery_min_in_air_v']} V in the air: the motors could not brake")
        if any((t.get("motor_max_pwm") or 0) > 1900 for t in bad):
            out.append("motors at their limit just before touchdown")
        if any("arming checks disabled" in m.lower() for m in f["messages"]):
            out.append("pre-arm checks were switched off")
        if f["gps_max_sats"] == 0:
            out.append("no GPS: RTL and Loiter were unavailable, failsafes fell back to LAND")
    return list(dict.fromkeys(out))


def print_report(rep: dict) -> None:
    print(f"== {rep['file']}: armed {rep['arm_count']}x, {len(rep['flights'])} flight(s) off the ground")
    for i, f in enumerate(rep["flights"], 1):
        print(f"  flight {i}: {f['airborne_s']} s in the air, up to {f['max_alt_m']} m, modes {', '.join(f['modes'])}")
        print(
            f"    battery {f['battery_before_v']} V before, lowest {f['battery_min_in_air_v']} V in the air;"
            f" vibration {f['vibe_median_xyz']}; GPS sats {f['gps_max_sats']}"
        )
        for t in f["touchdowns"]:
            print(
                f"    touchdown {t['verdict']}: {t['descent_ms']} m/s, {t['peak_g']} g, "
                f"battery {t['battery_v']} V, motors max {t.get('motor_max_pwm')}"
            )
        for m in f["messages"]:
            print(f"    ! {m}")
    for line in advice(rep):
        print(f"  why: {line}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", help="a .bin log or a folder of them")
    ap.add_argument("--json", help="also write every report to this file")
    ap.add_argument("--all", action="store_true", help="also list logs where it never left the ground")
    ap.add_argument(
        "--volt-scale", type=float, default=1.0,
        help="multiply logged battery voltage: 1.066 for logs flown before the 1 Dec 2026 calibration "
        "(BATT_VOLT_MULT 10.101 -> 10.769; the Pixhawk read 10.61 V on an 11.32 V pack)",
    )  # fmt: skip
    args = ap.parse_args(argv)
    p = Path(args.path)
    files = sorted(p.glob("*.bin"), key=lambda f: f.stat().st_mtime) if p.is_dir() else [p]
    reports = []
    for f in files:
        try:
            rep = summarise(f, read_bin(f, volt_scale=args.volt_scale))
        except Exception as e:  # noqa: BLE001 - one damaged log must not stop the rest
            print(f"== {f.name}: unreadable ({e})", file=sys.stderr)
            continue
        reports.append(rep)
        if rep["flights"] or args.all:
            print_report(rep)
    rated = [t["verdict"] for r in reports for fl in r["flights"] for t in fl["touchdowns"]]
    print(
        f"\n{len(reports)} log(s), {sum(len(r['flights']) for r in reports)} flight(s), touchdowns: "
        + ", ".join(f"{v} {rated.count(v)}" for v in ("OK", "HARD", "BAD", "UNKNOWN") if rated.count(v))
    )
    if args.json:
        Path(args.json).write_text(json.dumps(reports, indent=1))


if __name__ == "__main__":
    main()
