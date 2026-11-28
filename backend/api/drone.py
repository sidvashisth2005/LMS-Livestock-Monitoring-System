"""Proxy to the drone vision server (rover Pi #2), like /api/rover: the dashboard only talks
to this API, and the Pis are never exposed to the internet directly."""

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse

from backend.api.auth import require_user
from backend.config import settings

router = APIRouter(prefix="/api/drone", tags=["drone"], dependencies=[Depends(require_user)])
TIMEOUT = httpx.Timeout(3.0, read=5.0)
_client: httpx.AsyncClient | None = None


def _headers() -> dict:
    return {"X-Drone-Token": settings.drone_token} if settings.drone_token else {}


def _url(path: str) -> str:
    if not settings.drone_url:
        raise HTTPException(503, "DRONE_URL not configured")
    return settings.drone_url.rstrip("/") + path


def _shared_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=TIMEOUT, limits=httpx.Limits(keepalive_expiry=30))
    return _client


@router.get("/status")
async def status():
    try:
        r = await _shared_client().get(_url("/status"), headers=_headers())
    except httpx.HTTPError as e:
        raise HTTPException(503, f"drone vision unreachable: {type(e).__name__}") from e
    if r.status_code == 401:
        # not 401: the dashboard would log the user out
        raise HTTPException(502, "drone vision rejected DRONE_TOKEN (check .env on laptop and Pis)")
    if r.status_code >= 400:
        raise HTTPException(r.status_code, r.text[:300])
    return r.json()


@router.get("/stream.mjpg")
async def stream():
    client = httpx.AsyncClient(timeout=httpx.Timeout(3.0, read=None))
    try:
        req = client.build_request("GET", _url("/stream.mjpg"), headers=_headers())
        resp = await client.send(req, stream=True)
    except (httpx.HTTPError, HTTPException) as e:
        await client.aclose()
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(503, f"drone vision unreachable: {type(e).__name__}") from e
    if resp.status_code >= 400:
        await resp.aclose()
        await client.aclose()
        raise HTTPException(502, f"drone vision answered {resp.status_code}")

    async def body():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return StreamingResponse(body(), media_type=resp.headers.get("content-type", "multipart/x-mixed-replace"))
