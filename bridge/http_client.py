"""Shared keep-alive ``httpx.AsyncClient`` for every upstream call.

The bridge used to create a fresh ``httpx.AsyncClient`` for every request and
close it afterwards, so each attempt paid a new TCP (and usually TLS) handshake
before the upstream could even start generating.  The handshake also sat
directly in front of the first byte the client sees, and every failover attempt
paid it again.  Uvicorn runs a single worker process with one event loop, so a
pooled client per loop is enough to reuse connections across requests.
"""

from __future__ import annotations

import asyncio
import logging
import time

import httpx
from django.conf import settings

logger = logging.getLogger("bridge")

# The cached client belongs to the event loop that created it.  Production runs
# one long-lived loop; tests and management commands may use short-lived loops,
# in which case a new client is created and the stale entry simply dropped.
_cached: tuple[asyncio.AbstractEventLoop, httpx.AsyncClient] | None = None


def _limits() -> httpx.Limits:
    return httpx.Limits(
        max_connections=int(settings.BRIDGE.get("HTTP_MAX_CONNECTIONS", 256)),
        max_keepalive_connections=int(settings.BRIDGE.get("HTTP_MAX_KEEPALIVE", 64)),
        keepalive_expiry=float(
            settings.BRIDGE.get("HTTP_KEEPALIVE_EXPIRY_SECONDS", 90)
        ),
    )


def async_client() -> httpx.AsyncClient:
    """Return the pooled client for the current event loop (creating it once)."""
    global _cached
    loop = asyncio.get_running_loop()
    cached = _cached
    if cached is not None and cached[0] is loop and not cached[1].is_closed:
        return cached[1]

    client = httpx.AsyncClient(
        limits=_limits(),
        timeout=httpx.Timeout(
            float(settings.BRIDGE.get("TIMEOUT_SECONDS", 600)),
            connect=float(settings.BRIDGE.get("CONNECT_TIMEOUT_SECONDS", 20)),
        ),
    )
    _cached = (loop, client)
    return client


_last_reset = 0.0
_RESET_COOLDOWN = 5.0


async def reset_async_client(reason: str = "") -> bool:
    """Drop the pooled client so the next request opens fresh connections.

    A long-lived process can end up with a wedged connector after a macOS
    sleep/wake or a route/proxy change: every connect attempt then fails with
    ``All connection attempts failed`` even though the host network is fine
    (a fresh process has no problem).  Recreating the client is the cheap way
    back without restarting the bridge.
    """
    global _cached, _last_reset
    now = time.monotonic()
    if now - _last_reset < _RESET_COOLDOWN:
        return False
    _last_reset = now
    cached, _cached = _cached, None
    if cached is not None:
        try:
            await cached[1].aclose()
        except Exception:  # pragma: no cover - defensive
            logger.debug("failed to close stale HTTP client", exc_info=True)
    logger.warning("reset shared HTTP client: %s", reason or "(no reason)")
    return True
