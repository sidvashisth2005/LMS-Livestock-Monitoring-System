"""The ArduPilot parameter files that go on the Pixhawk: safety values present and sane."""

from pathlib import Path

import pytest

ARDU = Path(__file__).resolve().parent.parent / "drone" / "ardupilot"


def read(name: str) -> dict[str, float]:
    out = {}
    for line in (ARDU / name).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "," in line:
            k, v = line.split(",", 1)
            out[k.strip()] = float(v)
    return out


def test_restore_file_has_the_safety_fixes():
    p = read("s550_restore_4.7.1.param")
    assert len(p) > 900  # the whole setup, not a fragment
    assert (p["FRAME_CLASS"], p["FRAME_TYPE"]) == (2, 1)  # hexa X
    assert p["ARMING_SKIPCHK"] == 0  # every pre-arm check on
    # arm only with headroom above the failsafe (take-off sag ~0.7 V); LOW above where SITL sinks (~11.0 V)
    assert p["BATT_ARM_VOLT"] >= p["BATT_LOW_VOLT"] + 0.6
    assert p["BATT_LOW_VOLT"] >= 11.2 and p["BATT_LOW_VOLT"] > p["BATT_CRT_VOLT"]
    assert p["BATT_FS_LOW_ACT"] == 1 and p["BATT_FS_CRT_ACT"] == 1  # land, not RTL without GPS
    assert p["LAND_SPD_MS"] <= 0.5 and p["PILOT_SPD_DN"] <= 1.0
    assert p["GPS1_TYPE"] != 0
    assert not any(k.startswith("STAT_") or k.endswith("_DEV_ID") for k in p)  # read-only / per-board


def test_landing_file_uses_copter_47_names():
    p = read("s550_landing.param")
    for old in ("LAND_SPEED", "LAND_ALT_LOW", "WPNAV_SPEED_DN", "PILOT_SPEED_DN", "RTL_ALT", "RNGFND1_MIN_CM"):
        assert old not in p, f"{old} is a Copter 4.5 name; 4.7.1 on the Pixhawk ignores it"
    assert p["LAND_SPD_MS"] == 0.3 and p["RNGFND1_TYPE"] == 25 and p["RNGFND1_ADDR"] == 16 and p["ARMING_SKIPCHK"] == 0
    restore = read("s550_restore_4.7.1.param")  # loaded second: must not undo the restore file's battery values
    for k in ("BATT_LOW_VOLT", "BATT_CRT_VOLT", "BATT_LOW_TIMER", "BATT_ARM_VOLT", "BATT_FS_LOW_ACT"):
        if k in p:
            assert p[k] == restore[k], k


def test_sitl_reads_every_setting_it_tests():
    sitl = pytest.importorskip("drone.sitl_check")  # needs pymavlink
    p = sitl.wanted_params()
    missing = [k for k in sitl.FROM_FILES if k not in p]
    assert not missing, f"not in the param files: {missing}"


def test_gps_port_and_pi_link_agree_across_files():
    restore, landing = read("s550_restore_4.7.1.param"), read("s550_landing.param")
    # the GPS is on SERIAL 4/5 (SERIAL4); GPS 1 takes the first GPS-protocol port, so SERIAL3 must not be one
    assert restore["SERIAL4_PROTOCOL"] == 5 and restore["SERIAL3_PROTOCOL"] != 5
    assert "SERIAL4_PROTOCOL" not in landing, "the landing file would switch the GPS off"
    # the Pi on TELEM2 and the Pixhawk must use the same speed
    env = (ARDU.parent.parent / "infra" / "pi" / "pi.env.example").read_text()
    pi_baud = int(next(line.split("=", 1)[1] for line in env.splitlines() if line.startswith("DRONE_MAVLINK_BAUD=")))
    for p in (restore, landing):
        assert p["SERIAL2_PROTOCOL"] == 2 and int(p["SERIAL2_BAUD"]) == pi_baud // 1000
