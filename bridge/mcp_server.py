"""Read-only MCP tools for inspecting the local CC Switch bridge."""

from __future__ import annotations

import json
import os
import socket
from datetime import timezone as datetime_timezone
from typing import Sequence

from asgiref.sync import sync_to_async
from django.conf import settings
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp

from .mcp_security import DEFAULT_ALLOWED_NETWORKS, LanAccessMiddleware
from .models import Account, RequestLog


def account_overview() -> list[dict]:
    accounts = Account.objects.prefetch_related("windows").order_by("tier", "priority", "name")
    rows = []
    for account in accounts:
        rows.append(
            {
                "name": account.name,
                "channel": account.channel,
                "tier": account.tier,
                "protocol": account.protocol,
                "enabled": account.enabled,
                "available": account.is_available(),
                "utilization": float(account.utilization()),
                "remaining": float(account.remaining_ratio()),
                "windows": [
                    {"key": window.key, "utilization": float(window.utilization)}
                    for window in account.windows.all()
                ],
            }
        )
    return rows


def recent_request_logs(limit: int = 20, channel: str | None = None) -> list[dict]:
    bounded_limit = min(max(int(limit), 1), 500)
    queryset = RequestLog.objects.order_by("-created_at")
    if channel:
        queryset = queryset.filter(channel=channel)
    return [
        {
            "time": row.created_at.astimezone(datetime_timezone.utc).isoformat(),
            "channel": row.channel,
            "account": row.account_name,
            "tier": row.tier,
            "path": row.path,
            "model": row.model,
            "status": row.status_code,
            "blocked_reason": row.blocked_reason,
            "input_tokens": row.input_tokens,
            "output_tokens": row.output_tokens,
            "cost_usd": str(row.cost_usd) if row.cost_usd is not None else None,
            "duration_ms": row.duration_ms,
            "ttft_ms": row.ttft_ms,
            "tps": row.tps,
        }
        for row in queryset[:bounded_limit]
    ]


def _default_allowed_hosts(port: int) -> list[str]:
    hosts = ["localhost:*", "127.0.0.1:*", "[::1]:*"]
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 80))
            local_ip = probe.getsockname()[0]
        hosts.append(f"{local_ip}:*")
    except OSError:
        hosts.extend([f"127.0.0.1:{port}", f"localhost:{port}"])
    return hosts


def create_server() -> MCPServer:
    server = MCPServer(
        name="cc-switch-bridge",
        title="CC Switch Bridge",
        description="Read-only status and request-log tools for the local CC Switch bridge.",
        version="0.2.0",
    )

    @server.tool(description="List configured accounts and their current quota usage. Credentials are never returned.")
    async def get_account_overview() -> str:
        rows = await sync_to_async(account_overview, thread_sensitive=True)()
        return json.dumps(rows, ensure_ascii=False)

    @server.tool(description="Read recent proxy request summaries. Limit is clamped to 1-500; request bodies are not returned.")
    async def get_recent_request_logs(limit: int = 20, channel: str | None = None) -> str:
        rows = await sync_to_async(recent_request_logs, thread_sensitive=True)(limit, channel)
        return json.dumps(rows, ensure_ascii=False)

    @server.tool(description="Return aggregate status for configured accounts without contacting upstream services.")
    async def get_bridge_status() -> str:
        rows = await sync_to_async(account_overview, thread_sensitive=True)()
        summary = {
            "account_count": len(rows),
            "enabled_count": sum(1 for row in rows if row["enabled"]),
            "available_count": sum(1 for row in rows if row["available"]),
        }
        return json.dumps(summary, ensure_ascii=False)

    return server


def create_app(
    *,
    token: str | None = None,
    port: int = 8765,
    allowed_hosts: Sequence[str] | None = None,
    allowed_networks: Sequence[str] | None = None,
) -> ASGIApp:
    shared_token = token if token is not None else settings.BRIDGE.get("TOKEN", "")
    if not shared_token:
        raise ValueError("BRIDGE_TOKEN must be set before starting the MCP server")

    if allowed_hosts is None:
        configured_hosts = os.environ.get("BRIDGE_MCP_ALLOWED_HOSTS", "")
        allowed_hosts = (
            [item.strip() for item in configured_hosts.split(",") if item.strip()]
            if configured_hosts
            else _default_allowed_hosts(port)
        )
    if allowed_networks is None:
        configured_networks = os.environ.get("BRIDGE_MCP_ALLOWED_NETWORKS", "")
        allowed_networks = (
            [item.strip() for item in configured_networks.split(",") if item.strip()]
            if configured_networks
            else DEFAULT_ALLOWED_NETWORKS
        )

    server = create_server()
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        host="0.0.0.0",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(allowed_hosts),
            allowed_origins=[],
        ),
    )
    return LanAccessMiddleware(app, shared_token, allowed_networks)
