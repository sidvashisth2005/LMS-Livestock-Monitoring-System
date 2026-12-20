"""Barn station: a Raspberry Pi with a Sense HAT (a board with sensors and 64 small lights).

    python barn/barn.py

Every 30 seconds it measures the air, runs the temperature and humidity over the lights and sends
them to the laptop. The colour says how hot the air feels to cattle: green, yellow, orange, red.

While the laptop can't be reached the readings wait in a list and go out later, with their age.
"""

import os
import socket
import time
from collections import deque
from pathlib import Path

import requests
from dotenv import load_dotenv

EVERY_S = 30
STATION = "barn1"
GREEN, YELLOW, ORANGE, RED = (0, 160, 0), (200, 160, 0), (230, 80, 0), (220, 0, 0)


def air_temperature(sensor, processor):
    """The board sits right above the Pi's warm processor, so it reads too high.

    The usual correction: take away part of the difference between the two. The 1.5 is a typical
    value. To improve it, compare with a real thermometer."""
    return sensor - (processor - sensor) / 1.5


def heat_colour(temp, humidity):
    """THI, the temperature-humidity index. laptop/alerts.py uses the same formula and limits."""
    fahrenheit = 1.8 * temp + 32
    index = fahrenheit - (0.55 - 0.0055 * humidity) * (fahrenheit - 58)
    if index < 72:
        return GREEN
    if index < 79:
        return YELLOW
    return ORANGE if index < 89 else RED


def measure(sense):
    processor = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
    humidity, pressure = sense.get_humidity(), sense.get_pressure()
    if not humidity:
        raise OSError("the Sense HAT gives no reading")
    return {
        "temp": round(air_temperature(sense.get_temperature_from_humidity(), processor), 1),
        "humidity": round(humidity, 1),
        "pressure": round(pressure, 1) if pressure else None,  # it says 0 until its first measurement is done
    }


def send(waiting, url, key):
    """Send the waiting readings, oldest first, 50 at a time. Each leaves the list only once it is saved."""
    while waiting:
        batch = list(waiting)[:50]
        readings = [{**reading, "age_s": time.monotonic() - taken} for taken, reading in batch]
        message = {"id": STATION, "readings": readings}
        requests.post(url + "/api/barn", json=message, headers={"X-LMS-Key": key}, timeout=5).raise_for_status()
        for _ in batch:
            waiting.popleft()


def my_address():
    """This Pi's Wi-Fi address, shown at the start so you can find it without a screen."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))  # sends nothing, only picks the network
            return s.getsockname()[0]
        except OSError:
            return "no Wi-Fi"


def main():
    from sense_hat import SenseHat  # only exists on the Pi

    load_dotenv(Path(__file__).parent.parent / ".env")
    url, key = os.environ["LAPTOP_URL"].rstrip("/"), os.environ["DEVICE_KEY"]
    sense = SenseHat()
    sense.low_light = True  # the lights are very bright
    sense.show_message(my_address(), text_colour=(0, 160, 255))
    waiting = deque(maxlen=2880)  # a day of readings; when it is full the oldest go

    while True:
        started = time.monotonic()
        try:
            reading = measure(sense)
            waiting.append((started, reading))
            text = f"{reading['temp']:.0f}C {reading['humidity']:.0f}%"
            colour = heat_colour(reading["temp"], reading["humidity"])
            sense.show_message(text, text_colour=colour)
            sense.clear(colour)  # all lights in that colour until the next reading
            send(waiting, url, key)
            print("sent", reading)
        except (OSError, requests.RequestException) as error:
            print(f"{len(waiting)} readings waiting:", repr(error))
        time.sleep(max(0, EVERY_S - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
