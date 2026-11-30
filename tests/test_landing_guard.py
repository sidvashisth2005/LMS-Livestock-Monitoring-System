"""Landing guard and autonomous mission: touchdown rating, landing-spot hold and auto-resume,
pad angles, mission building, and the Pixhawk link (real MAVLink over local UDP to a tiny fake
autopilot: needs pymavlink, skipped without it).
"""

import socket
import time

import cv2
import numpy as np
import pytest

from drone import mission as mis
from drone.flight import IN_AIR, LANDING, ON_GROUND, Sample
from drone.landing_guard import GuardConfig, LandingGuard, PadFinder, TouchdownMonitor, pad_angles
from rover.vision import Det

W, H = 640, 480


def sample(t=0.0, armed=True, mode="LAND", landed=IN_AIR, alt=3.0, climb=-0.3, g=1.0, v=12.0):
    return Sample(t, armed, mode, landed, alt, climb, g, v)


# ---------------- touchdown ----------------


def descent(speed: float, impact_g: float, t0: float = 100.0) -> list[Sample]:
    """A landing: steady descent at `speed`, contact with an `impact_g` jolt, then on the ground."""
    out = [sample(t0 + i * 0.1, alt=max(0.0, 2.0 - speed * i * 0.1), climb=-speed) for i in range(30)]
    t = t0 + 3.0
    out.append(sample(t, alt=0.0, climb=-speed, g=impact_g))
    out += [sample(t + 0.1 + i * 0.1, alt=0.0, climb=0.0) for i in range(8)]  # land detector still "in air"
    out += [sample(t + 1.0 + i * 0.1, landed=ON_GROUND, alt=0.0, climb=0.0) for i in range(10)]
    return out


def run(samples):
    m = TouchdownMonitor(GuardConfig())
    recs = [r for s in samples if (r := m.feed(s))]
    assert len(recs) == 1
    return recs[0]


def test_gentle_landing_is_ok():
    r = run(descent(0.3, 1.6))
    assert r["verdict"] == "OK" and r["descent_ms"] == 0.3 and r["peak_g"] == 1.6


def test_fast_or_jolting_landing_is_hard_or_bad():
    assert run(descent(1.0, 2.0))["verdict"] == "HARD"
    assert run(descent(0.3, 3.0))["verdict"] == "HARD"
    assert run(descent(2.0, 5.0))["verdict"] == "BAD"


def test_disarm_right_after_contact_still_records_and_ground_idle_does_not():
    m = TouchdownMonitor(GuardConfig())
    assert m.feed(sample(1.0, landed=ON_GROUND, alt=0.0)) is None  # armed on the ground: no flight yet
    m.feed(sample(2.0, alt=1.0, climb=-0.4))
    r = m.feed(sample(2.5, armed=False, landed=ON_GROUND, alt=0.0, climb=0.0))
    assert r is not None and r["verdict"] == "OK"


# ---------------- landing spot ----------------


class FakeLink:
    """Stands in for drone.flight.FlightLink; set_mode changes the snapshot's mode like the Pixhawk would."""

    def __init__(self, snap: Sample):
        self.snap = snap
        self.connected = True
        self.mission_seq = None
        self.modes = []
        self.targets = []

    def snapshot(self):
        return self.snap

    def drain_samples(self):
        return []

    def set_mode(self, mode):
        self.modes.append(mode)
        self.snap = Sample(**{**self.snap.__dict__, "mode": mode})
        return True

    def hold(self):
        return self.set_mode("BRAKE")

    def send_landing_target(self, ax, ay, t_capture=None):
        self.targets.append((ax, ay, t_capture))


class FakeDetector:
    name = "fake"

    def __init__(self, dets):
        self.dets = dets

    def detect(self, frame):
        return self.dets


COW_IN_MIDDLE = Det("cow", 0.9, (280, 200, 360, 280))
COW_AT_EDGE = Det("cow", 0.9, (0, 0, 60, 60))


def guard_for(snap, dets, allow_hold=True, marker_ids=(), **cfg):
    g = LandingGuard(FakeLink(snap), FakeDetector(dets), allow_hold, GuardConfig(marker_ids=marker_ids, **cfg))
    g.close()  # stop the threads: the tests drive zone_step() / step() by hand
    return g


def tick(g, frame=None):
    g.offer(np.zeros((H, W, 3), np.uint8) if frame is None else frame)
    g.zone_step()
    g.step()


