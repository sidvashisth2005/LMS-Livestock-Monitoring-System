from drone.params import changes, read_param_file, restorable, write_param_file


def test_round_trip(tmp_path):
    p = tmp_path / "x.param"
    write_param_file(p, {"BATT_VOLT_MULT": 10.10101, "FRAME_CLASS": 2.0}, "test")
    assert read_param_file(p) == {"BATT_VOLT_MULT": 10.10101, "FRAME_CLASS": 2.0}


def test_skips_counters_and_hardware_ids():
    assert not restorable("STAT_RUNTIME")
    assert not restorable("BARO1_GND_PRESS")
    assert not restorable("COMPASS_DEV_ID")
    assert restorable("COMPASS_OFS_X") and restorable("COMPASS_PRIO1_ID") and restorable("INS_ACCOFFS_X")


def test_changes_writes_only_differences_and_reports_hidden_names():
    current = {"FRAME_CLASS": 0.0, "BATT_MONITOR": 0.0, "RC3_MIN": 1100.0, "STAT_BOOTCNT": 3.0}
    wanted = {"FRAME_CLASS": 2.0, "BATT_MONITOR": 4.0, "RC3_MIN": 1100.0, "BATT_VOLT_MULT": 10.1, "STAT_BOOTCNT": 9.0}
    todo, unknown = changes(current, wanted)
    assert todo == {"FRAME_CLASS": 2.0, "BATT_MONITOR": 4.0}
    assert unknown == ["BATT_VOLT_MULT"]
