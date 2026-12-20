"""The rover's muscles and its distance sensor, both on the BrickPi3 board.

RealMotors talks to the hardware. FakeMotors has the same functions but only remembers what it was
told, so the whole program can be tried on a laptop.

Speeds are in degrees per second (how far the motor's axle turns). 360 = one turn a second.
"""

import time

# Which cable is in which socket (MB, MC and S1 on the board). Rover turns the wrong way? Swap LEFT and RIGHT.
LEFT, RIGHT = "PORT_B", "PORT_C"
ULTRASONIC = "PORT_1"
FORWARD = 1  # "forward" drives backwards? Make this -1

NOTHING_AHEAD = 255  # the sensor says 255 when no echo comes back
WARM_UP_S = 4  # the sensor needs this long after it is set up


class RealMotors:
    def __init__(self):
        import brickpi3  # only exists on the rover's Pi

        self.board = brickpi3.BrickPi3()
        self.sensor_error = brickpi3.SensorError
        self.left, self.right = getattr(self.board, LEFT), getattr(self.board, RIGHT)
        self.sensor = getattr(self.board, ULTRASONIC)
        self.sensor_found = False  # has it ever answered?
        self.start_sensor()

    def start_sensor(self):
        self.board.set_sensor_type(self.sensor, self.board.SENSOR_TYPE.EV3_ULTRASONIC_CM)
        self.sensor_ready = time.monotonic() + WARM_UP_S
        self.bad_since = None

    def drive(self, left, right):
        if left == 0 and right == 0:
            self.board.set_motor_power(self.left + self.right, 0)
            return
        self.board.set_motor_dps(self.left, FORWARD * left)
        self.board.set_motor_dps(self.right, FORWARD * right)

    def distance_cm(self):
        """Free space ahead. None = nothing near. 0 = the sensor is lost, so treat the way as blocked."""
        now = time.monotonic()
        unknown = 0 if self.sensor_found else None  # never found: this rover has none
        if now < self.sensor_ready:
            return unknown
        try:
            distance = self.board.get_sensor(self.sensor)
            self.sensor_found = True
        except self.sensor_error:
            distance = 0
        if distance > 0:
            self.bad_since = None
            return None if distance >= NOTHING_AHEAD else distance
        # A loose cable, or it says 0 (often for a while after power-on): set it up again after 10 s.
        self.bad_since = self.bad_since or now
        if now - self.bad_since > 10:
            self.start_sensor()
        return 0 if self.sensor_found else None

    def battery_v(self):
        return round(self.board.get_voltage_battery(), 1)

    def close(self):
        self.board.reset_all()  # stops the motors


class FakeMotors:
    def __init__(self):
        self.speeds = (0, 0)
        self.fake_distance = 120
        self.fake_battery = 11.4

    def drive(self, left, right):
        self.speeds = (left, right)

    def distance_cm(self):
        return self.fake_distance

    def battery_v(self):
        return self.fake_battery

    def close(self):
        self.drive(0, 0)
