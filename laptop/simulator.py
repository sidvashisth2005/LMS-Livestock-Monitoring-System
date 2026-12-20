"""Ten pretend cows and a pretend barn, to show the system without hardware.

Start the server first, then in a second window:  python laptop/simulator.py

It sends readings exactly the way a real belt does. First come 3 days of history, then one reading
every 10 seconds. Three cows are not well, so the alerts have something to find:
    SIM02 has a fever    SIM05 is lame and moves little    SIM08 is in heat and moves a lot
All names start with SIM, so nobody takes these numbers for a real animal's.
"""

import math
import os
import random
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
SERVER = "http://localhost:8000"
KEY = {"X-LMS-Key": os.environ.get("DEVICE_KEY", "")}
LOGIN = ("simulator", os.environ.get("DASHBOARD_PASSWORD", ""))
HOUR, DAY = 3600, 86400
COWS = [f"SIM{number:02d}" for number in range(1, 11)]
STARTED = time.time()


def busy(moment):
    """How active cows are at this time of day: most around the two feedings, 6:00 and 17:00."""
    clock = time.localtime(moment)
    hour = clock.tm_hour + clock.tm_min / 60
    return 0.3 + math.exp(-((hour - 6) ** 2) / 3) + math.exp(-((hour - 17) ** 2) / 4)


def cow_reading(cow, moment):
    number = int(cow[3:])
    movement = 0.06 * busy(moment)
    temp, heart = 38.4 + 0.03 * number, 58 + 2 * number
    if cow == "SIM02" and moment > STARTED - 3 * HOUR:
        temp, heart, movement = temp + 1.7, heart + 25, movement * 0.7
    if cow == "SIM05" and moment > STARTED - 10 * HOUR:
        movement *= 0.4
    if cow == "SIM08" and moment > STARTED - 4 * HOUR:
        movement = movement * 2.2 + 0.04
    return {
        "heart_rate": round(random.gauss(heart, 2)),
        "oxygen": round(min(100, random.gauss(97, 0.7))),
        "body_temp": round(random.gauss(temp, 0.05), 1),
        "movement": round(max(0, random.gauss(movement, 0.004)), 4),
        "steps": round(movement * 60),
    }


def barn_reading(moment):
    clock = time.localtime(moment)
    warm = math.sin(2 * math.pi * (clock.tm_hour + clock.tm_min / 60 - 9) / 24)  # coolest 3:00, warmest 15:00
    return {
        "temp": round(27 + 6 * warm + random.gauss(0, 0.2), 1),
        "humidity": round(60 - 12 * warm + random.gauss(0, 1), 1),
        "pressure": round(1008 + math.sin(moment / DAY) + random.gauss(0, 0.1), 1),
    }


def send(kind, name, readings):
    httpx.post(f"{SERVER}/api/{kind}", headers=KEY, json={"id": name, "readings": readings}, timeout=60).raise_for_status()


def send_history():
    """One reading for every 5 minutes of the last 3 days (or since the last time this ran)."""
    animals = httpx.get(f"{SERVER}/api/animals", auth=LOGIN, timeout=10).raise_for_status().json()
    last = max((animal["time"] for animal in animals if animal["animal"] in COWS), default=0)
    start = max(STARTED - 3 * DAY - 6 * HOUR, last)
    moments = []
    moment = STARTED
    while moment > start:  # newest first, or the server would think for a moment that they went silent
        moments.append(moment)
        moment -= 300
    for cow in COWS:
        send("belt", cow, [{"age_s": time.time() - m, **cow_reading(cow, m)} for m in moments])
    send("barn", "SIM-barn", [{"age_s": time.time() - m, **barn_reading(m)} for m in moments])
    print(f"sent {len(moments)} old readings for each of {len(COWS)} cows")


if __name__ == "__main__":
    send_history()
    print("sending live readings every 10 seconds; Ctrl+C stops")
    while True:
        try:
            for cow in COWS:
                send("belt", cow, [cow_reading(cow, time.time())])
            send("barn", "SIM-barn", [barn_reading(time.time())])
        except httpx.HTTPError as error:
            print("server not reached, trying again:", type(error).__name__)
        time.sleep(10)
