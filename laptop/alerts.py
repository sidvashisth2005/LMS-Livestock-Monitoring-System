"""Looks at the saved readings twice a minute and opens or closes alerts.

Each rule below answers one question about one animal or station. It returns
  None               no problem, or not enough readings to say
  (level, message)   a problem; level is "info", "warning" or "critical"

Two ideas keep false alarms away:
  1. We use the MEDIAN (middle value) of 20 minutes, so one wild reading changes nothing.
  2. An open alert closes a little BELOW the limit, so a value going 39.4, 39.5, 39.4 doesn't ring again and again.
"""

import os
import statistics
import time

import database
import httpx

MINUTE, HOUR, DAY = 60, 3600, 86400

# Limits for adult cattle. Normal: heart 48-84 beats a minute, temperature 38.0-39.3 C.
FEVER = 39.5
HIGH_FEVER = 40.0
FAST_HEART = 92
LOW_MOVEMENT = 0.6  # 60 % of what is usual for this animal
HIGH_MOVEMENT = 1.7
HEAT_LEVELS = [(89, "critical"), (79, "warning"), (72, "info")]  # THI, see below
PRESSURE_DROP = 3  # hPa in 3 hours: bad weather is coming
LEVELS = ["info", "warning", "critical"]


def heat_index(temp, humidity):
    """THI (temperature-humidity index): how hot the air FEELS to cattle. 72 and above is stress."""
    if temp is None or humidity is None:
        return None
    fahrenheit = 1.8 * temp + 32
    return round(fahrenheit - (0.55 - 0.0055 * humidity) * (fahrenheit - 58), 1)


def steady_value(column, animal, now, minutes=20):
    """The median of the last minutes, or None if the readings cover too little of that time."""
    rows = database.values("belt", column, animal, now - minutes * MINUTE)
    if len(rows) < 3 or rows[-1][0] - rows[0][0] < 0.6 * minutes * MINUTE:
        return None
    return statistics.median(value for _, value in rows)


def usual_movement(animal, now, hours):
    """What this animal did in the same hours of the last 3 days. Needs at least 2 of them."""
    days = [database.average_movement(animal, now - hours * HOUR - day * DAY, hours) for day in (1, 2, 3)]
    days = [value for value in days if value is not None]
    return sum(days) / len(days) if len(days) >= 2 else None


# ---------------------------------------------------------------- the rules for an animal
def fever(animal, now, is_open):
    temp = steady_value("body_temp", animal, now)
    if temp is None or temp < (FEVER - 0.3 if is_open else FEVER):
        return None
    return ("critical" if temp >= HIGH_FEVER else "warning"), f"Fever: {temp:.1f} °C for 20 minutes"


def fast_heart(animal, now, is_open):
    rate = steady_value("heart_rate", animal, now)
    if rate is None or rate < (FAST_HEART - 5 if is_open else FAST_HEART):
        return None
    return "warning", f"Fast heart: {rate:.0f} beats a minute for 20 minutes"


def low_movement(animal, now, is_open):
    recent, usual = database.average_movement(animal, now - 6 * HOUR, 6), usual_movement(animal, now, 6)
    if recent is None or not usual or recent / usual > LOW_MOVEMENT + (0.15 if is_open else 0):
        return None
    return "warning", f"Moves only {recent / usual:.0%} of its usual in 6 hours. Lame or ill?"


def high_movement(animal, now, is_open):
    recent, usual = database.average_movement(animal, now - 2 * HOUR, 2), usual_movement(animal, now, 2)
    if recent is None or not usual or recent / usual < HIGH_MOVEMENT - (0.3 if is_open else 0):
        return None
    if recent - usual < 0.025 and not is_open:  # at night a tiny movement is already "double"
        return None
    return "info", f"Moves {recent / usual:.1f} times its usual in 2 hours. Maybe in heat (ready to breed)"


# ---------------------------------------------------------------- the rules for a barn station
def heat_stress(station, now, is_open):
    reading = next(row for row in database.newest("barn") if row["station"] == station)
    index = heat_index(reading["temp"], reading["humidity"])
    if index is None:
        return None
    for limit, level in HEAT_LEVELS:
        if index >= limit:
            return level, f"Heat stress: THI {index}. Give shade, water and air"
    return ("info", f"Heat stress: THI {index}") if is_open and index >= 70 else None


def bad_weather(station, now, is_open):
    rows = database.values("barn", "pressure", station, now - 3 * HOUR)
    if len(rows) < 2 or rows[-1][0] - rows[0][0] < 2.5 * HOUR:
        return None
    drop = rows[0][1] - rows[-1][1]
    if drop < (PRESSURE_DROP / 2 if is_open else PRESSURE_DROP):
        return None
    return "warning", f"Air pressure fell {drop:.1f} hPa in 3 hours. A storm may come"


ANIMAL_RULES = [fever, fast_heart, low_movement, high_movement]
BARN_RULES = [heat_stress, bad_weather]


# ---------------------------------------------------------------- running the rules
def update(who, kind, problem, now):
    """Open, raise or close the alert `kind` of `who`, so it matches what the rule said."""
    alert = database.open_alert(who, kind)
    if problem is None:
        if alert:
            database.close_alert(alert["id"], now)
        return
    level, message = problem
    if alert is None:
        database.add_alert(now, who, kind, level, message)
    elif LEVELS.index(level) > LEVELS.index(alert["level"]):
        database.raise_alert_level(alert["id"], level, message)
    else:
        return  # already known
    if level != "info":
        send_telegram(f"{level.upper()} {who}: {message}")


def check_all(now=None):
    now = now or time.time()
    for table, rules, name, limit in (
        ("belt", ANIMAL_RULES, "animal", 10 * MINUTE),
        ("barn", BARN_RULES, "station", 15 * MINUTE),
    ):
        for reading in database.newest(table):
            who = reading[name]
            silent = now - reading["time"]
            offline = ("warning", f"No readings for {silent / MINUTE:.0f} minutes") if silent > limit else None
            update(who, "offline", offline, now)
            if offline:
                continue  # old readings say nothing about now
            for rule in rules:
                is_open = database.open_alert(who, rule.__name__) is not None
                update(who, rule.__name__, rule(who, now, is_open), now)


def send_telegram(text):
    """Optional: a message on your phone. Works once both TELEGRAM lines in .env are filled in."""
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    try:
        httpx.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": chat, "text": text}, timeout=10)
    except httpx.HTTPError as error:
        print("Telegram message not sent:", type(error).__name__)  # never print the token


def run_forever():
    while True:
        try:
            check_all()
        except Exception as error:
            print("alert check failed:", repr(error))
        time.sleep(30)
