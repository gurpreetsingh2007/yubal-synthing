"""Network diagnostics endpoints."""

import asyncio
import ipaddress
from urllib.request import urlopen

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter(prefix="/network", tags=["network"])

IP_ECHO_URL = "https://api.ipify.org"


class EgressIPResponse(BaseModel):
    ip: str
    probe: str


def _read_egress_ip() -> str:
    """Return the public source address observed by the IP echo service."""
    with urlopen(IP_ECHO_URL, timeout=5) as response:
        value = response.read(64).decode("ascii").strip()
    return str(ipaddress.ip_address(value))


@router.get("/egress-ip", response_model=EgressIPResponse)
async def get_egress_ip() -> EgressIPResponse:
    """Report the public egress address used to reach the IP echo service."""
    try:
        ip = await asyncio.to_thread(_read_egress_ip)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Unable to determine the public egress IP address",
        ) from exc
    return EgressIPResponse(ip=ip, probe="api.ipify.org")
