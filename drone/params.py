"""Back up and restore every Pixhawk parameter, calibrations included, over USB or telemetry.

Accel, compass, radio and battery-voltage calibrations are all stored as parameters
(INS_ACC*, COMPASS_OFS*/DIA*/ODI*, RC*_MIN/MAX/TRIM, BATT_VOLT_MULT), so a backup taken after
calibrating brings the drone back after a reset without redoing them. Recalibrate anyway if the
hardware changed (new GPS/compass, Pixhawk remounted).

Close Mission Planner first (it holds the port), keep the drone disarmed:
    python -m drone.params backup                       # -> drone/config_baseline/pixhawk_backup_<date>.param
    python -m drone.params restore drone/config_baseline/pixhawk_backup_<date>.param
    python -m drone.params backup --port COM9 --baud 57600   # over the telemetry radio
    python -m drone.params logs                         # flight logs off the SD card -> D:/lms-ml/drone-logs
    python -m drone.params backup --logs                # both

Logs are big, so they go outside the repo; ones already downloaded (same name and size) are skipped.
Read them with `python -m drone.log_report D:/lms-ml/drone-logs`.
"""

import argparse
import os
import sys
import time
from pathlib import Path

BASELINE = Path(__file__).parent / "config_baseline"
LOGS_DIR = Path(os.environ.get("LMS_DRONE_LOGS", "D:/lms-ml/drone-logs"))

# Never written back: counters, values the board measures at boot, and sensor hardware IDs it
# detects itself (a restored calibration is matched to the sensor by COMPASS_PRIO*_ID / INS_*_ID).
SKIP_PREFIXES = ("STAT_", "FORMAT_VERSION", "SYSID_SW_")
SKIP_PARTS = ("_GND_PRESS", "_DEV_ID")


def read_param_file(path: Path) -> dict[str, float]:
    """`NAME,VALUE` lines (Mission Planner .param format); `#` starts a comment."""
    out = {}
    for line in Path(path).read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "," in line:
            k, v = line.split(",", 1)
            out[k.strip()] = float(v)
    return out


def write_param_file(path: Path, params: dict[str, float], header: str) -> None:
    lines = [f"# {header}"] + [f"{k},{params[k]:.7g}" for k in sorted(params)]
    Path(path).write_text("\n".join(lines) + "\n")


def restorable(name: str) -> bool:
    return not name.startswith(SKIP_PREFIXES) and not any(p in name for p in SKIP_PARTS)


def changes(current: dict[str, float], wanted: dict[str, float]) -> tuple[dict[str, float], list[str]]:
    """What must be written to turn `current` into `wanted`, and names the board doesn't have (yet).

    Some names only appear after a reboot once their feature is switched on (BATT_* after
    BATT_MONITOR), so restore() runs this twice with a reboot in between.
    """
    todo, unknown = {}, []
    for k, v in wanted.items():
        if not restorable(k):
            continue
        if k not in current:
            unknown.append(k)
        elif abs(current[k] - v) > 1e-5 * max(1.0, abs(v)):
            todo[k] = v
    return todo, unknown


class Link:
    def __init__(self, port: str, baud: int):
        from pymavlink import mavutil

        self.mavutil = mavutil
        self.port, self.baud = port, baud
        self.connect()

    def connect(self, timeout: float = 30) -> None:
        end = time.time() + timeout
        while True:
            try:
                self.m = self.mavutil.mavlink_connection(self.port, baud=self.baud)
                if self.m.wait_heartbeat(timeout=10):
                    return
            except OSError:
                pass  # port busy (Mission Planner) or gone while the board reboots
            if time.time() > end:
                sys.exit(f"no Pixhawk heartbeat on {self.port}: is Mission Planner still connected?")
            time.sleep(2)

    def armed(self) -> bool:
        hb = self.m.recv_match(type="HEARTBEAT", blocking=True, timeout=3)
        return bool(hb and hb.base_mode & self.mavutil.mavlink.MAV_MODE_FLAG_SAFETY_ARMED)

    def fetch_all(self) -> dict[str, float]:
        self.m.mav.param_request_list_send(self.m.target_system, self.m.target_component)
        params, total, last = {}, None, time.time()
        while time.time() - last < 5:
            msg = self.m.recv_match(type="PARAM_VALUE", blocking=True, timeout=1)
            if msg:
                params[msg.param_id] = msg.param_value
                total, last = msg.param_count, time.time()
            if total and len(params) >= total:
                break
        if not total or len(params) < total:  # radios drop packets: ask for the missing ones by index
            for _ in range(3):
                for i in range(total or 0):
                    self.m.mav.param_request_read_send(self.m.target_system, self.m.target_component, b"", i)
                    msg = self.m.recv_match(type="PARAM_VALUE", blocking=True, timeout=0.5)
                    if msg:
                        params[msg.param_id] = msg.param_value
                if total and len(params) >= total:
                    break
        if not total or len(params) < total:
            sys.exit(f"only got {len(params)} of {total} parameters; try again (USB is more reliable)")
        return params

    def set(self, name: str, value: float) -> bool:
        for _ in range(3):
            self.m.mav.param_set_send(
                self.m.target_system, self.m.target_component, name.encode(), value,
                self.mavutil.mavlink.MAV_PARAM_TYPE_REAL32,
            )  # fmt: skip
            end = time.time() + 1.5
            while time.time() < end:
                msg = self.m.recv_match(type="PARAM_VALUE", blocking=True, timeout=0.5)
                if msg and msg.param_id == name:
                    return abs(msg.param_value - value) <= 1e-3 * max(1.0, abs(value))
        return False

    def reboot(self) -> None:
        self.m.mav.command_long_send(
            self.m.target_system, self.m.target_component,
            self.mavutil.mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN, 0, 1, 0, 0, 0, 0, 0, 0,
        )  # fmt: skip
        try:
            self.m.close()
        except OSError:
            pass
        time.sleep(8)
        self.connect(timeout=60)


