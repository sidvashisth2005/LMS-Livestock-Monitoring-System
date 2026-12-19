"""BrickPi3 motors and EV3 ultrasonic sensor (real hardware) plus mocks with the same interface."""

import threading
import time

from rover.config import RoverConfig

# EV3 ultrasonic reports 255 cm when no echo comes back: nothing in range, OR an object
# so close (< ~3 cm) the echo is missed. Callers get None and decide (see safety.py).
NO_ECHO_CM = 255.0
ULTRASONIC_WARMUP_S = 4.0  # the EV3 sensor needs ~3.4 s after set_sensor_type
# 0 is not a distance (the sensor starts at ~3 cm): it sends 0 for some seconds after power-on and
# can get stuck there until it is set up again
ULTRASONIC_STUCK_S = 10.0
ULTRASONIC_GONE_S = 2.0  # unplugged: set it up again every few seconds until it is back


class BrickPiHardware:
    """Owns the BrickPi3: tracks, ultrasonic and battery voltage."""

    def __init__(self, cfg: RoverConfig):
        import brickpi3  # only on the Pi

        self.bp = brickpi3.BrickPi3()
        self._errors = brickpi3.SensorError
        ports = (cfg.left_port, cfg.right_port)
        if cfg.turn_sign < 0:  # the cables are the other way round
            ports = ports[::-1]
        self.left, self.right = (getattr(self.bp, p) for p in ports)
        self.us_port = getattr(self.bp, cfg.ultrasonic_port)
        self.sign = cfg.drive_sign
        self.bp.set_sensor_type(self.us_port, self.bp.SENSOR_TYPE.EV3_ULTRASONIC_CM)
        self._us_ready_at = time.time() + ULTRASONIC_WARMUP_S
        self._us_warming: float | None = None  # what distance_cm() says during a warm-up
        self._us_zero_since: float | None = None
        self._us_error_since: float | None = None
        self._us_worked = False
        self._lock = threading.Lock()

    def drive(self, left_dps: float, right_dps: float) -> None:
        with self._lock:
            self.bp.set_motor_dps(self.left, self.sign * left_dps)
            self.bp.set_motor_dps(self.right, self.sign * right_dps)

    def stop(self) -> None:
        with self._lock:
            self.bp.set_motor_power(self.left, 0)
            self.bp.set_motor_power(self.right, 0)

    def distance_cm(self) -> float | None:
        now = time.time()
        if now < self._us_ready_at:
            return self._us_warming
        with self._lock:
            try:
                v = float(self.bp.get_sensor(self.us_port))
            except self._errors:
                if self._us_error_since is None:
                    self._us_error_since = now
                elif now - self._us_error_since > ULTRASONIC_GONE_S:
                    self._restart_ultrasonic(now)
                # it worked and now it is gone: blocked (0 cm), never drive forward blind.
                # Never seen at all: this rover has none fitted, as before.
                return 0.0 if self._us_worked else None
            self._us_error_since = None
            if v > 0:
                self._us_worked = True
                self._us_zero_since = None
            elif self._us_zero_since is None:
                self._us_zero_since = now
            elif now - self._us_zero_since > ULTRASONIC_STUCK_S:
                self._us_worked = True
                self._restart_ultrasonic(now)
        return None if v >= NO_ECHO_CM else v

    def ultrasonic_ok(self) -> bool:
        """Has it given a real reading ("nothing in range" counts) since the start?"""
        return self._us_worked

    def wheel_degrees(self) -> tuple[float, float]:
        """How far each motor has turned, (left, right); forward counts up."""
        with self._lock:
            left, right = self.bp.get_motor_encoder(self.left), self.bp.get_motor_encoder(self.right)
        return self.sign * left, self.sign * right

    def _restart_ultrasonic(self, now: float) -> None:
        self.bp.set_sensor_type(self.us_port, self.bp.SENSOR_TYPE.EV3_ULTRASONIC_CM)
        self._us_ready_at = now + ULTRASONIC_WARMUP_S
        # still blocked for safety.py until a real reading comes
        self._us_warming = 0.0 if self._us_worked else None
        self._us_zero_since = self._us_error_since = None

    def battery_v(self) -> float | None:
        with self._lock:
            try:
                return round(self.bp.get_voltage_battery(), 2)
            except Exception:  # SPI hiccup: report unknown rather than crash the loop
                return None

    def close(self) -> None:
        with self._lock:
            self.bp.reset_all()


class MockHardware:
    """Laptop stand-in. Logs motor commands; distance and battery can be changed at runtime."""

    def __init__(self, cfg: RoverConfig, distance_cm: float | None = 120.0, battery_v: float = 11.4):
        self.left_dps = 0.0
        self.right_dps = 0.0
        self.mock_distance = distance_cm
        self.mock_battery = battery_v
        self.log: list[tuple[float, float, float]] = []
        self._turned = (0.0, 0.0)
        self._turned_at = time.monotonic()
        self._lock = threading.Lock()

    def ultrasonic_ok(self) -> bool:
        return True

    def wheel_degrees(self) -> tuple[float, float]:
        with self._lock:
            now = time.monotonic()
            dt, self._turned_at = now - self._turned_at, now
            self._turned = (self._turned[0] + self.left_dps * dt, self._turned[1] + self.right_dps * dt)
            return self._turned

    def drive(self, left_dps: float, right_dps: float) -> None:
        self.wheel_degrees()
        if (left_dps, right_dps) != (self.left_dps, self.right_dps):
            self.log.append((time.time(), left_dps, right_dps))
            del self.log[:-200]
        self.left_dps, self.right_dps = left_dps, right_dps

    def stop(self) -> None:
        self.drive(0.0, 0.0)

    def distance_cm(self) -> float | None:
        return self.mock_distance

    def battery_v(self) -> float | None:
        return self.mock_battery

    def close(self) -> None:
        self.stop()
