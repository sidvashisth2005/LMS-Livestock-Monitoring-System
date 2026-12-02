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


def test_log_names_sort_by_id_and_carry_the_date():
    from drone.params import log_name

    assert log_name(7, 1796144044) == "log007_20261201_165404.bin"
    assert log_name(12, 0) == "log012_notime.bin"


class _FakeMav:
    """Answers LOG_REQUEST_LIST / LOG_REQUEST_DATA like ArduPilot: 90-byte LOG_DATA chunks."""

    def __init__(self, logs, drop_every=0):
        self.logs, self.queue, self.drop_every, self.sent = logs, [], drop_every, 0

    def log_request_list_send(self, *a):
        from types import SimpleNamespace as NS

        for i, (t, data) in self.logs.items():
            self.queue.append(
                NS(get_type=lambda: "LOG_ENTRY", id=i, num_logs=len(self.logs), time_utc=t, size=len(data))
            )

    def log_request_data_send(self, sys_id, comp, log_id, ofs, count):
        from types import SimpleNamespace as NS

        data = self.logs[log_id][1]
        for o in range(ofs, min(ofs + count, len(data)), 90):
            self.sent += 1
            if self.drop_every and self.sent % self.drop_every == 0:
                continue  # a packet lost on the radio
            chunk = data[o : o + 90]
            self.queue.append(NS(get_type=lambda: "LOG_DATA", id=log_id, ofs=o, count=len(chunk), data=list(chunk)))

    def log_request_end_send(self, *a):
        pass


class _FakeLink:
    def __init__(self, mav):
        from types import SimpleNamespace as NS

        self.m = NS(mav=mav, target_system=1, target_component=1, recv_match=self._recv)

    def _recv(self, type=None, blocking=True, timeout=1):
        q = self.m.mav.queue
        while q:
            msg = q.pop(0)
            if msg.get_type() == type:
                return msg
        return None


def test_download_logs_reassembles_chunks_and_skips_existing(tmp_path):
    from drone.params import download_logs

    logs = {1: (1796144044, bytes(range(256)) * 5), 2: (1796144100, b"x" * 1000)}
    saved = download_logs(_FakeLink(_FakeMav(logs, drop_every=7)), tmp_path)
    assert [p.read_bytes() for p in saved] == [logs[1][1], logs[2][1]]
    assert download_logs(_FakeLink(_FakeMav(logs)), tmp_path) == []  # already there
