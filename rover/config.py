"""Rover tuning in one place. Values marked (legacy) come from our first rover script."""

import os
from dataclasses import dataclass


@dataclass
class RoverConfig:
    rover_id: str = "rover1"
    # BrickPi3 ports (since 20 Dec 2026): left track = MB, right track = MC, ultrasonic = S1
    left_port: str = "PORT_B"
    right_port: str = "PORT_C"
    ultrasonic_port: str = "PORT_1"
    # Flip if the rover turns away from the target on the first hardware test.
    turn_sign: int = 1
    # Flip if "forward" drives the rover backwards.
    drive_sign: int = 1

    # its size; wheel and track are measured by the Calibrate button (rover/calibrate.py) or by hand (env ROVER_*_CM)
    wheel_cm: float = 5.6
    track_cm: float = 12.0
    size_cm: float = 30.0  # longest side of the body
    calibrated: bool = False  # wheel and track were measured: distances can be trusted

    # speeds in motor degrees/second
    max_dps: float = 600
    follow_gap_cm: float = 28  # how near it follows, measured by the ultrasonic (env ROVER_FOLLOW_CM)
    visit_gap_cm: float = 100  # how near it goes to whom it was sent to find
    follow_max_dps: float = 950  # for one track, with the steering on top
    follow_forward_dps: float = 800  # top speed while following; slower the nearer it gets (env ROVER_FOLLOW_DPS)
    follow_gain: float = 18  # dps for each cm it is too far away
    follow_reverse_dps: float = 150  # gently: nothing looks behind
    rotate_limit_dps: float = 320  # (legacy ROTATE_LIMIT)
    steer_gain: float = 2.4  # rad/s of turning for each rad the target is off to the side
    center_tolerance: float = 0.035  # rad; the target counts as straight ahead within this
    coast_s: float = 0.45  # the detector missed it in a picture or two: keep going for this long

    target_near: float = 0.55  # things without a usual size: box height / frame height where it is near enough
    target_full: float = 0.85  # fills the picture, but the ultrasonic does not hear it: no nearer
    lost_after_s: float = 1.0  # stop when the target hasn't been seen for this long, then search
    search_dps: float = 150  # turning on the spot to find it again: towards where it went, one full turn
    ramp_dps_s: float = 900  # speeding up, and
    brake_dps_s: float = 3000  # slowing down, so it does not jerk; for an obstacle it stops at once

    # safety
    stop_distance_cm: float = 20  # block forward motion closer than this (env ROVER_STOP_CM)
    close_echo_window_s: float = 1.0  # "no echo" right after a close reading means too close, not clear
    manual_timeout_s: float = 0.8  # manual drive stops if commands stop arriving (watchdog)
    battery_min_v: float = 9.0  # refuse to drive below this
    # a person whose box is taller than this fraction of the frame is close: no forward motion
    # The Pi camera's view is narrow: a person 1 m away already fills ~75% of the frame height,
    # so only a box that nearly fills it means "about to touch". 0 = off. (env ROVER_PERSON_STOP)
    person_stop_frac: float = 0.85
    person_min_conf: float = 0.4
    # a person or animal in its way, confirmed by the ultrasonic: no forward motion nearer than this; twice as far
    # when coming closer faster than coming_cm_s. 0 = off. (env ROVER_LIVING_STOP_CM; rover/beings.py)
    living_stop_cm: float = 45.0
    coming_cm_s: float = 20.0

    belt_near_dbm: float = -45.0  # a belt heard louder than this is within about a metre (rover/belt_radio.py)
    navigator: str = "planner"  # planner | learned: which one drives around obstacles (ml/nav/report.json)
    hfov_deg: float = 53.5  # camera's horizontal view (Pi Camera v1; v2: 62.2)

    loop_hz: float = 20  # motor/safety loop; the camera + detector run in their own thread
    status_publish_s: float = 1.0

    @classmethod
    def from_env(cls, **given) -> "RoverConfig":
        """Settings from the environment (.env); `given` wins."""

        def number(name: str, default: float) -> float:
            return float(os.environ.get(name) or default)

        from rover import calibrate

        measured = calibrate.load()
        by_hand = os.environ.get("ROVER_WHEEL_CM") and os.environ.get("ROVER_TRACK_CM")
        values = {
            "turn_sign": int(number("ROVER_TURN_SIGN", cls.turn_sign)),
            "drive_sign": int(number("ROVER_DRIVE_SIGN", cls.drive_sign)),
            "follow_gap_cm": number("ROVER_FOLLOW_CM", cls.follow_gap_cm),
            "follow_forward_dps": number("ROVER_FOLLOW_DPS", cls.follow_forward_dps),
            "stop_distance_cm": number("ROVER_STOP_CM", cls.stop_distance_cm),
            "person_stop_frac": number("ROVER_PERSON_STOP", cls.person_stop_frac),
            "wheel_cm": number("ROVER_WHEEL_CM", measured.get("wheel_cm", cls.wheel_cm)),
            "track_cm": number("ROVER_TRACK_CM", measured.get("track_cm", cls.track_cm)),
            "size_cm": number("ROVER_SIZE_CM", cls.size_cm),
            "belt_near_dbm": number("ROVER_BELT_NEAR_DBM", cls.belt_near_dbm),
            "navigator": os.environ.get("ROVER_NAVIGATOR") or cls.navigator,
            "calibrated": bool(measured or by_hand),
            "living_stop_cm": number("ROVER_LIVING_STOP_CM", cls.living_stop_cm),
        }
        return cls(**{**values, **given})
