"""Saves everything in one file, lms.db (SQLite, which comes with Python).

Three tables:
  belt    one row per reading from an animal's belt
  barn    one row per reading from the barn station
  alerts  one row per problem; closed_at stays empty while the problem is still there

Times are "Unix time": seconds since 1 January 1970. That makes "the last hour" easy: now - 3600.
A value is empty (NULL in SQL, None in Python) when a sensor had no reading. We never make one up.
"""

import sqlite3
import threading

TABLES = """
CREATE TABLE IF NOT EXISTS belt (
    time REAL, animal TEXT, heart_rate REAL, oxygen REAL, body_temp REAL,
    movement REAL, steps INTEGER, air_temp REAL, humidity REAL);
CREATE INDEX IF NOT EXISTS belt_index ON belt (animal, time);

CREATE TABLE IF NOT EXISTS barn (
    time REAL, station TEXT, temp REAL, humidity REAL, pressure REAL);
CREATE INDEX IF NOT EXISTS barn_index ON barn (station, time);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY, time REAL, who TEXT, kind TEXT,
    level TEXT, message TEXT, seen INTEGER DEFAULT 0, closed_at REAL);
"""

BELT_COLUMNS = ("heart_rate", "oxygen", "body_temp", "movement", "steps", "air_temp", "humidity")
BARN_COLUMNS = ("temp", "humidity", "pressure")

connection = None
lock = threading.Lock()  # several requests can arrive together; only one may use the file at a time


def open_file(path):
    global connection
    connection = sqlite3.connect(path, check_same_thread=False)
    connection.row_factory = sqlite3.Row  # rows behave like dictionaries
    connection.execute("PRAGMA journal_mode = WAL")  # these two lines make saving about 100 times faster
    connection.execute("PRAGMA synchronous = NORMAL")
    connection.executescript(TABLES)


def run(sql, values=()):
    """Run one SQL command and return the rows as a list of dictionaries."""
    with lock, connection:
        return [dict(row) for row in connection.execute(sql, values).fetchall()]


# ---------------------------------------------------------------- saving
def save_belt(time, animal, reading):
    values = [reading.get(column) for column in BELT_COLUMNS]
    run(f"INSERT INTO belt (time, animal, {', '.join(BELT_COLUMNS)}) VALUES (?,?,?,?,?,?,?,?,?)", [time, animal, *values])


def save_barn(time, station, reading):
    values = [reading.get(column) for column in BARN_COLUMNS]
    run(f"INSERT INTO barn (time, station, {', '.join(BARN_COLUMNS)}) VALUES (?,?,?,?,?)", [time, station, *values])


# ---------------------------------------------------------------- reading
def newest(table):
    """The newest reading of every animal (table "belt") or station (table "barn")."""
    name = "animal" if table == "belt" else "station"
    return run(f"SELECT *, MAX(time) AS time FROM {table} GROUP BY {name} ORDER BY {name}")


def history(table, who, since, step):
    """Readings since a time, averaged over every `step` seconds so a chart gets a few hundred points."""
    name, columns = ("animal", BELT_COLUMNS) if table == "belt" else ("station", BARN_COLUMNS)
    averages = ", ".join(f"AVG({column}) AS {column}" for column in columns)
    return run(
        f"SELECT CAST(time / ? AS INTEGER) * ? AS time, {averages} FROM {table}"
        f" WHERE {name} = ? AND time >= ? GROUP BY 1 ORDER BY 1",
        [step, step, who, since],
    )


def values(table, column, who, since):
    """Every value of one column since a time, without the empty ones, as (time, value)."""
    name = "animal" if table == "belt" else "station"
    rows = run(
        f"SELECT time, {column} AS value FROM {table}"
        f" WHERE {name} = ? AND time >= ? AND {column} IS NOT NULL ORDER BY time",
        [who, since],
    )
    return [(row["time"], row["value"]) for row in rows]


def average_movement(animal, start, hours):
    """Average movement in the `hours` after `start`, or None if an hour of it is missing."""
    rows = run(
        "SELECT AVG(movement) AS value FROM belt WHERE animal = ? AND time >= ? AND time < ?"
        " AND movement IS NOT NULL GROUP BY CAST((time - ?) / 3600 AS INTEGER)",
        [animal, start, start + hours * 3600, start],
    )
    return sum(row["value"] for row in rows) / hours if len(rows) == hours else None


# ---------------------------------------------------------------- alerts
def open_alert(who, kind):
    rows = run("SELECT * FROM alerts WHERE who = ? AND kind = ? AND closed_at IS NULL", [who, kind])
    return rows[0] if rows else None


def add_alert(time, who, kind, level, message):
    run("INSERT INTO alerts (time, who, kind, level, message) VALUES (?,?,?,?,?)", [time, who, kind, level, message])


def raise_alert_level(alert_id, level, message):
    run("UPDATE alerts SET level = ?, message = ?, seen = 0 WHERE id = ?", [level, message, alert_id])


def close_alert(alert_id, time):
    run("UPDATE alerts SET closed_at = ? WHERE id = ?", [time, alert_id])


def mark_seen(alert_id):
    run("UPDATE alerts SET seen = 1 WHERE id = ?", [alert_id])


def all_alerts():
    """Open ones first, then the newest."""
    return run("SELECT * FROM alerts ORDER BY closed_at IS NOT NULL, time DESC LIMIT 200")
