"""The drone Pi's link to the Pixhawk (MAVLink over TELEM2).

The Pi READS flight data and sends only high-level things: the mission to fly (uploaded while
disarmed), mode changes (BRAKE to wait over a blocked landing spot, back to LAND/AUTO when it is
clear) and landing-pad angles (LANDING_TARGET) for ArduPilot's precision landing. It never arms
and never touches the motors: ArduPilot balances all six, and the pilot's RC mode switch always
overrides anything the Pi asks for.

    FlightLink("/dev/serial0", 921600)        on the drone (Pixhawk TELEM2)
    FlightLink("udpin:0.0.0.0:14550")         ArduPilot SITL on the laptop
"""

import logging
import math
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass

log = logging.getLogger("drone.flight")

# MAVLink EXTENDED_SYS_STATE.landed_state
ON_GROUND, IN_AIR, TAKEOFF, LANDING = 1, 2, 3, 4


@dataclass
class Sample:
    """One moment of flight data. Heights in metres, climb in m/s (+ = up), accel in g."""

    t: float
    armed: bool
    mode: str | None
    landed_state: int | None
    alt: float | None
    climb: float | None
    accel_g: float | None
    battery_v: float | None


class FlightLink:
    STALE_S = 3.0

    def __init__(self, device: str, baud: int = 921600):
        from pymavlink import mavutil  # only needed on the drone / with SITL

        self._mavutil = mavutil
        self.device = device
        self.master = mavutil.mavlink_connection(device, baud=baud, source_system=1, source_component=191)
        self.lock = threading.Lock()
        self.mode: str | None = None
        self.armed = False
        self.landed_state: int | None = None
        self.range_m: float | None = None  # downward LiDAR
        self._range_t = 0.0
        self.rel_alt: float | None = None  # barometer/GPS height above home
        self.climb: float | None = None
        self.accel_g: float | None = None
        self.battery_v: float | None = None
        self.lat: float | None = None  # degrees, from the GPS
        self.lon: float | None = None
        self.gps_fix = 0  # GPS_RAW_INT fix_type: 3 = 3D fix
        self.mission_seq: int | None = None  # mission item being flown (MISSION_CURRENT)
        self._mission_q: queue.Queue = queue.Queue()
        self.last_heartbeat = 0.0
        self._samples: deque[Sample] = deque(maxlen=2000)
        self._streams_requested = 0.0
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    # ---------- reading ----------
    @property
    def connected(self) -> bool:
        return time.time() - self.last_heartbeat < self.STALE_S

    @property
    def alt(self) -> float | None:
        """Height above the ground: the LiDAR when it has a fresh reading, else height above home."""
        if self.range_m is not None and time.time() - self._range_t < 1.0:
            return self.range_m
        return self.rel_alt

    def _loop(self) -> None:
        last_beat = 0.0
        while self._running:
            now = time.time()
            if now - last_beat >= 1.0:
                self._send_heartbeat()
                last_beat = now
            if self.connected and now - self._streams_requested > 30:
                self._request_streams()  # again every 30 s: the Pixhawk forgets after a reboot
            try:
                msg = self.master.recv_match(blocking=True, timeout=0.5)
            except Exception:
                log.exception("MAVLink read failed")
                time.sleep(1)
                continue
            if msg is not None:
                self.handle(msg)

    def handle(self, msg) -> None:
        kind = msg.get_type()
        now = time.time()
        add = False
        if kind in ("MISSION_REQUEST", "MISSION_REQUEST_INT", "MISSION_ACK"):
            self._mission_q.put(msg)  # answered by upload_mission()
            return
        with self.lock:
            if kind == "HEARTBEAT":
                if msg.get_srcComponent() != 1 or msg.type == self._mavutil.mavlink.MAV_TYPE_GCS:
                    return  # only the autopilot's own heartbeat
                self.last_heartbeat = now
                self.armed = bool(msg.base_mode & self._mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                self.mode = self._mavutil.mode_string_v10(msg)
                add = True
            elif kind == "EXTENDED_SYS_STATE":
                self.landed_state = msg.landed_state or None
            elif kind == "DISTANCE_SENSOR" and msg.orientation == 25:  # pointing down
                self.range_m, self._range_t = msg.current_distance / 100.0, now
            elif kind == "RANGEFINDER":
                self.range_m, self._range_t = float(msg.distance), now
            elif kind == "GLOBAL_POSITION_INT":
                self.rel_alt = msg.relative_alt / 1000.0
                if msg.lat or msg.lon:
                    self.lat, self.lon = msg.lat / 1e7, msg.lon / 1e7
                self.climb = -msg.vz / 100.0  # vz is cm/s, positive DOWN
            elif kind == "VFR_HUD":
                self.climb = float(msg.climb)
            elif kind in ("RAW_IMU", "SCALED_IMU", "SCALED_IMU2"):
                # ArduPilot sends these in milli-g
                self.accel_g = math.sqrt(msg.xacc**2 + msg.yacc**2 + msg.zacc**2) / 1000.0
                add = True
            elif kind == "GPS_RAW_INT":
                self.gps_fix = msg.fix_type
            elif kind == "MISSION_CURRENT":
                self.mission_seq = msg.seq
            elif kind == "SYS_STATUS" and msg.voltage_battery not in (0, 65535):
                self.battery_v = msg.voltage_battery / 1000.0
            if add:
                self._samples.append(self._sample(now))

    def _sample(self, now: float) -> Sample:
        return Sample(now, self.armed, self.mode, self.landed_state, self.alt, self.climb, self.accel_g, self.battery_v)

    def snapshot(self) -> Sample:
        with self.lock:
            return self._sample(time.time())

    def drain_samples(self) -> list[Sample]:
        with self.lock:
            out = list(self._samples)
            self._samples.clear()
            return out

    # ---------- sending ----------
    def _send_heartbeat(self) -> None:
        m = self._mavutil.mavlink
        try:
            self.master.mav.heartbeat_send(m.MAV_TYPE_ONBOARD_CONTROLLER, m.MAV_AUTOPILOT_INVALID, 0, 0, 0)
        except Exception:
            pass  # no peer yet (UDP before the first packet)

    def _request_streams(self) -> None:
        m = self._mavutil.mavlink
        ts, tc = self.master.target_system, self.master.target_component
        self.master.mav.request_data_stream_send(ts, tc, m.MAV_DATA_STREAM_ALL, 10, 1)
        # faster IMU so the touchdown jolt is not missed; landed state and LiDAR at 10 Hz
        for msg_id, hz in ((27, 50), (245, 10), (132, 10)):  # RAW_IMU, EXTENDED_SYS_STATE, DISTANCE_SENSOR
            self.master.mav.command_long_send(
                ts, tc, m.MAV_CMD_SET_MESSAGE_INTERVAL, 0, msg_id, 1e6 / hz, 0, 0, 0, 0, 0
            )
        self._streams_requested = time.time()

    def set_mode(self, mode: str) -> bool:
        """Ask for a flight mode by name (BRAKE, LAND, AUTO, ...). The RC mode switch still wins."""
        if not self.connected:
            return False
        log.warning("asking the Pixhawk for mode %s", mode)
        self.master.set_mode(mode)
        return True

    def hold(self) -> bool:
        """Stop and hold position (BRAKE)."""
        return self.set_mode("BRAKE")

    def send_landing_target(self, angle_x: float, angle_y: float, t_capture: float | None = None) -> None:
        """Pad direction in the camera image, radians from the centre (x right, y down).

        Distance 0 = ArduPilot uses its own downward rangefinder, which is more accurate than
        anything the Pi knows (ardupilot.org/dev/docs/mavlink-precision-landing.html).
        time_usec = when the frame was taken, so ArduPilot can allow for the camera's delay."""
        m = self._mavutil.mavlink
        t = int((t_capture or time.time()) * 1e6)
        self.master.mav.landing_target_send(t, 0, m.MAV_FRAME_BODY_FRD, angle_x, angle_y, 0.0, 0.0, 0.0)

    def upload_mission(self, items: list, timeout: float = 3.0) -> bool:
        """Mission upload protocol: MISSION_COUNT, answer each MISSION_REQUEST(_INT), wait for ACK.

        `items`: drone.mission.Item list (item 0 is home; ArduPilot replaces it)."""
        m = self._mavutil.mavlink
        ts, tc = self.master.target_system, self.master.target_component
        while not self._mission_q.empty():
            self._mission_q.get_nowait()
        self.master.mav.mission_count_send(ts, tc, len(items), 0)
        while True:
            try:
                msg = self._mission_q.get(timeout=timeout)
            except queue.Empty:
                log.error("mission upload: no answer from the Pixhawk")
                return False
            if msg.get_type() == "MISSION_ACK":
                ok = msg.type == m.MAV_MISSION_ACCEPTED
                (log.info if ok else log.error)("mission upload %s (ack %d)", "done" if ok else "REFUSED", msg.type)
                return ok
            it = items[msg.seq]
            self.master.mav.mission_item_int_send(
                ts, tc, msg.seq, it.frame, it.command, 0, 1,
                it.p1, it.p2, it.p3, it.p4, int(it.lat * 1e7), int(it.lon * 1e7), it.alt, 0,
            )  # fmt: skip

    def close(self) -> None:
        self._running = False
        self._thread.join(timeout=2)
        self.master.close()
