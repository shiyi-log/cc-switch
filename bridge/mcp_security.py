"""Network and bearer-token checks for the LAN MCP endpoint."""

from __future__ import annotations

import hmac
import ipaddress
from typing import Sequence

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

DEFAULT_ALLOWED_NETWORKS = (
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "::1/128",
    "fc00::/7",
)


def is_valid_bearer(provided: str | None, expected: str | None) -> bool:
    return bool(provided and expected and hmac.compare_digest(provided, expected))


def is_allowed_peer(peer: str | None, networks: Sequence[str]) -> bool:
    if not peer:
        return False
    try:
        address = ipaddress.ip_address(peer.split("%", 1)[0])
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return any(address in ipaddress.ip_network(network) for network in networks)
    except ValueError:
        return False


class LanAccessMiddleware:
    """Require the bridge token and an allowed private-network client."""

    def __init__(self, app: ASGIApp, token: str, networks: Sequence[str]):
        self.app = app
        self.token = token
        self.networks = tuple(networks)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        authorization = headers.get(b"authorization", b"").decode("latin-1")
        scheme, _, provided = authorization.partition(" ")
        peer = scope.get("client")
        if scheme.lower() != "bearer" or not is_valid_bearer(provided, self.token):
            response = JSONResponse({"error": "unauthorized"}, status_code=401)
        elif not is_allowed_peer(peer[0] if peer else None, self.networks):
            response = JSONResponse({"error": "private_network_required"}, status_code=403)
        else:
            await self.app(scope, receive, send)
            return

        await response(scope, receive, send)
