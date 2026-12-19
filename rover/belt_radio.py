"""How strongly the rover hears a belt. Every belt sends out a Wi-Fi name of its own, LMS-<animal id>
(firmware/collar_esp8266 startLocator); `iw` listens on the hotspot's channel for ~0.1 s at a time, which
does not disturb the rover's own connection. Strength says roughly how far, never in which direction.

Measure what your belt and room give (the numbers go into ROVER_BELT_NEAR_DBM and rover/locate.py):

    ~/lms-venv/bin/python -m rover.belt_radio --belt C001 --at 1      (standing 1 m away)
"""

import argparse
import logging
import math
import random
import re
import statistics
import subprocess
import threading
import time
from collections import deque

log = logging.getLogger("belt_radio")
PREFIX = "LMS-"


def may_scan() -> bool:
    """Scanning needs CAP_NET_ADMIN (bit 12): the service has it, a person at the terminal uses sudo."""
    try:
        with open("/proc/self/status") as f:
            return any(int(line.split()[1], 16) >> 12 & 1 for line in f if line.startswith("CapAmb"))
    except OSError:
        return False


def parse_scan(text: str) -> dict[str, float]:
    """Belt id -> dBm from `iw ... scan` output."""
    out, signal = {}, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("BSS ") and "(on" in line:
            signal = None
        elif m := re.match(r"signal: (-?\d+(?:\.\d+)?) dBm", line):
            signal = float(m[1])
        elif line.startswith(f"SSID: {PREFIX}") and signal is not None:
            out[line.removeprefix(f"SSID: {PREFIX}")] = signal
    return out


class BeltRadio(threading.Thread):
    """Keeps the last readings of every belt heard. `fast` while looking for one."""

    def __init__(self, ifname: str = "wlan0"):
        super().__init__(daemon=True)
        self.ifname, self.fast = ifname, False
        self.readings: dict[str, deque] = {}
        self._lock = threading.Lock()
        self._running = True
        self._why = ""
        self._sudo = [] if may_scan() else ["sudo", "-n"]

    def scan(self) -> dict[str, float]:
        def iw(*args) -> str:
            cmd = [*self._sudo, "/usr/sbin/iw", "dev", self.ifname, *args]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
            if r.returncode:
                raise OSError(r.stderr.strip() or f"iw exit {r.returncode}")
            return r.stdout

        m = re.search(r"freq: (\d+)", iw("link"))
        if not m:
            raise OSError("not on Wi-Fi")
        return parse_scan(iw("scan", "freq", m[1]))

    def run(self) -> None:
        while self._running:
            t = time.monotonic()
            try:
                found = self.scan()
                self._why = ""
                self.add(found, time.time())
            except (OSError, subprocess.SubprocessError) as e:
                if str(e) != self._why and "busy" not in str(e):  # busy: NetworkManager scans right now
                    self._why = str(e)
                    log.warning("cannot listen for belts: %s", e)
            time.sleep(max(0.05, (0.25 if self.fast else 3.0) - (time.monotonic() - t)))

    def add(self, found: dict[str, float], now: float) -> None:
        with self._lock:
            for belt, dbm in found.items():
                self.readings.setdefault(belt, deque(maxlen=40)).append((now, dbm))

    def strength(self, belt: str, window_s: float = 1.2, now: float | None = None) -> float | None:
        """Median of the last readings (a single one jumps by a few dB), None when not heard lately."""
        now = time.time() if now is None else now
        with self._lock:
            got = [dbm for t, dbm in self.readings.get(belt, ()) if now - t <= window_s]
        return statistics.median(got) if got else None

    def heard(self) -> dict[str, float]:
        return {b: s for b in list(self.readings) if (s := self.strength(b, 8)) is not None}

    def close(self) -> None:
        self._running = False


class MockRadio(BeltRadio):
    """For --mock: a belt lies at a fixed place and the signal follows the simulated rover's position."""

    def __init__(self, where, belt: str = "C001", at: tuple[float, float] = (180.0, 90.0)):
        super().__init__()
        self.where, self.belt, self.at = where, belt, at

    def scan(self) -> dict[str, float]:
        x, y, _ = self.where()
        d = max(20.0, math.hypot(self.at[0] - x, self.at[1] - y))
        return {self.belt: round(-42 - 25 * math.log10(d / 100) + random.gauss(0, 2.5))}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--belt", default="C001")
    ap.add_argument("--at", type=float, required=True, help="metres between rover and belt, for the table")
    ap.add_argument("--seconds", type=float, default=15)
    args = ap.parse_args()
    radio, got, end = BeltRadio(), [], time.time() + args.seconds
    while time.time() < end:
        try:
            got += [s for b, s in radio.scan().items() if b == args.belt]
        except OSError as e:
            print(e)
        time.sleep(0.1)
    if not got:
        raise SystemExit(f"belt {args.belt} not heard")
    q = statistics.quantiles(got, n=10) if len(got) > 2 else [min(got), max(got)]
    mid = statistics.median(got)
    print(f"{args.at} m: median {mid:.0f} dBm, 10-90%: {q[0]:.0f} to {q[-1]:.0f}, {len(got)} readings")


if __name__ == "__main__":
    main()
