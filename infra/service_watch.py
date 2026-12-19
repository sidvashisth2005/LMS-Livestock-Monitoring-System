"""Start the WSL services again when one stops (database, Redis, MQTT broker). run_all.ps1 starts it.

Without this a WSL restart or a crashed broker left every device waiting until someone ran
run_all.ps1 again. A service that is only restarting (Ubuntu's automatic updates) gets DOWN_S to
come back by itself first.
"""

import socket
import subprocess
import time
from pathlib import Path

SERVICES = {"mosquitto": 1883, "redis": 6379, "postgresql": 5432}
EVERY_S = 5  # each look is one connection in mosquitto's log, so not every second while all is well
DOWN_S = 5
START = Path(__file__).resolve().parent / "start_services.ps1"


def down() -> list[str]:
    out = []
    for name, port in SERVICES.items():
        try:
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
        except OSError:
            out.append(name)
    return out


def main() -> None:
    since = None
    while True:
        missing = down()
        if not missing:
            if since is not None:
                print(f"{time.strftime('%H:%M:%S')} all services answer again", flush=True)
            since = None
            time.sleep(EVERY_S)
            continue
        if since is None:
            since = time.time()
            print(f"{time.strftime('%H:%M:%S')} not answering: {', '.join(missing)}", flush=True)
        if time.time() - since >= DOWN_S:
            print(f"{time.strftime('%H:%M:%S')} starting the services", flush=True)
            cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(START)]
            try:
                subprocess.run(cmd, timeout=120, stdin=subprocess.DEVNULL, check=False)
            except subprocess.TimeoutExpired:
                print("  that took over 2 min; trying again", flush=True)
            since = time.time()
        time.sleep(1)


if __name__ == "__main__":
    main()