def test_cow_on_landing_spot_holds():
    g = guard_for(sample(alt=3.0), [COW_IN_MIDDLE])
    tick(g)
    assert g.zone == "blocked" and g.zone_what == ["cow"] and g.held
    assert g.link.modes == ["BRAKE"]
    tick(g)
    assert g.link.modes == ["BRAKE"]  # holding: no second request


def test_hold_then_resume_landing_by_itself_when_the_spot_clears():
    g = guard_for(sample(alt=3.0), [COW_IN_MIDDLE], resume_after_s=0.2)
    tick(g)
    assert g.held and g.link.snap.mode == "BRAKE"
    g.detector.dets = []  # the cow walks away
    tick(g)
    assert g.zone == "clear" and g.held  # clear, but not long enough yet
    time.sleep(0.25)
    tick(g)
    assert not g.held and g.link.modes == ["BRAKE", "LAND"]  # carries on landing


def test_hold_in_an_auto_mission_resumes_auto():
    g = guard_for(sample(alt=3.0, mode="AUTO", landed=LANDING), [COW_IN_MIDDLE], resume_after_s=0)
    tick(g)
    assert g.held
    g.detector.dets = []
    tick(g)
    tick(g)
    assert g.link.modes == ["BRAKE", "AUTO"]


def test_weak_battery_while_holding_lands_anyway():
    g = guard_for(sample(alt=3.0), [COW_IN_MIDDLE])
    tick(g)
    assert g.held
    # 11.35 V: above ArduPilot's 11.3 V failsafe, but too weak to hover and wait (guard limit 11.4 V)
    g.link.snap = Sample(**{**g.link.snap.__dict__, "battery_v": 11.35})
    tick(g)
    assert g.link.modes == ["BRAKE", "LAND"]


def test_pilot_taking_over_ends_the_hold():
    g = guard_for(sample(alt=3.0), [COW_IN_MIDDLE])
    tick(g)
    g.link.snap = Sample(**{**g.link.snap.__dict__, "mode": "LOITER"})  # RC switch
    tick(g)
    assert not g.held and g.link.modes == ["BRAKE"]  # hands off


def test_cow_at_the_edge_is_clear():
    g = guard_for(sample(alt=3.0), [COW_AT_EDGE])
    tick(g)
    assert g.zone == "clear" and not g.link.modes


def test_no_hold_without_permission_too_low_or_on_weak_battery():
    for snap, allow in (
        (sample(alt=3.0), False),  # warn only
        (sample(alt=1.0), True),  # too low: finish the landing
        (sample(alt=3.0, v=11.35), True),  # weak battery: don't hover and wait
    ):
        g = guard_for(snap, [COW_IN_MIDDLE], allow_hold=allow)
        tick(g)
        assert g.zone == "blocked" and not g.link.modes
        assert g.status()["alert"] or snap.alt < 1.5


def test_guard_sleeps_outside_landing_and_high_up():
    g = guard_for(sample(mode="LOITER", alt=3.0), [COW_IN_MIDDLE])
    tick(g)
    assert g.zone == "idle" and not g.landing
    g = guard_for(sample(alt=12.0), [COW_IN_MIDDLE])  # LAND, but still high
    tick(g)
    assert g.landing and g.zone == "idle" and not g.link.modes


# ---------------- landing pad ----------------


