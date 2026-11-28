"""Autonomous flight: the drone Pi builds a mission and uploads it to the Pixhawk while disarmed.

    hover:alt=10,time=30          take off to 10 m, hold 30 s (camera records), land where it is
    square:alt=12,side=20         take off, fly a 20 m square around the launch spot (2 s photo stop
                                  at each corner), come back, land on the launch spot

The flight itself is ArduPilot's AUTO mode. The pilot ARMS and flips the mode switch to AUTO
(the Pi never arms), then the rest is automatic. Landing uses precision landing on the ArUco pad
when there is one, and the landing guard watches the spot. Flip the switch to Loiter at any
moment to take over.
"""

import logging
import math
import time
from dataclasses import dataclass

log = logging.getLogger("drone.mission")

# MAVLink commands and frames used here
NAV_WAYPOINT, NAV_LOITER_TIME, NAV_LAND, NAV_TAKEOFF = 16, 19, 21, 22
FRAME_GLOBAL, FRAME_REL_ALT = 0, 3  # MAV_FRAME_GLOBAL, MAV_FRAME_GLOBAL_RELATIVE_ALT

MAX_ALT_M = 30.0  # keep inside the fence (s550_landing.param: FENCE_ALT_MAX 40)
MAX_SIDE_M = 60.0  # square fits inside FENCE_RADIUS 50
MAX_TIME_S = 180.0


@dataclass
class Item:
    command: int
    frame: int = FRAME_REL_ALT
    p1: float = 0.0
    p2: float = 0.0
    p3: float = 0.0
    p4: float = 0.0
    lat: float = 0.0  # 0, 0 = "where the drone is now" for loiter / land
    lon: float = 0.0
    alt: float = 0.0


def parse_spec(spec: str) -> tuple[str, dict]:
    """'square:alt=12,side=20' -> ('square', {'alt': 12.0, 'side': 20.0}); checks the limits."""
    kind, _, rest = spec.strip().partition(":")
    if kind not in ("hover", "square"):
        raise ValueError(f"unknown mission {kind!r} (use hover:... or square:...)")
    opts = {"alt": 10.0, "time": 30.0, "side": 20.0}
    for part in filter(None, rest.split(",")):
        k, _, v = part.partition("=")
        if k.strip() not in opts:
            raise ValueError(f"unknown mission option {k!r}")
        opts[k.strip()] = float(v)
    if not 3 <= opts["alt"] <= MAX_ALT_M:
        raise ValueError(f"alt must be 3-{MAX_ALT_M:.0f} m")
    if not 0 < opts["side"] <= MAX_SIDE_M:
        raise ValueError(f"side must be up to {MAX_SIDE_M:.0f} m")
    if not 0 < opts["time"] <= MAX_TIME_S:
        raise ValueError(f"time must be up to {MAX_TIME_S:.0f} s")
    return kind, opts


def offset(lat: float, lon: float, north_m: float, east_m: float) -> tuple[float, float]:
    return lat + north_m / 111_320.0, lon + east_m / (111_320.0 * math.cos(math.radians(lat)))


def build(kind: str, opts: dict, pad: bool, lat: float | None = None, lon: float | None = None) -> list[Item]:
    """Mission items. `pad`: NAV_LAND param2 = 1 = use precision landing when the pad is seen."""
    alt = opts["alt"]
    precision = 1.0 if pad else 0.0
    items = [Item(NAV_WAYPOINT, FRAME_GLOBAL), Item(NAV_TAKEOFF, alt=alt)]  # item 0 = home
    if kind == "hover":
        items += [Item(NAV_LOITER_TIME, p1=opts["time"], alt=alt), Item(NAV_LAND, p2=precision)]
        return items
    if lat is None or lon is None:
        raise ValueError("square mission needs a GPS position")
    h = opts["side"] / 2
    for north, east in ((h, h), (-h, h), (-h, -h), (h, -h)):
        c_lat, c_lon = offset(lat, lon, north, east)
        items.append(Item(NAV_WAYPOINT, p1=2.0, lat=c_lat, lon=c_lon, alt=alt))  # 2 s stop for photos
    items.append(Item(NAV_WAYPOINT, lat=lat, lon=lon, alt=alt))
    items.append(Item(NAV_LAND, p2=precision, lat=lat, lon=lon))
    return items


def distance_m(lat1, lon1, lat2, lon2) -> float:
    dn = (lat2 - lat1) * 111_320.0
    de = (lon2 - lon1) * 111_320.0 * math.cos(math.radians(lat1))
    return math.hypot(dn, de)


class MissionManager:
    """Keeps the chosen mission on the Pixhawk: uploads it while disarmed, again after a Pixhawk
    reboot, and (square) again when the drone is carried to a new launch spot."""

    RETRY_S = 5.0

    def __init__(self, link, spec: str, pad: bool):
        self.link = link
        self.spec = spec
        self.kind, self.opts = parse_spec(spec)
        self.pad = pad
        self.state = "waiting for Pixhawk"
        self.items: list[Item] = []
        self.uploaded_at: tuple[float, float] | None = None  # launch spot of the uploaded square
        self._uploaded = False
        self._was_connected = False
        self._last_try = 0.0

    @property
    def land_seq(self) -> int | None:
        return len(self.items) - 1 if self.items else None

    def is_landing(self, seq: int | None) -> bool:
        return seq is not None and self.land_seq is not None and seq == self.land_seq

    def step(self, snap) -> None:
        link = self.link
        if not link.connected:
            self._was_connected = False
            self.state = "waiting for Pixhawk"
            return
        if not self._was_connected:
            self._uploaded = False  # (re)connected or the Pixhawk rebooted: upload again
            self._was_connected = True
        if snap.armed:
            if self._uploaded:
                self.state = f"flying item {link.mission_seq}/{self.land_seq}"
            return
        if self.kind == "square":
            if link.gps_fix < 3 or link.lat is None:
                self.state = "waiting for GPS fix"
                return
            if self._uploaded and self.uploaded_at and distance_m(*self.uploaded_at, link.lat, link.lon) > 5:
                self._uploaded = False  # carried to a new launch spot
        if self._uploaded or time.time() - self._last_try < self.RETRY_S:
            return
        self._last_try = time.time()
        self.items = build(self.kind, self.opts, self.pad, link.lat, link.lon)
        self.state = "uploading"
        if link.upload_mission(self.items):
            self._uploaded = True
            self.uploaded_at = (link.lat, link.lon) if self.kind == "square" else None
            self.state = "ready: arm, then switch to AUTO"
        else:
            self.state = "upload failed, retrying"

    def status(self) -> dict:
        return {"spec": self.spec, "state": self.state, "items": len(self.items)}
