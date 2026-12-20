"""The window START_LMS.bat leaves open: opens the dashboard in Edge, then looks for every device each second.

    .venv/Scripts/python infra/live.py

A device is ALIVE while its messages reach the MQTT broker; the backend puts those on the dashboard by itself.
A Pi that is switched on but sends nothing gets its LMS program started over SSH, once per power-on of the Pi.
A Pi has no clock battery: on a hotspot without internet its time is wrong, so it gets the laptop's time.
Closing this window does not stop the backend (infra/stop_all.ps1 does).
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import paho.mqtt.client as mqtt  # noqa: E402

from backend.config import settings  # noqa: E402
from infra.find_pi import SSH  # noqa: E402

URL = "http://localhost:8000"
PARTS = {"collar": "Belt", "rover": "Rover"}
SENDS = ("vitals", "event", "status", "detections")  # device -> laptop, not the other way
SILENT_S = 15  # every device sends at least every 5 s
START_PI = {
    "rover": "sudo -n systemctl start lms-rover",
}
# only forwards: the programs on the Pi wait for "the next time", so a jump back would pause them
SET_CLOCK = "[ $(({now} - $(date +%s))) -le 5 ] || { sudo -n date -s @{now} >/dev/null && echo changed; }"
heard: dict[tuple[str, str], float] = {}  # (part, id) -> when its last message came
pi_on: dict[str, bool] = {}  # role -> does the Pi answer on the network


def backend_ok() -> bool:
    try:
        with urllib.request.urlopen(URL + "/api/health", timeout=3) as r:
            return json.load(r).get("database") == "ok"
    except (OSError, ValueError, AttributeError):
        return False


def on_message(_client, _userdata, msg) -> None:
    p = msg.topic.split("/")
    if not msg.retain and len(p) == 4 and p[1] in PARTS and p[3] in SENDS:
        heard[(p[1], p[2])] = time.monotonic()


def alive(part: str) -> bool:
    return any(k[0] == part and time.monotonic() - t < SILENT_S for k, t in list(heard.items()))


def on_pi(login: str, command: str) -> subprocess.CompletedProcess | None:
    """Run a command on a Pi. None when SSH itself failed, e.g. it is still booting: try again."""
    try:
        r = subprocess.run([*SSH, login, command], capture_output=True, text=True, timeout=40, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None
    return None if r.returncode == 255 else r


def watch_pi(role: str) -> None:
    """Every second: is this Pi on? On but silent for a while: start its program."""
    started, clocked, on_since = None, None, None  # boot id of the Pi we already did this for
    while True:
        time.sleep(1)
        try:
            pis = json.loads((ROOT / "logs" / "pi_state.json").read_text(encoding="utf-8"))  # from pi_watch.py
            user, pi = next((u, p) for u, p in pis.items() if p["role"] == role)
            socket.create_connection((pi["addr"], 22), timeout=1).close()
        except (OSError, ValueError, KeyError, StopIteration):
            pi_on[role], on_since = False, None
            continue
        pi_on[role] = True
        on_since = on_since or time.monotonic()
        if clocked != pi["boot"]:
            r = on_pi(f"{user}@{pi['addr']}", SET_CLOCK.replace("{now}", str(int(time.time()))))
            if r is None:
                continue
            clocked = pi["boot"]
            if r.returncode:
                say(f"{PARTS[role]}: could not set its clock: {r.stderr.strip()[:150]}")
            elif "changed" in r.stdout:
                say(f"{PARTS[role]}: its clock was behind, set to the laptop's time")
        if alive(role) or started == pi["boot"] or time.monotonic() - on_since < SILENT_S:
            continue
        say(f"{PARTS[role]}: the Pi is on but silent, starting its program")
        r = on_pi(f"{user}@{pi['addr']}", START_PI[role])
        if r is None:
            continue
        started = pi["boot"]
        if r.returncode:
            say(f"{PARTS[role]}: could not start it: {r.stderr.strip()[:150]}")


def say(text: str) -> None:
    print(f"\r{time.strftime('%H:%M:%S')}  {text}".ljust(110), flush=True)


def state(part: str) -> str:
    if alive(part):
        return "ALIVE"
    return "Pi on, no data" if pi_on.get(part) else "searching"


def main() -> None:
    print("Waiting for the backend ...", flush=True)
    began = time.monotonic()
    while not backend_ok():
        if time.monotonic() - began > 120:
            sys.exit("The backend did not come up in 2 minutes. Look in logs\\api.log and logs\\servicewatch.log.")
        time.sleep(1)
    say(f"Backend ready, opening {URL} in Edge")
    os.system(f'start "" msedge {URL}')

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.username_pw_set(settings.mqtt_user, settings.mqtt_password)
    client.on_connect = lambda c, *_: c.subscribe("lms/#")
    client.on_message = on_message
    client.reconnect_delay_set(1, 1)
    client.connect_async("127.0.0.1", settings.mqtt_port)
    client.loop_start()
    for role in START_PI:
        threading.Thread(target=watch_pi, args=(role,), daemon=True).start()

    print("Looking for the belt and the rover every second. Closing this window does not stop LMS.\n")
    up: set[tuple[str, str]] = set()
    while True:
        now = time.monotonic()
        current = {k for k, t in list(heard.items()) if now - t < SILENT_S}
        for part, name in sorted(current - up):
            say(f"{PARTS[part]} {name} came alive: it is on the dashboard")
        for part, name in sorted(up - current):
            say(f"{PARTS[part]} {name} went silent, looking for it again")
        up = current
        line = "   ".join(f"{label}: {state(part)}" for part, label in PARTS.items())
        broker = "" if client.is_connected() else "   (MQTT broker down, restarting by itself)"
        print(f"\r{time.strftime('%H:%M:%S')}  {line}{broker}".ljust(110), end="", flush=True)
        time.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
