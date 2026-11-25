import asyncio

import httpx
from starlette.responses import Response

from bridge.mcp_security import LanAccessMiddleware


def test_mcp_http_requires_bearer_and_private_network_source():
    async def endpoint(scope, receive, send):
        await Response(status_code=204)(scope, receive, send)

    app = LanAccessMiddleware(endpoint, "shared-token", ["192.168.0.0/16"])

    async def request(peer, authorization=None):
        transport = httpx.ASGITransport(app=app, client=(peer, 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://mcp.local") as client:
            headers = {"Authorization": authorization} if authorization else {}
            return await client.get("/mcp", headers=headers)

    missing_token = asyncio.run(request("192.168.1.44"))
    invalid_token = asyncio.run(request("192.168.1.44", "Bearer wrong"))
    public_peer = asyncio.run(request("8.8.8.8", "Bearer shared-token"))
    allowed_peer = asyncio.run(request("192.168.1.44", "Bearer shared-token"))

    assert missing_token.status_code == 401
    assert invalid_token.status_code == 401
    assert public_peer.status_code == 403
    assert allowed_peer.status_code == 204
