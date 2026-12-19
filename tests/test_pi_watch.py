"""infra/pi_watch.py wake-up: the dashboard comes back only when the rover boots again."""

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "infra"))
import pi_watch  # noqa: E402


def _setup(tmp_path, monkeypatch, slept: dict | None):
    started = []
    monkeypatch.setattr(pi_watch, "SLEEP", tmp_path / "dashboard_sleep.json")
    monkeypatch.setattr(pi_watch.subprocess, "Popen", lambda *a, **k: started.append(a))
    if slept is not None:
        pi_watch.SLEEP.write_text(json.dumps(slept))
    return started


def test_new_boot_wakes_the_dashboard_once(tmp_path, monkeypatch):
    started = _setup(tmp_path, monkeypatch, {"since": time.time(), "rover_boot": "boot-1"})
    pi_watch.wake_if_rover_restarted("boot-1")  # last beacons of the rover being shut down
    assert started == [] and pi_watch.SLEEP.exists()
    pi_watch.wake_if_rover_restarted("boot-2")  # switched on again
    assert len(started) == 1 and not pi_watch.SLEEP.exists()
    pi_watch.wake_if_rover_restarted("boot-2")
    assert len(started) == 1


def test_not_asleep_does_nothing(tmp_path, monkeypatch):
    started = _setup(tmp_path, monkeypatch, None)
    pi_watch.wake_if_rover_restarted("boot-9")
    assert started == []


def test_unknown_boot_waits_out_the_shutdown(tmp_path, monkeypatch):
    started = _setup(tmp_path, monkeypatch, {"since": time.time(), "rover_boot": None})
    pi_watch.wake_if_rover_restarted("boot-1")
    assert started == []
    pi_watch.SLEEP.write_text(json.dumps({"since": time.time() - 120, "rover_boot": None}))
    pi_watch.wake_if_rover_restarted("boot-1")
    assert len(started) == 1


def test_api_finds_the_rover_boot_by_role(tmp_path, monkeypatch):
    from backend.api import rover

    monkeypatch.setattr(rover, "ROOT", tmp_path)
    assert rover._rover_boot() is None  # no watcher has run yet
    (tmp_path / "logs").mkdir()
    state = {
        "pi": {"role": "rover", "boot": "old-card", "ts": 1},
        "lmspi": {"role": "rover", "boot": "boot-7", "ts": 2},
        "rpi-1": {"role": "barn", "boot": "barn-boot", "ts": 3},
    }
    (tmp_path / "logs" / "pi_state.json").write_text(json.dumps(state))
    assert rover._rover_boot() == "boot-7"


def test_api_follows_a_new_rover_address(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from backend.api import rover

    monkeypatch.setattr(rover, "settings", SimpleNamespace(rover_url="http://10.0.0.1:8080"))
    monkeypatch.setattr(rover, "ROOT", tmp_path)
    monkeypatch.setattr(rover, "_env_seen", None)
    monkeypatch.setattr(rover, "_new_url", None)
    assert rover._url("/status") == "http://10.0.0.1:8080/status"  # no .env: the start-up value
    (tmp_path / ".env").write_text("")  # caught while being rewritten
    assert rover._url("/status") == "http://10.0.0.1:8080/status"
    (tmp_path / ".env").write_text("ROVER_URL=http://10.0.9.28:8080\n")
    assert rover._url("/status") == "http://10.0.9.28:8080/status"


def test_update_fails_loudly_while_the_pi_is_still_booting(tmp_path, monkeypatch):
    import subprocess

    import pytest

    find_pi = pi_watch.find_pi
    monkeypatch.setattr(find_pi, "ENV", tmp_path / ".env")
    answer = {"code": 255}
    monkeypatch.setattr(
        find_pi, "sh", lambda *a, **k: subprocess.CompletedProcess(a, answer["code"], stdout="", stderr="refused")
    )
    with pytest.raises(ConnectionError):  # the watcher catches this and retries on the next beacon
        find_pi.update("rpi-1", "10.0.0.9", "10.0.0.1")
    answer["code"] = 1  # logged in, MQTT_HOST already right
    find_pi.update("rpi-1", "10.0.0.9", "10.0.0.1")
