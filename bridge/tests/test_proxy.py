import json
from decimal import Decimal

import httpx
import pytest
import respx
from django.test import AsyncClient

from bridge.models import Account, RequestLog, UsageWindow

BRIDGE = {
    "TOKEN": "test-token",
    "MAX_ATTEMPTS": 3,
    "TIMEOUT_SECONDS": 30,
    "RESERVE_RATIO": "0.05",
    "SAFETY_MARGIN": "0.005",
    "PROBE_TTL_SECONDS": 300,
    "PROBE_REQUIRED": True,
    "PROBE_TIMEOUT_SECONDS": 5,
    "EXPLORE_RATE": 0,
    "QUOTA_REFRESH_IN_BACKGROUND": False,
}


@pytest.fixture
def bridge_settings(settings):
    settings.BRIDGE = dict(BRIDGE)
    return settings


async def make_official(name="official", **kwargs):
    account = await Account.objects.acreate(
        name=name,
        tier=Account.TIER_OFFICIAL,
        auth_type=Account.AUTH_OAUTH,
        quota_mode=Account.QUOTA_HEADERS,
        **kwargs,
    )
    account.set_credential("oauth-secret")
    await account.asave()
    return account


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_proxy_forwards_and_updates_quota(bridge_settings):
    account = await make_official()
    route = respx.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "msg_1",
                "type": "message",
                "model": "claude-sonnet-4-5",
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
            headers={
                "content-type": "application/json",
                "anthropic-ratelimit-unified-5h-utilization": "0.42",
                "anthropic-ratelimit-unified-7d-utilization": "0.31",
            },
        )
    )

    client = AsyncClient()
    response = await client.post(
        "/v1/messages",
        data=json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 16, "messages": []}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token", "x-api-key": "client-key"},
    )

    assert response.status_code == 200
    assert response.json()["id"] == "msg_1"
    upstream_request = route.calls[0].request
    assert upstream_request.headers["authorization"] == "Bearer oauth-secret"
    assert "x-api-key" not in upstream_request.headers

    window = await UsageWindow.objects.aget(account_id=account.pk, key=UsageWindow.FIVE_HOURS)
    assert window.utilization == Decimal("0.420000")
    log = await RequestLog.objects.aget(account_id=account.pk)
    assert log.input_tokens == 10
    assert log.output_tokens == 5


@pytest.mark.django_db(transaction=True)
async def test_proxy_rejects_missing_token(bridge_settings):
    client = AsyncClient()
    response = await client.post(
        "/v1/messages",
        data=json.dumps({"model": "claude-sonnet-4-5"}),
        content_type="application/json",
    )
    assert response.status_code == 401


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_proxy_returns_429_when_all_accounts_hit_reserve(bridge_settings):
    account = await make_official()
    await UsageWindow.objects.acreate(
        account=account, key=UsageWindow.FIVE_HOURS, utilization=Decimal("0.99")
    )
    route = respx.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(200, json={})
    )

    client = AsyncClient()
    response = await client.post(
        "/v1/messages",
        data=json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 8, "messages": []}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )
    assert response.status_code == 429
    assert response.json()["error"]["type"] == "rate_limit_error"
    assert route.call_count == 0


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_proxy_falls_back_to_third_party(bridge_settings):
    official = await make_official()
    await UsageWindow.objects.acreate(
        account=official, key=UsageWindow.FIVE_HOURS, utilization=Decimal("0.99")
    )
    relay = await Account.objects.acreate(
        name="relay",
        tier=Account.TIER_THIRD_PARTY,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_PROBE,
        base_url="https://relay.test/anthropic",
        budget_usd=Decimal("100"),
    )
    relay.set_credential("sk-relay")
    await relay.asave()
    await UsageWindow.objects.acreate(
        account=relay, key=UsageWindow.PROBE, utilization=Decimal("0.40")
    )

    route = respx.post("https://relay.test/anthropic/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json={"id": "msg_relay", "type": "message", "model": "claude-sonnet-4-5"},
            headers={"content-type": "application/json"},
        )
    )

    client = AsyncClient()
    response = await client.post(
        "/v1/messages",
        data=json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 8, "messages": []}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )
    assert response.status_code == 200
    assert response.json()["id"] == "msg_relay"
    assert route.calls[0].request.headers["x-api-key"] == "sk-relay"


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_proxy_streams_and_records_usage(bridge_settings):
    await make_official()
    sse = (
        b'event: message_start\ndata: {"type":"message_start","message":'
        b'{"model":"claude-sonnet-4-5","usage":{"input_tokens":9}}}\n\n'
        b'event: message_delta\ndata: {"type":"message_delta",'
        b'"usage":{"output_tokens":4}}\n\n'
    )
    respx.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(
            200, content=sse, headers={"content-type": "text/event-stream"}
        )
    )

    client = AsyncClient()
    response = await client.post(
        "/v1/messages",
        data=json.dumps(
            {"model": "claude-sonnet-4-5", "max_tokens": 8, "messages": [], "stream": True}
        ),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )
    assert response.status_code == 200
    chunks = [chunk async for chunk in response.streaming_content]
    assert b"".join(chunks) == sse
    import asyncio

    await asyncio.sleep(0.2)

    log = await RequestLog.objects.aget()
    assert log.input_tokens == 9
    assert log.output_tokens == 4


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_proxy_fails_over_after_upstream_429(bridge_settings):
    first = await make_official("first", priority=1)
    await make_official("second", priority=2)
    route = respx.post("https://api.anthropic.com/v1/messages").mock(
        side_effect=[
            httpx.Response(
                429,
                json={
                    "type": "error",
                    "error": {"type": "rate_limit_error", "message": "quota"},
                },
                headers={
                    "content-type": "application/json",
                    "anthropic-ratelimit-unified-5h-utilization": "0.95",
                },
            ),
            httpx.Response(
                200,
                json={"id": "msg_second", "type": "message", "model": "claude-sonnet-4-5"},
                headers={"content-type": "application/json"},
            ),
        ]
    )

    client = AsyncClient()
    response = await client.post(
        "/v1/messages",
        data=json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 8, "messages": []}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )

    assert response.status_code == 200
    assert response.json()["id"] == "msg_second"
    assert route.call_count == 2
    cooled = await Account.objects.aget(pk=first.pk)
    assert cooled.cooldown_until is not None
    window = await UsageWindow.objects.aget(account_id=first.pk, key=UsageWindow.FIVE_HOURS)
    assert window.utilization == Decimal("0.950000")


