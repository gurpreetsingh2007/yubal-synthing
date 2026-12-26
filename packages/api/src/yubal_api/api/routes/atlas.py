"""Proxy endpoints for the optional local song atlas service."""

import httpx
from fastapi import APIRouter, HTTPException

from yubal_api.settings import get_settings

router = APIRouter(prefix="/atlas", tags=["atlas"])


async def _request(method: str, path: str):
    try:
        async with httpx.AsyncClient(timeout=180) as session:
            response = await session.request(method, f"{get_settings().atlas_url}{path}")
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Song atlas service is unavailable") from exc


@router.get("")
async def get_atlas():
    return await _request("GET", "/atlas")


@router.get("/status")
async def get_status():
    return await _request("GET", "/status")


@router.get("/nearest/{point_id}")
async def get_nearest(point_id: str):
    return await _request("GET", f"/nearest/{point_id}")


@router.post("/resume")
async def resume_worker():
    return await _request("POST", "/resume")


@router.post("/retry-failed")
async def retry_failed_songs():
    return await _request("POST", "/retry-failed")
