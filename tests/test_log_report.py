"""drone/log_report.py: flights and touchdown ratings from DataFlash-style records (no .bin needed)."""

from drone.log_report import LogAnalyser, advice, summarise


class _P:
    name = "test.bin"


def fly(
    a: LogAnalyser,
    *,
    descent: float,
    impact_g: float,
    volt_air: float,
    crt_scale: float = 1.0,
    arm_record: bool = True,
    t0: float = 10.0,
) -> None:
    """Arm, climb to 3 m, come down at `descent` m/s, hit with `impact_g` about 0.5 s after the
    barometer reads 0 (it lags the real height, as on the real drone), then disarm."""
    a.crt_scale = crt_scale
    a.add(t0 - 1, "BAT", {"Inst": 0, "Volt": 11.2})
    a.add(t0 - 1, "MODE", {"Mode": 0})
    if arm_record:
        a.add(t0, "ARM", {"ArmState": 1})
    t = t0
    for i in range(30):  # climb
        t += 0.1
        a.add(t, "CTUN", {"Alt": i * 0.1, "CRt": 1.0 / crt_scale, "ThO": 0.4})
    a.add(t, "BAT", {"Inst": 0, "Volt": volt_air})
    alt = 3.0
    while alt > 0:  # descend
        t += 0.1
        alt = max(0.0, alt - descent * 0.1)
        a.add(t, "IMU", {"I": 0, "AccX": 0, "AccY": 0, "AccZ": -9.81})
        a.add(t, "RCOU", {f"C{i}": 1950 for i in range(1, 7)})
        a.add(t, "CTUN", {"Alt": alt, "CRt": -descent / crt_scale, "ThO": 0.5})
    for i in range(30):  # on the ground, still armed; the impact lands ~0.5 s in
        t += 0.1
        acc = -9.81 * impact_g if i == 5 else -9.81
        a.add(t, "IMU", {"I": 0, "AccX": 0, "AccY": 0, "AccZ": acc})
        a.add(t, "CTUN", {"Alt": 0.0, "CRt": 0.0, "ThO": 0.15})
    a.add(t, "ARM", {"ArmState": 0})
    a.flush()


def test_gentle_landing_is_ok():
    a = LogAnalyser()
    fly(a, descent=0.3, impact_g=1.5, volt_air=11.0)
    td = summarise(_P(), a)["flights"][0]["touchdowns"]
    assert len(td) == 1 and td[0]["verdict"] == "OK"


def test_late_impact_is_caught_and_rated_bad():
    a = LogAnalyser()
    fly(a, descent=0.4, impact_g=5.0, volt_air=11.0)
    td = summarise(_P(), a)["flights"][0]["touchdowns"][0]
    assert td["peak_g"] >= 4.9 and td["verdict"] == "BAD"


def test_fast_descent_on_sagging_battery_explained():
    a = LogAnalyser()
    a.add(0, "MSG", {"Message": "Warning: Arming Checks Disabled"})
    fly(a, descent=2.5, impact_g=2.0, volt_air=8.5)
    rep = summarise(_P(), a)
    f = rep["flights"][0]
    assert f["touchdowns"][0]["verdict"] == "BAD"
    assert f["touchdowns"][0]["motor_max_pwm"] == 1950
    why = " ".join(advice(rep))
    assert "8.5 V" in why and "motors at their limit" in why and "no GPS" in why


def test_old_logs_in_cm_per_s_read_the_same():
    a = LogAnalyser()
    fly(a, descent=2.0, impact_g=1.0, volt_air=11.0, crt_scale=0.01)
    assert summarise(_P(), a)["flights"][0]["touchdowns"][0]["descent_ms"] == 2.0


def test_log_that_starts_armed_still_counts():
    a = LogAnalyser()
    fly(a, descent=0.3, impact_g=1.2, volt_air=11.0, arm_record=False)
    assert len(summarise(_P(), a)["flights"]) == 1


def test_bench_arming_is_not_a_flight():
    a = LogAnalyser()
    a.add(1, "ARM", {"ArmState": 1})
    for i in range(20):
        a.add(1 + i * 0.1, "CTUN", {"Alt": 0.1, "CRt": 0.0, "ThO": 0.12})
    a.add(3, "ARM", {"ArmState": 0})
    a.flush()
    assert summarise(_P(), a)["flights"] == []


def test_volt_scale_corrects_old_logs():
    from drone.log_report import LogAnalyser

    a = LogAnalyser()
    a.volt_scale = 1.066
    a.add(0.0, "BAT", {"Inst": 0, "Volt": 10.0})
    assert abs(a.volt - 10.66) < 1e-9