def marker_frame(*tags) -> np.ndarray:
    """White frame with ArUco DICT_4X4_50 markers: tags = (id, cx, cy, size)."""
    aruco = cv2.aruco
    d = aruco.getPredefinedDictionary(aruco.DICT_4X4_50)
    frame = np.full((H, W, 3), 255, np.uint8)
    for mid, cx, cy, size in tags:
        if hasattr(aruco, "generateImageMarker"):
            tag = aruco.generateImageMarker(d, mid, size)
        else:
            tag = aruco.drawMarker(d, mid, size)
        frame[cy - size // 2 : cy + size // 2, cx - size // 2 : cx + size // 2] = cv2.cvtColor(tag, cv2.COLOR_GRAY2BGR)
    return frame


def test_pad_found_and_angles_point_the_right_way():
    found = PadFinder([0]).find(marker_frame((0, 480, 360, 120)))
    assert found is not None
    cx, cy, side = found
    assert abs(cx - 480) < 3 and abs(cy - 360) < 3 and 100 < side < 130
    ax, ay = pad_angles(cx, cy, W, H, GuardConfig())
    assert ax > 0 and ay > 0  # pad right of and below the centre
    assert pad_angles(W / 2, H / 2, W, H, GuardConfig()) == (0.0, 0.0)
    # the frame's edge is half the field of view away (pinhole model)
    assert pad_angles(W, H / 2, W, H, GuardConfig())[0] == pytest.approx(np.radians(62.2 / 2))


def test_pad_uses_the_biggest_marker_in_view_and_ignores_other_ids():
    finder = PadFinder([0, 1])
    cx, cy, side = finder.find(marker_frame((0, 150, 200, 120), (1, 300, 200, 40), (5, 500, 400, 80)))
    assert abs(cx - 150) < 3 and side > 100  # both pad markers seen: the big one
    cx, _, side = finder.find(marker_frame((1, 300, 200, 40), (5, 500, 400, 80)))
    assert abs(cx - 300) < 3 and side < 50  # low down: only the small one left
    assert PadFinder([3]).find(marker_frame((0, 200, 200, 120))) is None


def test_guard_sends_pad_angles_while_landing_with_capture_time():
    g = guard_for(sample(alt=6.0), [], marker_ids=(0,))
    before = time.time()
    tick(g, marker_frame((0, 160, 120, 100)))
    ax, ay, t_cap = g.link.targets[-1]
    assert ax < 0 and ay < 0 and before <= t_cap <= time.time()
    assert g.status()["pad_seen"]


# ---------------- mission ----------------


def test_mission_spec_and_limits():
    assert mis.parse_spec("square:alt=12,side=20") == ("square", {"alt": 12.0, "time": 30.0, "side": 20.0})
    for bad in ("loop:alt=5", "hover:alt=80", "hover:alt=1", "square:side=200", "hover:speed=3"):
        with pytest.raises(ValueError):
            mis.parse_spec(bad)


def test_hover_mission_takes_off_holds_and_lands_with_precision():
    items = mis.build("hover", {"alt": 10.0, "time": 30.0, "side": 20.0}, pad=True)
    assert [i.command for i in items] == [mis.NAV_WAYPOINT, mis.NAV_TAKEOFF, mis.NAV_LOITER_TIME, mis.NAV_LAND]
    assert items[1].alt == 10 and items[2].p1 == 30 and items[3].p2 == 1  # precision landing on


def test_square_mission_corners_and_land_on_launch_spot():
    lat, lon = 28.6, 77.2
    items = mis.build("square", {"alt": 12.0, "time": 30.0, "side": 20.0}, pad=False, lat=lat, lon=lon)
    corners = items[2:6]
    for c in corners:
        assert mis.distance_m(lat, lon, c.lat, c.lon) == pytest.approx(10 * 2**0.5, rel=0.01)
    assert items[-1].command == mis.NAV_LAND and (items[-1].lat, items[-1].lon) == (lat, lon)
    assert items[-1].p2 == 0
    with pytest.raises(ValueError):
        mis.build("square", {"alt": 12.0, "time": 30.0, "side": 20.0}, pad=False)  # no GPS


class MissionLink(FakeLink):
    def __init__(self):
        super().__init__(sample(armed=False, mode="LOITER", landed=ON_GROUND, alt=0.0))
        self.gps_fix, self.lat, self.lon = 3, 28.6, 77.2
        self.uploads = []

    def upload_mission(self, items):
        self.uploads.append(items)
        return True


def test_mission_manager_uploads_once_again_after_reconnect_and_new_spot():
    link = MissionLink()
    m = mis.MissionManager(link, "square:alt=12,side=20", pad=True)
    m.step(link.snap)
    m.step(link.snap)
    assert len(link.uploads) == 1 and m.state.startswith("ready")
    assert m.is_landing(len(link.uploads[0]) - 1)
    link.connected = False  # Pixhawk rebooted
    m.step(link.snap)
    link.connected, m._last_try = True, 0
    m.step(link.snap)
    assert len(link.uploads) == 2
    link.lat, m._last_try = 28.6001, 0  # carried ~11 m away
    m.step(link.snap)
    assert len(link.uploads) == 3
    link.snap = sample(mode="AUTO")  # flying: never upload in the air
    m._last_try = 0
    link.lat = 28.61
    m.step(link.snap)
    assert len(link.uploads) == 3 and m.state.startswith("flying")


# ---------------- real MAVLink ----------------


def test_flight_link_reads_a_mavlink_autopilot_sends_hold_and_uploads_a_mission():
    mavutil = pytest.importorskip("pymavlink.mavutil")
    from drone.flight import FlightLink

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    link = FlightLink(f"udpin:127.0.0.1:{port}")
    # fake autopilot: a plain UDP socket + pymavlink's encoder/decoder (pymavlink's own udpout
    # reuses the server's port on Windows, so replies would never arrive)
    m = mavutil.mavlink
    enc = m.MAVLink(None, srcSystem=1, srcComponent=1)
    dec = m.MAVLink(None)
    ap = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ap.bind(("127.0.0.1", 0))
    ap.settimeout(0.05)

    def send(msg):
        ap.sendto(msg.pack(enc), ("127.0.0.1", port))

    def received():
        out = []
        while True:
            try:
                data, _ = ap.recvfrom(4096)
            except OSError:
                return out
            out += dec.parse_buffer(data) or []

    try:
        end = time.time() + 5
        while time.time() < end and not (link.connected and link.mode == "LAND" and link.range_m is not None):
            # ArduCopter hexa, armed, custom mode 9 = LAND
            send(
                m.MAVLink_heartbeat_message(
                    m.MAV_TYPE_HEXAROTOR,
                    m.MAV_AUTOPILOT_ARDUPILOTMEGA,
                    m.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED | m.MAV_MODE_FLAG_SAFETY_ARMED,
                    9,
                    m.MAV_STATE_ACTIVE,
                    3,
                )
            )
            send(m.MAVLink_distance_sensor_message(0, 20, 700, 250, 0, 0, 25, 0))  # 2.5 m, pointing down
            send(m.MAVLink_vfr_hud_message(0, 0, 0, 0, 0, -0.4))
            send(m.MAVLink_sys_status_message(0, 0, 0, 0, 11400, -1, -1, 0, 0, 0, 0, 0, 0))
            send(m.MAVLink_raw_imu_message(0, 0, 0, -1000, 0, 0, 0, 0, 0, 0))
            time.sleep(0.1)
        snap = link.snapshot()
        assert snap.armed and snap.mode == "LAND"
        assert snap.alt == 2.5 and snap.climb == pytest.approx(-0.4) and snap.battery_v == 11.4
        assert snap.accel_g == pytest.approx(1.0)
        assert link.drain_samples()
        assert "REQUEST_DATA_STREAM" in [x.get_type() for x in received()]  # the Pi asks for flight data

        assert link.hold()
        time.sleep(0.3)
        brake = 17  # ArduCopter custom mode BRAKE
        asks = [
            x
            for x in received()
            if (x.get_type() == "SET_MODE" and x.custom_mode == brake)
            or (x.get_type() == "COMMAND_LONG" and x.command == m.MAV_CMD_DO_SET_MODE and x.param2 == brake)
        ]
        assert asks  # the BRAKE request reached the autopilot

        # mission upload: the fake autopilot asks for every item, then accepts
        items = mis.build("hover", {"alt": 10.0, "time": 30.0, "side": 20.0}, pad=True)
        import threading

        result = {}
        t = threading.Thread(target=lambda: result.update(ok=link.upload_mission(items)))
        t.start()
        got, end = [], time.time() + 5
        count = None
        while time.time() < end and len(got) < len(items):
            for x in received():
                if x.get_type() == "MISSION_COUNT":
                    count = x.count
                    send(m.MAVLink_mission_request_int_message(1, 191, 0))
                elif x.get_type() == "MISSION_ITEM_INT":
                    got.append(x)
                    if x.seq + 1 < count:
                        send(m.MAVLink_mission_request_int_message(1, 191, x.seq + 1))
            time.sleep(0.02)
        send(m.MAVLink_mission_ack_message(1, 191, m.MAV_MISSION_ACCEPTED))
        t.join(timeout=5)
        assert result.get("ok") is True and count == len(items)
        assert [x.command for x in got] == [i.command for i in items]
        assert got[1].z == 10 and got[3].param2 == 1
    finally:
        link.close()
        ap.close()


def test_printed_pad_is_found_from_high_and_close():
    from drone.make_pad import make_pad

    pad = cv2.cvtColor(make_pad(60), cv2.COLOR_GRAY2BGR)
    finder = PadFinder([0, 1])
    far = np.full((H, W, 3), 140, np.uint8)  # grass-grey ground, pad small in the middle (high up)
    small = cv2.resize(pad, (120, 120), interpolation=cv2.INTER_AREA)
    far[180:300, 260:380] = small
    found = finder.find(far)
    assert found is not None and found[2] > 50  # the big marker
    near = cv2.resize(pad, (1500, 1500))[400:880, 900:1540]  # last metre: only the small one is whole
    found = finder.find(near)
    assert found is not None and found[2] < 300
