"""Proxy to the rover server on the Pi, so the dashboard only ever talks to this API
(one origin, one login) and the Pi is never exposed to the internet directly."""

import json
import logging
import os
import subprocess
import time

import httpx
from dotenv import dotenv_values
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from backend.api.auth import require_user
from backend.config import ROOT, settings
from backend.voice import understand

log = logging.getLogger("api.rover")

router = APIRouter(prefix="/api/rover", tags=["rover"], dependencies=[Depends(require_user)])
TIMEOUT = httpx.Timeout(3.0, read=5.0)


def _headers() -> dict:
    return {"X-Rover-Token": settings.rover_token} if settings.rover_token else {}


def _env_mtime() -> int | None:
    try:
        return (ROOT / ".env").stat().st_mtime_ns
    except OSError:
        return None


_env_seen = _env_mtime()
_new_url: str | None = None  # ROVER_URL from a .env that changed after this process started


def _rover_url() -> str:
    """infra/pi_watch.py rewrites ROVER_URL in .env when the rover's address changes (the hotspot
    hands out another network); follow it here so the Rover page needs no API restart."""
    global _env_seen, _new_url
    mtime = _env_mtime()
    if mtime is not None and mtime != _env_seen:
        url = dotenv_values(ROOT / ".env").get("ROVER_URL")
        if url:  # empty while the file is being rewritten: look again next time
            _env_seen, _new_url = mtime, url
    return _new_url or settings.rover_url


def _url(path: str) -> str:
    url = _rover_url()
    if not url:
        raise HTTPException(503, "ROVER_URL not configured")
    return url.rstrip("/") + path


_client: httpx.AsyncClient | None = None


def _shared_client() -> httpx.AsyncClient:
    """One client for all commands keeps the connection to the Pi open. A new client per
    request cost ~250 ms (SSL context + TCP setup), which made driving feel laggy. Idle connections go
    after 4 s: the rover's uvicorn drops them at 5 s, and a command sent at that moment (a Stop!) would be lost."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=TIMEOUT, limits=httpx.Limits(keepalive_expiry=4))
    return _client


async def _forward(method: str, path: str, json=None):
    try:
        r = await _shared_client().request(method, _url(path), json=json, headers=_headers())
    except httpx.HTTPError as e:
        raise HTTPException(503, f"rover unreachable: {type(e).__name__}") from e
    if r.status_code == 401:
        # the rover rejected our ROVER_TOKEN; don't pass 401 on, or the dashboard logs the user out
        raise HTTPException(502, "rover rejected ROVER_TOKEN (check .env on laptop and Pi)")
    if r.status_code >= 400:
        raise HTTPException(r.status_code, r.text[:300])
    return r.json()


@router.get("/status")
async def status():
    return await _forward("GET", "/status")


@router.post("/control")
async def control(request: Request):
    return await _forward("POST", "/control", await request.json())


@router.post("/mode")
async def mode(request: Request):
    return await _forward("POST", "/mode", await request.json())


@router.post("/target")
async def target(request: Request):
    return await _forward("POST", "/target", await request.json())


@router.post("/mission")
async def mission(request: Request):
    return await _forward("POST", "/mission", await request.json())


@router.post("/home")
async def home():
    return await _forward("POST", "/home")


@router.get("/map")
async def rover_map():
    return await _forward("GET", "/map")


@router.get("/events")
async def events():
    return await _forward("GET", "/events")


@router.get("/photos/{photo_id}.jpg")
async def photo(photo_id: int):
    try:
        r = await _shared_client().get(_url(f"/photos/{photo_id}.jpg"), headers=_headers())
    except httpx.HTTPError as e:
        raise HTTPException(503, f"rover unreachable: {type(e).__name__}") from e
    if r.status_code != 200:
        raise HTTPException(404, "that photo is gone")
    return Response(r.content, media_type="image/jpeg")


class VoiceIn(BaseModel):
    text: str = Field(max_length=300)


@router.post("/voice")
async def voice(body: VoiceIn):
    """A spoken sentence from the dashboard: understand it (backend/voice.py) and do it."""
    cmd = understand(body.text, settings.rover_belt)
    if cmd is None:
        raise HTTPException(422, f'"{body.text}" is not a command I know')
    await _forward("POST", cmd["path"], cmd["body"])
    if "then" in cmd:
        await _forward("POST", "/mode", cmd["then"])
    return {"ok": True, "say": cmd["say"]}


def _rover_boot() -> str | None:
    """Boot id of the rover heard last by infra/pi_watch.py, whatever its login name is."""
    try:
        pis = json.loads((ROOT / "logs" / "pi_state.json").read_text(encoding="utf-8")).values()
    except (OSError, ValueError):
        return None
    rovers = [p for p in pis if p.get("role") == "rover"]
    return max(rovers, key=lambda p: p.get("ts", 0)).get("boot") if rovers else None


@router.post("/shutdown")
async def shutdown() -> dict:
    """Dashboard "Stop rover & dashboard": power the rover off cleanly, then stop the dashboard
    (API + workers) on this laptop. infra/pi_watch.py keeps running and starts everything again
    when the rover is switched back on (its beacon arrives from a new boot)."""
    try:
        await _forward("POST", "/power-off")
        rover = "powering off"
    except HTTPException as e:
        rover = f"not reached ({e.detail})"
    boot = _rover_boot()
    (ROOT / "logs").mkdir(exist_ok=True)
    (ROOT / "logs" / "dashboard_sleep.json").write_text(
        json.dumps({"since": time.time(), "rover_boot": boot, "rover": rover}), encoding="utf-8"
    )
    log.warning("shutdown from the dashboard: rover %s; dashboard stops in 3 s", rover)
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        subprocess.Popen(
            [
                "powershell",
                "-NoProfile",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(ROOT / "infra" / "sleep_dashboard.ps1"),
                "-DelaySeconds",
                "3",
            ],
            cwd=ROOT,
            creationflags=flags,
        )
    return {"rover": rover, "dashboard": "stopping in 3 s", "wakes_on_rover_boot": bool(boot)}


@router.get("/stream.mjpg")
async def stream():
    client = httpx.AsyncClient(timeout=httpx.Timeout(3.0, read=8.0))
    try:
        req = client.build_request("GET", _url("/stream.mjpg"), headers=_headers())
        resp = await client.send(req, stream=True)
    except httpx.HTTPError as e:
        await client.aclose()
        raise HTTPException(503, f"rover unreachable: {type(e).__name__}") from e

    async def body():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(body(), media_type=resp.headers.get("content-type", "multipart/x-mixed-replace"))