@pytest.mark.django_db(transaction=True)
async def test_status_reports_reserve_limit(bridge_settings):
    await make_official()
    client = AsyncClient()

    unauthorized = await client.get("/api/status")
    assert unauthorized.status_code == 401

    response = await client.get("/api/status", headers={"x-bridge-token": "test-token"})
    assert response.status_code == 200
    account = response.json()["accounts"][0]
    assert account["limit"] == pytest.approx(0.945)
    assert account["available"] is True


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_proxy_routes_openai_responses(bridge_settings):
    account = await Account.objects.acreate(
        name="pp",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_PROBE,
        base_url="https://pp.test",
        budget_usd=Decimal("100"),
    )
    account.set_credential("sk-pp")
    await account.asave()
    await UsageWindow.objects.acreate(
        account=account, key=UsageWindow.PROBE, utilization=Decimal("0.10")
    )

    route = respx.post("https://pp.test/v1/responses").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "resp_1",
                "object": "response",
                "model": "gpt-6.1-sol",
                "usage": {"input_tokens": 5, "output_tokens": 3},
            },
            headers={"content-type": "application/json"},
        )
    )

    client = AsyncClient()
    response = await client.post(
        "/v1/responses",
        data=json.dumps({"model": "gpt-6.1-sol", "input": "hi"}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_1"
    upstream_request = route.calls[0].request
    assert upstream_request.headers["authorization"] == "Bearer sk-pp"
    assert "anthropic-version" not in upstream_request.headers


@pytest.mark.django_db(transaction=True)
async def test_anthropic_request_without_anthropic_account_returns_503(bridge_settings):
    account = await Account.objects.acreate(
        name="pp",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://pp.test",
    )
    account.set_credential("sk-pp")
    await account.asave()

    client = AsyncClient()
    response = await client.post(
        "/v1/messages",
        data=json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 8, "messages": []}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )
    assert response.status_code == 503
    assert "anthropic" in response.json()["error"]["message"]


@pytest.mark.django_db(transaction=True)
async def test_logs_endpoint_separates_channels(bridge_settings):
    account = await make_official()
    account.channel = "official"
    await account.asave()
    await RequestLog.objects.acreate(
        account=account,
        account_name=account.name,
        channel="official",
        tier=Account.TIER_OFFICIAL,
        base_url="https://api.anthropic.com",
        path="/v1/messages",
        model="claude-sonnet-4-5",
        status_code=200,
    )

    client = AsyncClient()
    response = await client.get(
        "/api/logs?channel=official", headers={"x-bridge-token": "test-token"}
    )
    assert response.status_code == 200
    logs = response.json()["logs"]
    assert logs and logs[0]["channel"] == "official"

    empty = await client.get(
        "/api/logs?channel=other", headers={"x-bridge-token": "test-token"}
    )
    assert empty.json()["logs"] == []


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_model_not_available_blocks_account_and_fails_over(bridge_settings):
    first = await Account.objects.acreate(
        name="first",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://first.test",
        priority=10,
    )
    first.set_credential("sk-first")
    await first.asave()
    second = await Account.objects.acreate(
        name="second",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://second.test",
        priority=20,
    )
    second.set_credential("sk-second")
    await second.asave()

    respx.post("https://first.test/v1/responses").mock(
        return_value=httpx.Response(
            404,
            json={
                "error": {
                    "message": 'Model "gpt-x" is not available for this group',
                    "type": "invalid_request_error",
                }
            },
            headers={"content-type": "application/json"},
        )
    )
    respx.post("https://second.test/v1/responses").mock(
        return_value=httpx.Response(
            200,
            json={"id": "resp_second", "object": "response", "model": "gpt-x"},
            headers={"content-type": "application/json"},
        )
    )

    client = AsyncClient()
    response = await client.post(
        "/v1/responses",
        data=json.dumps({"model": "gpt-x", "input": "hi"}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_second"
    blocked = await Account.objects.aget(pk=first.pk)
    assert "gpt-x" in blocked.blocked_models


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_parameter_400_fails_over_to_next_account(bridge_settings):
    first = await Account.objects.acreate(
        name="first",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://first.test",
        priority=10,
    )
    first.set_credential("sk-first")
    await first.asave()
    second = await Account.objects.acreate(
        name="second",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://second.test",
        priority=20,
    )
    second.set_credential("sk-second")
    await second.asave()

    respx.post("https://first.test/v1/responses").mock(
        return_value=httpx.Response(
            400,
            json={
                "error": {
                    "code": "invalid_request",
                    "message": "The request could not be processed. Please check the request parameters.",
                    "type": "invalid_request_error",
                }
            },
            headers={"content-type": "application/json"},
        )
    )
    respx.post("https://second.test/v1/responses").mock(
        return_value=httpx.Response(
            200,
            json={"id": "resp_second", "object": "response", "model": "gpt-6.1-sol"},
            headers={"content-type": "application/json"},
        )
    )

    client = AsyncClient()
    response = await client.post(
        "/v1/responses",
        data=json.dumps({"model": "gpt-6.1-sol", "input": "hi"}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_second"


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_any_upstream_error_fails_over(bridge_settings):
    first = await Account.objects.acreate(
        name="first",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://first.test",
        priority=10,
    )
    first.set_credential("sk-first")
    await first.asave()
    second = await Account.objects.acreate(
        name="second",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://second.test",
        priority=20,
    )
    second.set_credential("sk-second")
    await second.asave()

    respx.post("https://first.test/v1/responses").mock(
        return_value=httpx.Response(413, text="too large")
    )
    respx.post("https://second.test/v1/responses").mock(
        return_value=httpx.Response(
            200,
            json={"id": "resp_second", "object": "response", "model": "gpt-6.1-sol"},
            headers={"content-type": "application/json"},
        )
    )

    client = AsyncClient()
    response = await client.post(
        "/v1/responses",
        data=json.dumps({"model": "gpt-6.1-sol", "input": "hi"}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_second"


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_retries_multiple_rounds_until_budget(bridge_settings):
    bridge_settings.BRIDGE = {
        **bridge_settings.BRIDGE,
        "MAX_ATTEMPTS": 4,
        "RETRY_ROUND_DELAY": 0,
        "EXPLORE_RATE": 0,
    }
    for index, base in enumerate(("https://a.test", "https://b.test")):
        account = await Account.objects.acreate(
            name=f"relay{index}",
            tier=Account.TIER_THIRD_PARTY,
            protocol=Account.PROTOCOL_OPENAI,
            auth_type=Account.AUTH_API_KEY,
            quota_mode=Account.QUOTA_NONE,
            base_url=base,
            priority=10 + index,
        )
        account.set_credential(f"sk-{index}")
        await account.asave()

    route_a = respx.post("https://a.test/v1/responses").mock(
        return_value=httpx.Response(500, text="boom")
    )
    route_b = respx.post("https://b.test/v1/responses").mock(
        return_value=httpx.Response(500, text="boom")
    )

    client = AsyncClient()
    response = await client.post(
        "/v1/responses",
        data=json.dumps({"model": "gpt-6.1-sol", "input": "hi"}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )

    assert response.status_code == 500
    assert route_a.call_count + route_b.call_count == 4


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_streaming_after_peek_keeps_usage(bridge_settings):
    account = await make_official()
    sse = (
        b'event: response.created\ndata: {"type":"response.created",'
        b'"response":{"model":"gpt-6.1-sol"}}\n\n'
        b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta",'
        b'"delta":"ok"}\n\n'
        b'event: response.completed\ndata: {"type":"response.completed",'
        b'"response":{"model":"gpt-6.1-sol","usage":'
        b'{"input_tokens":5,"output_tokens":7}}}\n\n'
    )
    respx.post("https://api.anthropic.com/v1/messages").mock(
        return_value=httpx.Response(
            200, content=sse, headers={"content-type": "text/event-stream"}
        )
    )
    # use the OpenAI relay path so the official provider toggle is irrelevant
    relay = await Account.objects.acreate(
        name="relay",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://relay.test",
        priority=10,
    )
    relay.set_credential("sk-relay")
    await relay.asave()
    respx.post("https://relay.test/v1/responses").mock(
        return_value=httpx.Response(
            200, content=sse, headers={"content-type": "text/event-stream"}
        )
    )

    client = AsyncClient()
    response = await client.post(
        "/v1/responses",
        data=json.dumps({"model": "gpt-6.1-sol", "input": "hi", "stream": True}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )
    assert response.status_code == 200
    _ = [chunk async for chunk in response.streaming_content]
    import asyncio

    await asyncio.sleep(0.2)
    log = await RequestLog.objects.filter(account=relay).order_by("-created_at").afirst()
    assert log is not None
    assert log.input_tokens == 5
    assert log.output_tokens == 7


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_large_json_body_is_not_rejected(bridge_settings):
    account = await Account.objects.acreate(
        name="relay",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://relay.test",
        priority=10,
    )
    account.set_credential("sk-relay")
    await account.asave()
    respx.post("https://relay.test/v1/responses").mock(
        return_value=httpx.Response(
            200,
            json={"id": "resp_big", "object": "response", "model": "gpt-6.1-sol"},
            headers={"content-type": "application/json"},
        )
    )
    big = "x" * (3 * 1024 * 1024)
    client = AsyncClient()
    response = await client.post(
        "/v1/responses",
        data=json.dumps({"model": "gpt-6.1-sol", "input": big}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )
    assert response.status_code == 200


class _SlowStreamResponse:
    """Minimal stand-in for httpx.Response with a controllable byte stream."""

    def __init__(self, chunks, delays):
        self._chunks = chunks
        self._delays = delays

    async def aiter_bytes(self):
        import asyncio

        for chunk, delay in zip(self._chunks, self._delays):
            if delay:
                await asyncio.sleep(delay)
            yield chunk


class _TrackedStreamResponse(_SlowStreamResponse):
    """Same fake, but records whether its byte generator was closed."""

    def __init__(self, chunks, delays):
        super().__init__(chunks, delays)
        self.closed = False

    async def aiter_bytes(self):
        import asyncio

        try:
            for chunk, delay in zip(self._chunks, self._delays):
                if delay:
                    await asyncio.sleep(delay)
                yield chunk
        finally:
            self.closed = True


async def test_peek_stream_forwards_after_short_window_without_content():
    import time

    from bridge.upstream import SSEUsageParser
    from bridge.views import _peek_stream

    reasoning = (
        b'data: {"type":"response.reasoning_summary_text.delta","delta":"hmm"}\n\n'
    )
    content = b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
    response = _SlowStreamResponse([reasoning, content], delays=[0, 0.3])
    parser = SSEUsageParser()

    started = time.monotonic()
    buffered, ended, rejected, iterator = await _peek_stream(
        parser, response, timeout=0.05
    )
    elapsed = time.monotonic() - started

    assert not ended and not rejected
    assert parser.first_content_at is None
    assert b"".join(buffered) == reasoning
    assert elapsed < 0.5

    # The window closed with a read in flight; continuing must not lose bytes.
    rest = [chunk async for chunk in iterator]
    assert b"".join(rest) == content
    for chunk in rest:
        parser.feed(chunk)
    assert parser.first_content_at is not None


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_wedged_connector_resets_shared_http_client(bridge_settings, monkeypatch):
    await make_official("official", priority=1)
    respx.post("https://api.anthropic.com/v1/messages").mock(
        side_effect=httpx.ConnectError("All connection attempts failed")
    )
    resets: list[str] = []

    async def fake_reset(reason: str = "") -> bool:
        resets.append(reason)
        return True

    monkeypatch.setattr("bridge.views.reset_async_client", fake_reset)

    client = AsyncClient()
    response = await client.post(
        "/v1/messages",
        data=json.dumps({"model": "claude-sonnet-4-5", "max_tokens": 8, "messages": []}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )
    assert response.status_code in (429, 503, 502)
    assert resets, "expected the shared HTTP client to be reset"
    assert "all connection attempts failed" in resets[0].lower()


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_truncated_third_party_stream_fails_over(bridge_settings):
    """A relay that closes before any content must not be forwarded truncated."""
    broken = await Account.objects.acreate(
        name="broken",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://broken.test",
        priority=10,
        inflight=0,
    )
    broken.set_credential("sk-broken")
    await broken.asave()
    good = await Account.objects.acreate(
        name="good",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://good.test",
        priority=11,
    )
    good.set_credential("sk-good")
    await good.asave()

    truncated = (
        b'event: response.created\ndata: {"type":"response.created",'
        b'"response":{"model":"gpt-6.1-sol"}}\n\n'
    )
    full = (
        b'event: response.created\ndata: {"type":"response.created",'
        b'"response":{"model":"gpt-6.1-sol"}}\n\n'
        b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta",'
        b'"delta":"ok"}\n\n'
        b'event: response.completed\ndata: {"type":"response.completed",'
        b'"response":{"model":"gpt-6.1-sol","usage":'
        b'{"input_tokens":5,"output_tokens":7}}}\n\n'
    )
    respx.post("https://broken.test/v1/responses").mock(
        return_value=httpx.Response(
            200, content=truncated, headers={"content-type": "text/event-stream"}
        )
    )
    respx.post("https://good.test/v1/responses").mock(
        return_value=httpx.Response(
            200, content=full, headers={"content-type": "text/event-stream"}
        )
    )

    client = AsyncClient()
    response = await client.post(
        "/v1/responses",
        data=json.dumps({"model": "gpt-6.1-sol", "input": "hi", "stream": True}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )
    assert response.status_code == 200
    body = b"".join([chunk async for chunk in response.streaming_content])
    assert b"response.output_text.delta" in body
    assert b"response.completed" in body

# ---------------------------------------------------------------------------
# First-content watchdog: bounded wait on a known-slow channel
# ---------------------------------------------------------------------------
async def test_peek_stream_watchdog_returns_on_first_content():
    """With a budget the peek returns as soon as content arrives, bytes intact."""
    import asyncio
    import time

    from bridge.upstream import SSEUsageParser
    from bridge.views import _peek_stream

    reasoning = (
        b'data: {"type":"response.reasoning_summary_text.delta","delta":"hmm"}\n\n'
    )
    content = b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
    response = _SlowStreamResponse([reasoning, content], delays=[0, 0.05])
    parser = SSEUsageParser()
    deadline = asyncio.get_running_loop().time() + 1.0

    started = time.monotonic()
    buffered, ended, rejected, iterator = await _peek_stream(
        parser, response, content_deadline=deadline
    )
    elapsed = time.monotonic() - started

    assert not ended and not rejected
    assert parser.first_content_at is not None
    assert b"".join(buffered) == reasoning + content
    assert elapsed < 1.0


async def test_peek_stream_watchdog_rejects_without_first_content():
    """No content inside the budget -> rejected, buffered bytes preserved."""
    import asyncio
    import time

    from bridge.upstream import SSEUsageParser
    from bridge.views import _peek_stream

    reasoning = (
        b'data: {"type":"response.reasoning_summary_text.delta","delta":"hmm"}\n\n'
    )
    content = b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
    response = _TrackedStreamResponse([reasoning, content], delays=[0, 1.0])
    parser = SSEUsageParser()
    deadline = asyncio.get_running_loop().time() + 0.1

    started = time.monotonic()
    buffered, ended, rejected, iterator = await _peek_stream(
        parser, response, content_deadline=deadline
    )
    elapsed = time.monotonic() - started

    assert rejected and not ended
    assert parser.first_content_at is None
    assert b"".join(buffered) == reasoning
    assert elapsed < 0.5

    # The failover path closes the response anyway: cancel the in-flight read.
    await asyncio.sleep(0.05)
    assert response.closed


async def test_peek_stream_continues_after_window_timeout():
    """Regression: a stream silent past the peek window must not be truncated.

    The old code cancelled the in-flight ``anext``, which closed httpx's byte
    generator; everything after the peek window was lost (Codex then retried
    the whole request).  The returned iterator must drain that read first.
    """
    import time

    from bridge.upstream import SSEUsageParser
    from bridge.views import _peek_stream

    prelude = b'data: {"type":"response.created","response":{"model":"m"}}\n\n'
    content = b'data: {"type":"response.output_text.delta","delta":"late"}\n\n'
    completed = (
        b'data: {"type":"response.completed","response":{"usage":'
        b'{"input_tokens":3,"output_tokens":2}}}\n\n'
    )
    response = _TrackedStreamResponse([prelude, content, completed], [0, 0.2, 0])
    parser = SSEUsageParser()

    started = time.monotonic()
    buffered, ended, rejected, iterator = await _peek_stream(
        parser, response, timeout=0.05
    )
    peek_elapsed = time.monotonic() - started

    assert not ended and not rejected
    assert b"".join(buffered) == prelude
    assert peek_elapsed < 0.5

    rest = [chunk async for chunk in iterator]
    assert b"".join(rest) == content + completed  # old bug: this was empty
    for chunk in rest:
        parser.feed(chunk)
    parser.finish()
    assert parser.first_content_at is not None
    assert parser.completed
    assert response.closed


async def test_peek_stream_normal_content_returns_plain_iterator():
    """Content inside the window keeps the old path: no wrapping, no duplicates."""
    from bridge.upstream import SSEUsageParser
    from bridge.views import _peek_stream

    reasoning = (
        b'data: {"type":"response.reasoning_summary_text.delta","delta":"hmm"}\n\n'
    )
    content = b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
    response = _SlowStreamResponse([reasoning, content], delays=[0, 0])
    parser = SSEUsageParser()

    buffered, ended, rejected, iterator = await _peek_stream(
        parser, response, timeout=1.0
    )

    assert not ended and not rejected
    assert parser.first_content_at is not None
    assert b"".join(buffered) == reasoning + content
    # Nothing was left in flight, so nothing is replayed or lost.
    assert [chunk async for chunk in iterator] == []


async def test_peek_stream_abandoned_resume_cancels_pending_read():
    """If the consumer stops early, the in-flight peek read is cancelled."""
    import asyncio

    from bridge.upstream import SSEUsageParser
    from bridge.views import _peek_stream

    reasoning = (
        b'data: {"type":"response.reasoning_summary_text.delta","delta":"hmm"}\n\n'
    )
    content = b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
    response = _TrackedStreamResponse([reasoning, content], delays=[0, 1.0])
    parser = SSEUsageParser()

    buffered, ended, rejected, iterator = await _peek_stream(
        parser, response, timeout=0.05
    )
    assert not ended and not rejected

    async def consume():
        async for _chunk in iterator:
            pass

    consumer = asyncio.ensure_future(consume())
    await asyncio.sleep(0.02)  # the wrapper is now awaiting the pending read
    consumer.cancel()
    try:
        await consumer
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0.05)
    assert response.closed, "abandoned resume must cancel the pending read"


async def test_peek_stream_watchdog_error_and_end_short_circuit():
    """Errors/end-of-stream win over the first-content budget."""
    import asyncio
    import time

    from bridge.upstream import SSEUsageParser
    from bridge.views import _peek_stream

    error_event = b'data: {"type":"error","error":{"message":"overloaded"}}\n\n'
    content = b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
    deadline = asyncio.get_running_loop().time() + 5.0

    parser = SSEUsageParser()
    started = time.monotonic()
    _, ended, rejected, _ = await _peek_stream(
        parser,
        _SlowStreamResponse([error_event, content], delays=[0, 5.0]),
        content_deadline=deadline,
    )
    assert rejected and not ended
    assert "overloaded" in parser.error_message
    assert time.monotonic() - started < 0.5

    # An upstream that closes before any content reports "ended", not "rejected".
    parser = SSEUsageParser()
    reason = b'data: {"type":"response.created","response":{"model":"m"}}\n\n'
    _, ended, rejected, _ = await _peek_stream(
        parser,
        _SlowStreamResponse([reason], delays=[0]),
        content_deadline=asyncio.get_running_loop().time() + 5.0,
    )
    assert ended and not rejected


async def test_first_content_budget_guards_and_math(bridge_settings, monkeypatch):
    """The budget is only armed for a slow account with a faster alternative."""
    import uuid
    from types import SimpleNamespace

    from django.utils import timezone

    from bridge.views import _first_content_budget

    calls = []

    def fake_available(*args, **kwargs):
        calls.append(kwargs)
        return fake_available.alternatives

    fake_available.alternatives = []
    monkeypatch.setattr("bridge.views.available_accounts", fake_available)

    protocols = [Account.PROTOCOL_OPENAI]

    def make_account(pk, ewma, samples=5, protocol=Account.PROTOCOL_OPENAI):
        return SimpleNamespace(
            pk=pk,
            name="alt",
            protocol=protocol,
            last_slow_at=None,
            ewma_ttft_ms=ewma,
            stats_samples=samples,
        )

    account = make_account(uuid.uuid4(), 120000.0)
    account.name = "slow"

    # Default (switch off): no lookup, no watchdog.
    assert await _first_content_budget(account, set(), protocols, "m") is None
    assert calls == []

    bridge_settings.BRIDGE = {
        **bridge_settings.BRIDGE,
        "STREAM_FIRST_CONTENT_TIMEOUT_SECONDS": 0.15,
        "STREAM_FIRST_CONTENT_FACTOR": 2.0,
        "STREAM_FIRST_CONTENT_MIN_SECONDS": 0.05,
    }

    # Enabled but healthy: still no lookup.
    calls.clear()
    assert (
        await _first_content_budget(make_account(uuid.uuid4(), 100.0), set(), protocols, "m")
        is None
    )
    assert calls == []

    # Fastest *measured* alternative decides; ms -> s conversion applies.
    fake_available.alternatives = [
        make_account(uuid.uuid4(), 250.0),
        make_account(uuid.uuid4(), 100.0),
        make_account(uuid.uuid4(), 80.0, samples=0),  # unmeasured -> ignored
    ]
    budget = await _first_content_budget(account, set(), protocols, "m")
    assert budget == pytest.approx(0.15)  # max(0.05, min(0.15, 0.1*2.0))
    assert calls, "expected an alternative lookup once the watchdog can apply"

    # No routable alternative -> the last candidate is never abandoned.
    fake_available.alternatives = []
    assert await _first_content_budget(account, set(), protocols, "m") is None
    # Alternatives excluded by this failover round do not count either.
    alt = make_account(uuid.uuid4(), 100.0)
    fake_available.alternatives = [alt]
    assert await _first_content_budget(account, {alt.pk}, protocols, "m") is None
    # Current EWMA already faster than the alternative -> stay.
    fake_available.alternatives = [make_account(uuid.uuid4(), 130000.0)]
    assert await _first_content_budget(account, set(), protocols, "m") is None

    # A fresh slow marker arms the watchdog even without a TTFT EWMA.
    recent = make_account(uuid.uuid4(), None)
    recent.name = "recent"
    recent.last_slow_at = timezone.now()
    fake_available.alternatives = [make_account(uuid.uuid4(), 100.0)]
    assert await _first_content_budget(recent, set(), protocols, "m") == pytest.approx(0.15)

    # Official Codex buffers whole streams: the watchdog never applies.
    calls.clear()
    codex = make_account(uuid.uuid4(), 120000.0, protocol=Account.PROTOCOL_CODEX)
    assert await _first_content_budget(codex, set(), protocols, "m") is None
    assert calls == []


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_first_content_watchdog_fails_over_from_slow_channel(bridge_settings):
    """A slow channel with no first content is abandoned after a bounded wait.

    The slow account is routed first (lower priority) and is *known* slow from
    its TTFT EWMA; its SSE emits only a non-content event before stalling far
    beyond the budget.  The proxy must cut it off, flag it slow in the database
    and serve the request from the fast account instead of holding the client.
    """
    import asyncio
    import time

    bridge_settings.BRIDGE = {
        **bridge_settings.BRIDGE,
        "ROUTING_MODE": "priority",
        "STREAM_FIRST_CONTENT_TIMEOUT_SECONDS": 0.15,
        "STREAM_FIRST_CONTENT_FACTOR": 2.0,
        "STREAM_FIRST_CONTENT_MIN_SECONDS": 0.05,
    }
    slow = await Account.objects.acreate(
        name="slow",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://slow.test",
        priority=10,
        ewma_ttft_ms=120000.0,
        stats_samples=5,
    )
    slow.set_credential("sk-slow")
    await slow.asave()
    fast = await Account.objects.acreate(
        name="fast",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://fast.test",
        priority=20,
        ewma_ttft_ms=100.0,
        stats_samples=5,
    )
    fast.set_credential("sk-fast")
    await fast.asave()

    created_event = (
        b'event: response.created\ndata: {"type":"response.created",'
        b'"response":{"model":"gpt-6.1-sol"}}\n\n'
    )
    slow_rest = (
        b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta",'
        b'"delta":"slow-ok"}\n\n'
        b'event: response.completed\ndata: {"type":"response.completed",'
        b'"response":{"model":"gpt-6.1-sol","usage":'
        b'{"input_tokens":1,"output_tokens":1}}}\n\n'
    )

    async def slow_stream():
        yield created_event
        # The slow channel's first content arrives far beyond the budget; the
        # watchdog must cancel this wait instead of holding the client.
        await asyncio.sleep(5.0)
        yield slow_rest

    slow_route = respx.post("https://slow.test/v1/responses").mock(
        return_value=httpx.Response(
            200, content=slow_stream(), headers={"content-type": "text/event-stream"}
        )
    )
    fast_body = (
        created_event
        + b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta",'
        b'"delta":"fast-ok"}\n\n'
        + b'event: response.completed\ndata: {"type":"response.completed",'
        b'"response":{"model":"gpt-6.1-sol","usage":'
        b'{"input_tokens":4,"output_tokens":2}}}\n\n'
    )
    fast_route = respx.post("https://fast.test/v1/responses").mock(
        return_value=httpx.Response(
            200, content=fast_body, headers={"content-type": "text/event-stream"}
        )
    )

    client = AsyncClient()
    started = time.monotonic()
    response = await client.post(
        "/v1/responses",
        data=json.dumps({"model": "gpt-6.1-sol", "input": "hi", "stream": True}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )
    elapsed_to_headers = time.monotonic() - started

    assert response.status_code == 200
    body = b"".join([chunk async for chunk in response.streaming_content])
    assert b'"delta":"fast-ok"' in body
    assert b"response.completed" in body
    assert b"slow-ok" not in body
    # Bounded wait: nowhere near the 5s the slow stream needed for content.
    assert elapsed_to_headers < 2.5

    await asyncio.sleep(0.2)  # let the background stream finalizer record the fast hit
    assert slow_route.call_count == 1
    assert fast_route.call_count == 1
    slow_row = await Account.objects.aget(pk=slow.pk)
    assert slow_row.last_slow_at is not None, "watchdog must flag the account slow"
    log = (
        await RequestLog.objects.filter(account=slow, status_code=502)
        .order_by("-created_at")
        .afirst()
    )
    assert log is not None
    assert "first content" in log.blocked_reason
    fast_log = (
        await RequestLog.objects.filter(account=fast, status_code=200)
        .order_by("-created_at")
        .afirst()
    )
    assert fast_log is not None


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_first_content_watchdog_disabled_keeps_legacy_peek(bridge_settings):
    """Default STREAM_FIRST_CONTENT_TIMEOUT_SECONDS=0 must not change behaviour.

    A known-slow account with a measurably faster alternative still streams as
    before: the short peek window forwards non-content bytes, the account is
    not abandoned and no failover happens.
    """
    import asyncio
    import time

    bridge_settings.BRIDGE = {
        **bridge_settings.BRIDGE,
        "ROUTING_MODE": "priority",
        "STREAM_PEEK_SECONDS": 0.05,
    }
    slow = await Account.objects.acreate(
        name="slow",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://slow.test",
        priority=10,
        ewma_ttft_ms=120000.0,
        stats_samples=5,
    )
    slow.set_credential("sk-slow")
    await slow.asave()
    fast = await Account.objects.acreate(
        name="fast",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://fast.test",
        priority=20,
        ewma_ttft_ms=100.0,
        stats_samples=5,
    )
    fast.set_credential("sk-fast")
    await fast.asave()

    created_event = (
        b'event: response.created\ndata: {"type":"response.created",'
        b'"response":{"model":"gpt-6.1-sol"}}\n\n'
    )
    slow_rest = (
        b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta",'
        b'"delta":"slow-ok"}\n\n'
        b'event: response.completed\ndata: {"type":"response.completed",'
        b'"response":{"model":"gpt-6.1-sol","usage":'
        b'{"input_tokens":1,"output_tokens":1}}}\n\n'
    )

    async def slow_stream():
        yield created_event
        await asyncio.sleep(0.15)
        yield slow_rest

    slow_route = respx.post("https://slow.test/v1/responses").mock(
        return_value=httpx.Response(
            200, content=slow_stream(), headers={"content-type": "text/event-stream"}
        )
    )
    fast_route = respx.post("https://fast.test/v1/responses").mock(
        return_value=httpx.Response(
            200,
            content=b'data: {"type":"response.output_text.delta","delta":"fast-ok"}\n\n',
            headers={"content-type": "text/event-stream"},
        )
    )

    client = AsyncClient()
    started = time.monotonic()
    response = await client.post(
        "/v1/responses",
        data=json.dumps({"model": "gpt-6.1-sol", "input": "hi", "stream": True}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )
    elapsed_to_headers = time.monotonic() - started
    body = b"".join([chunk async for chunk in response.streaming_content])

    assert response.status_code == 200
    assert b"event: response.created" in body
    # Legacy peek window only: headers go out promptly instead of waiting for
    # the (disabled) first-content budget, and the slow account keeps serving.
    assert elapsed_to_headers < 1.0
    # The window closing mid-read no longer truncates: content that arrives
    # after it is still forwarded to the client.
    assert b'"delta":"slow-ok"' in body
    assert b"response.completed" in body
    assert slow_route.call_count == 1
    assert fast_route.call_count == 0, "disabled watchdog must not fail over"

    await asyncio.sleep(0.2)
    slow_row = await Account.objects.aget(pk=slow.pk)
    # The legacy path neither marks the account slow nor logs a 502.
    assert slow_row.last_slow_at is None
    assert not await RequestLog.objects.filter(account=slow, status_code=502).aexists()
    log = (
        await RequestLog.objects.filter(account=slow, status_code=200)
        .order_by("-created_at")
        .afirst()
    )
    assert log is not None
    assert log.blocked_reason == "", "complete stream must not be recorded as truncated"
    assert log.ttft_ms is not None and log.ttft_ms > 0


@pytest.mark.django_db(transaction=True)
@respx.mock
async def test_peek_window_timeout_keeps_streaming_rest(bridge_settings):
    """Regression for the 37% empty/truncated streams: no more early EOF.

    The relay sends a prelude immediately, then stays silent past the peek
    window, then emits its content and ``response.completed``.  Before the fix
    the peek timeout closed the upstream byte stream, so the client received a
    200 with only the prelude and the RequestLog said "stream ended before
    completion".  Now the full stream must arrive and be recorded as complete.
    """
    import asyncio
    import time

    bridge_settings.BRIDGE = {
        **bridge_settings.BRIDGE,
        "ROUTING_MODE": "priority",
        "STREAM_PEEK_SECONDS": 0.05,
    }
    relay = await Account.objects.acreate(
        name="relay",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_NONE,
        base_url="https://relay.test",
        priority=10,
    )
    relay.set_credential("sk-relay")
    await relay.asave()

    prelude = (
        b'event: response.created\ndata: {"type":"response.created",'
        b'"response":{"model":"gpt-6.1-sol"}}\n\n'
    )
    tail = (
        b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta",'
        b'"delta":"after-peek-window"}\n\n'
        b'event: response.completed\ndata: {"type":"response.completed",'
        b'"response":{"model":"gpt-6.1-sol","usage":'
        b'{"input_tokens":3,"output_tokens":2}}}\n\n'
    )

    async def relay_stream():
        yield prelude
        # First content arrives after BRIDGE_STREAM_PEEK_SECONDS (0.05s).
        await asyncio.sleep(0.3)
        yield tail

    respx.post("https://relay.test/v1/responses").mock(
        return_value=httpx.Response(
            200, content=relay_stream(), headers={"content-type": "text/event-stream"}
        )
    )

    client = AsyncClient()
    started = time.monotonic()
    response = await client.post(
        "/v1/responses",
        data=json.dumps({"model": "gpt-6.1-sol", "input": "hi", "stream": True}),
        content_type="application/json",
        headers={"x-bridge-token": "test-token"},
    )
    body = b"".join([chunk async for chunk in response.streaming_content])
    elapsed = time.monotonic() - started

    assert response.status_code == 200
    assert prelude in body
    assert b'"delta":"after-peek-window"' in body  # old bug: lost after peek
    assert b"response.completed" in body  # old bug: lost after peek
    assert elapsed < 2.0  # bounded: not the old ~12s empty/truncated pattern

    await asyncio.sleep(0.2)  # let the background stream finalizer record usage
    log = (
        await RequestLog.objects.filter(account=relay).order_by("-created_at").afirst()
    )
    assert log is not None
    assert log.status_code == 200
    assert log.blocked_reason == "", (
        f"stream must not be recorded as truncated: {log.blocked_reason!r}"
    )
    assert log.ttft_ms is not None and log.ttft_ms > 0
    assert log.output_tokens == 2