def log_name(entry_id: int, time_utc: int) -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime(time_utc)) if time_utc else "notime"
    return f"log{entry_id:03d}_{stamp}.bin"


def download_logs(link: Link, folder: Path = LOGS_DIR) -> list[Path]:
    """Every DataFlash log on the Pixhawk's SD card that isn't in `folder` yet."""
    m, mav = link.m, link.m.mav
    folder.mkdir(parents=True, exist_ok=True)
    mav.log_request_list_send(m.target_system, m.target_component, 0, 0xFFFF)
    entries, total, last = {}, None, time.time()
    while time.time() - last < 3 and (total is None or len(entries) < total):
        e = m.recv_match(type="LOG_ENTRY", blocking=True, timeout=1)
        if e:
            total, last = e.num_logs, time.time()
            if e.size:
                entries[e.id] = e
    saved = []
    for e in sorted(entries.values(), key=lambda x: x.id):
        out = folder / log_name(e.id, e.time_utc)
        if out.exists() and out.stat().st_size == e.size:
            continue
        data, t0 = bytearray(e.size), time.time()
        have: set[int] = set()  # offsets of the 90-byte chunks received so far
        need = list(range(0, e.size, 90))
        stalls = 0
        while stalls < 5:
            missing = [o for o in need if o not in have]
            if not missing:
                break
            # ask only for the first gap, so data after a lost packet isn't fetched twice
            start = missing[0]
            end = next((o for o in need if o > start and o in have), e.size)
            mav.log_request_data_send(m.target_system, m.target_component, e.id, start, end - start)
            before = len(have)
            while (d := m.recv_match(type="LOG_DATA", blocking=True, timeout=1)) is not None and d.id == e.id:
                if d.count:
                    data[d.ofs : d.ofs + d.count] = bytes(d.data[: d.count])
                    have.add(d.ofs)
                if d.ofs + d.count >= end:
                    break
            stalls = 0 if len(have) > before else stalls + 1
        got = sum(min(90, e.size - o) for o in have)
        if got < e.size:
            print(f"log {e.id}: stopped at {got}/{e.size} bytes, skipped (try again over USB)")
            continue
        out.write_bytes(bytes(data))
        saved.append(out)
        print(f"log {e.id}: {e.size / 1e6:.1f} MB in {time.time() - t0:.0f} s -> {out}")
    mav.log_request_end_send(m.target_system, m.target_component)
    print(f"{len(entries)} log(s) on the SD card, {len(saved)} new, kept in {folder}")
    return saved


def backup(link: Link, out: Path | None) -> Path:
    params = link.fetch_all()
    stamp = time.strftime("%Y%m%d_%H%M")
    out = out or BASELINE / f"pixhawk_backup_{stamp}.param"
    write_param_file(out, params, f"Full Pixhawk backup ({len(params)} parameters, {stamp}), calibrations included")
    print(f"saved {len(params)} parameters to {out}")
    return out


def restore(link: Link, path: Path) -> None:
    if link.armed():
        sys.exit("the drone is armed: disarm before restoring")
    wanted = read_param_file(path)
    before = backup(link, BASELINE / f"pixhawk_before_restore_{time.strftime('%Y%m%d_%H%M')}.param")
    print(f"(the board's previous settings are in {before})")
    for attempt in (1, 2):
        todo, unknown = changes(link.fetch_all() if attempt == 2 else read_param_file(before), wanted)
        failed = [k for k, v in todo.items() if not link.set(k, v)]
        wrote = len(todo) - len(failed)
        print(f"pass {attempt}: wrote {wrote}, failed {failed or 'none'}, not on the board yet {len(unknown)}")
        link.reboot()
        if not unknown and not failed:
            break
    todo, unknown = changes(link.fetch_all(), wanted)
    if todo or unknown:
        print(f"still different after restore: {sorted(todo)[:20]} missing: {unknown[:20]}")
    else:
        print("restore complete: the board matches the file")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=("backup", "restore", "logs"))
    ap.add_argument("file", nargs="?", type=Path, help="restore: the .param file; backup: where to save")
    ap.add_argument("--port", default="COM7", help="serial port (USB: ArduPilot COMx; radio: its COMx)")
    ap.add_argument("--baud", type=int, default=115200, help="115200 for USB, 57600 for the telemetry radio")
    ap.add_argument("--logs", action="store_true", help="backup: also download the flight logs")
    ap.add_argument("--logs-dir", type=Path, default=LOGS_DIR, help="where flight logs go (env LMS_DRONE_LOGS)")
    args = ap.parse_args()
    link = Link(args.port, args.baud)
    if args.action == "backup":
        backup(link, args.file)
        if args.logs:
            download_logs(link, args.logs_dir)
    elif args.action == "logs":
        download_logs(link, args.logs_dir)
    else:
        if not args.file:
            ap.error("restore needs the .param file")
        restore(link, args.file)


if __name__ == "__main__":
    main()
