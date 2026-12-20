"""The laptop's web server: the middle of the whole system.

    belt, barn  --readings-->  this server  --saves-->  lms.db
    browser     <--dashboard-->  this server  <--commands, video-->  rover

Start it with:  python laptop/server.py      then open http://localhost:8000

An "address" like /api/belt is a function below with @app.get (asking for something) or @app.post
(sending something). FastAPI calls the function and turns what it returns into JSON.
"""

import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import alerts
import database
import disease
import httpx
import uvicorn
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

HERE = Path(__file__).parent
load_dotenv(HERE.parent / ".env")
DEVICE_KEY = os.environ.get("DEVICE_KEY", "")  # the belt, barn and rover know this one
PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")  # people know this one
ROVER_URL = os.environ.get("ROVER_URL", "").rstrip("/")


@asynccontextmanager
async def start(app):
    """Runs once when the server starts."""
    database.open_file(os.environ.get("LMS_DB") or HERE / "lms.db")
    threading.Thread(target=alerts.run_forever, daemon=True).start()
    yield


app = FastAPI(title="LMS", lifespan=start)


# ---------------------------------------------------------------- who may come in
def device_only(x_lms_key: str = Header("")):
    if not DEVICE_KEY or not secrets.compare_digest(x_lms_key.encode(), DEVICE_KEY.encode()):
        raise HTTPException(401, "wrong device key")


def person_only(login: HTTPBasicCredentials = Depends(HTTPBasic())):
    """The browser itself asks for name and password. The name can be anything."""
    if not PASSWORD or not secrets.compare_digest(login.password.encode(), PASSWORD.encode()):
        raise HTTPException(401, "wrong password", headers={"WWW-Authenticate": "Basic"})


DEVICE, PERSON = [Depends(device_only)], [Depends(person_only)]


# ---------------------------------------------------------------- readings coming in
class Readings(BaseModel):
    """{"id": "C001", "readings": [{"age_s": 0, "heart_rate": 72, ...}, ...]}

    A belt has no clock, so it says how many seconds AGO each reading was taken (age_s)."""

    id: str
    readings: list[dict]


# (lowest, highest) value that can be real; anything else is a sensor fault
POSSIBLE = {
    "heart_rate": (20, 250), "oxygen": (50, 100), "body_temp": (25, 45), "movement": (0, 20), "steps": (0, 10000),
    "air_temp": (-40, 70), "temp": (-40, 70), "humidity": (0, 100), "pressure": (800, 1100),
}  # fmt: skip


def clean(reading):
    good = {}
    for name, (lowest, highest) in POSSIBLE.items():
        value = reading.get(name)
        if isinstance(value, (int, float)) and lowest <= value <= highest:
            good[name] = value
    return good


def when(reading):
    age = reading.get("age_s")
    return time.time() - (max(0, age) if isinstance(age, (int, float)) else 0)


@app.post("/api/belt", dependencies=DEVICE)
def belt_readings(message: Readings):
    for reading in message.readings:
        database.save_belt(when(reading), message.id, clean(reading))
    return {"saved": len(message.readings)}


@app.post("/api/barn", dependencies=DEVICE)
def barn_readings(message: Readings):
    for reading in message.readings:
        database.save_barn(when(reading), message.id, clean(reading))
    return {"saved": len(message.readings)}


# ---------------------------------------------------------------- data for the dashboard
@app.get("/api/animals", dependencies=PERSON)
def animals():
    return database.newest("belt")


@app.get("/api/barns", dependencies=PERSON)
def barns():
    rows = database.newest("barn")
    for row in rows:
        row["heat_index"] = alerts.heat_index(row["temp"], row["humidity"])
    return rows


@app.get("/api/history/{table}/{who}", dependencies=PERSON)
def history(table: str, who: str, hours: int = 24):
    if table not in ("belt", "barn"):
        raise HTTPException(404, "belt or barn")
    hours = max(1, min(hours, 24 * 14))
    return database.history(table, who, time.time() - hours * 3600, step=hours * 3600 // 240)


@app.get("/api/alerts", dependencies=PERSON)
def get_alerts():
    return database.all_alerts()


@app.post("/api/alerts/{alert_id}/seen", dependencies=PERSON)
def alert_seen(alert_id: int):
    database.mark_seen(alert_id)
    return {"ok": True}


# ---------------------------------------------------------------- disease checker
class Signs(BaseModel):
    species: str
    signs: list[str]


@app.get("/api/disease/{species}", dependencies=PERSON)
def disease_signs(species: str):
    return {"groups": disease.DATA["groups"], "signs": disease.signs_of(species)}


@app.post("/api/disease", dependencies=PERSON)
def disease_check(body: Signs):
    return disease.check(body.species, body.signs)


# ---------------------------------------------------------------- rover: pass everything on to it
def ask_rover(method, path, body=None):
    if not ROVER_URL:
        raise HTTPException(503, "ROVER_URL is empty in .env")
    try:
        answer = httpx.request(method, ROVER_URL + path, json=body, headers={"X-LMS-Key": DEVICE_KEY}, timeout=3)
    except httpx.HTTPError:
        raise HTTPException(503, "the rover does not answer") from None
    if answer.status_code == 401:
        raise HTTPException(502, "the rover has another DEVICE_KEY in its .env")
    if answer.status_code >= 400:
        raise HTTPException(502, "the rover refused: " + answer.text[:200])
    return answer.json()


@app.get("/api/rover/status", dependencies=PERSON)
def rover_status():
    return ask_rover("GET", "/status")


@app.post("/api/rover/{command}", dependencies=PERSON)
def rover_command(command: str, body: dict):
    if command not in ("drive", "mode", "power-off"):
        raise HTTPException(404, "unknown command")
    return ask_rover("POST", "/" + command, body)


@app.get("/api/rover/video", dependencies=PERSON)
def rover_video():
    def pictures():
        try:
            with httpx.stream("GET", ROVER_URL + "/video", headers={"X-LMS-Key": DEVICE_KEY}, timeout=5) as answer:
                yield from answer.iter_raw()
        except httpx.HTTPError:
            return  # rover gone: the page asks again

    return StreamingResponse(pictures(), media_type="multipart/x-mixed-replace; boundary=frame")


# ---------------------------------------------------------------- the dashboard page itself
@app.get("/", dependencies=PERSON)
def page():
    return FileResponse(HERE / "index.html")


@app.get("/style.css")
def style():
    return FileResponse(HERE / "style.css")


@app.get("/dashboard.js")
def script():
    return FileResponse(HERE / "dashboard.js")


if __name__ == "__main__":
    if not DEVICE_KEY or not PASSWORD:
        raise SystemExit("No settings yet. Copy .env.example to .env and fill in DEVICE_KEY and DASHBOARD_PASSWORD.")
    if "change-me" in (DEVICE_KEY, PASSWORD):
        print("NOTE: .env still says change-me. Fine for a try-out, not on a shared Wi-Fi.")
    print("Dashboard: http://localhost:8000")
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")
