"""Rover tuning in one place. Values marked (legacy) come from our first rover script."""

import os
from dataclasses import dataclass, field


@dataclass
class RoverConfig:
    rover_id: str = "rover1"
    # BrickPi3 ports (legacy): left track = D, right track = C, ultrasonic = sensor port 2
    left_port: str = "PORT_D"
    right_port: str = "PORT_C"
    ultrasonic_port: str = "PORT_2"
    # Flip if the rover turns away from the target on the first hardware test.
    turn_sign: int = 1
    # Flip if "forward" drives the rover backwards.
    drive_sign: int = 1

    # its size; wheel and track are measured with `python -m rover.patrol --calibrate` (env ROVER_*_CM)
    wheel_cm: float = 5.6
    track_cm: float = 12.0
    size_cm: float = 30.0  # longest side of the body
    calibrated: bool = False  # wheel and track were measured: distances can be trusted

    # speeds in motor degrees/second
    max_dps: float = 600
    follow_forward_dps: float = 260  # (legacy FORWARD_SPEED)
    follow_reverse_dps: float = 300  # (legacy REVERSE_SPEED)
    rotate_limit_dps: float = 320  # (legacy ROTATE_LIMIT)
    kp: float = 0.32  # (legacy) dps per pixel of error at 320 px width
    kd: float = 0.18  # (legacy)
    center_tolerance: float = 0.09  # fraction of frame width (legacy 30 px of 320)

    # how close the target is, as box height / frame height
    target_far: float = 0.35  # smaller: drive towards it
    target_near: float = 0.55  # between near and full: hold position
    target_full: float = 0.75  # larger: back off
    # (far, near, full) for those whose size differs: a person 1 m away fills ~75% of the picture
    target_sizes: dict = field(
        default_factory=lambda: {"person": (0.45, 0.62, 0.85), "cat": (0.2, 0.32, 0.5), "bird": (0.15, 0.25, 0.4)}
    )
    lost_after_s: float = 1.0  # stop when the target hasn't been seen for this long, then search
    search_dps: float = 150  # turning on the spot to find it again: towards where it went, one full turn
    ramp_dps_s: float = 1200  # follow and missions speed up gently; stopping is always at once

    # safety
    stop_distance_cm: float = 20  # block forward motion closer than this (env ROVER_STOP_CM)
    close_echo_window_s: float = 1.0  # "no echo" right after a close reading means too close, not clear
    manual_timeout_s: float = 0.5  # manual drive stops if commands stop arriving (watchdog)
    battery_min_v: float = 9.0  # refuse to drive below this
    # a person whose box is taller than this fraction of the frame is close: no forward motion
    # The Pi camera's view is narrow: a person 1 m away already fills ~75% of the frame height,
    # so only a box that nearly fills it means "about to touch". 0 = off. (env ROVER_PERSON_STOP)
    person_stop_frac: float = 0.85
    person_min_conf: float = 0.4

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

        values = {
            "turn_sign": int(number("ROVER_TURN_SIGN", cls.turn_sign)),
            "drive_sign": int(number("ROVER_DRIVE_SIGN", cls.drive_sign)),
            "stop_distance_cm": number("ROVER_STOP_CM", cls.stop_distance_cm),
            "person_stop_frac": number("ROVER_PERSON_STOP", cls.person_stop_frac),
            "wheel_cm": number("ROVER_WHEEL_CM", cls.wheel_cm),
            "track_cm": number("ROVER_TRACK_CM", cls.track_cm),
            "size_cm": number("ROVER_SIZE_CM", cls.size_cm),
            "belt_near_dbm": number("ROVER_BELT_NEAR_DBM", cls.belt_near_dbm),
            "navigator": os.environ.get("ROVER_NAVIGATOR") or cls.navigator,
            "calibrated": bool(os.environ.get("ROVER_WHEEL_CM") and os.environ.get("ROVER_TRACK_CM")),
        }
        return cls(**{**values, **given})
