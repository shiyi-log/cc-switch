"""HTTP views: the Anthropic-compatible proxy plus a small status API."""

from __future__ import annotations

import asyncio
import gzip
import hmac
import json
import zlib
import logging
import time
import uuid
from decimal import Decimal

import httpx
from asgiref.sync import sync_to_async
from django.conf import settings
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from .models import Account, RequestLog
from .ccswitch import enqueue_mirror, provider_api_key
from .metrics import update_account_stats
from .http_client import async_client, reset_async_client
from .official import refresh_official_quotas
from .probe import probe_account, refresh_stale_probes
from .quotas import (
    apply_header_usage,
    available_accounts,
    mark_failure,
    record_budget_spend,
    release_account,
    reserve_next_account,
)
from .upstream import (
    SSEUsageParser,
    build_upstream_headers,
    calculate_cost,
    looks_like_encrypted_content_error,
    normalize_codex_reasoning_effort,
    prepare_codex_body,
    strip_encrypted_content,
    upstream_url,
)

logger = logging.getLogger("bridge")

RETRYABLE_STATUS = {401, 403, 408, 429, 500, 502, 503, 504}


class StreamRejected(Exception):
    """Upstream started a stream but immediately reported a failure event."""


# Conversations carry provider-bound ``encrypted_content`` blobs.  The bridge
# keeps two small in-process caches (uvicorn runs with a single worker):
#
# * session -> account affinity, so a conversation keeps talking to the account
#   that produced its encrypted state;
# * sessions that already needed an encrypted-content strip, so later turns are
#   stripped proactively instead of paying a failed attempt each time.
_SESSION_AFFINITY_TTL = 1800.0
_ENCRYPTED_SESSION_TTL = 3600.0
_session_accounts: dict[str, tuple[str, float]] = {}
_encrypted_sessions: dict[str, float] = {}

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "content-encoding",
}


# ---------------------------------------------------------------------------
# Quota refresh (never on the request path)
# ---------------------------------------------------------------------------
_quota_refresh_task: asyncio.Task | None = None
_next_quota_refresh_at = 0.0


async def _refresh_quotas_now() -> None:
    try:
        await refresh_official_quotas()
    except asyncio.CancelledError:
        raise
    except Exception:  # pragma: no cover - defensive
        logger.exception("official quota refresh failed")
    try:
        await refresh_stale_probes()
    except asyncio.CancelledError:
        raise
    except Exception:  # pragma: no cover - defensive
        logger.exception("quota probe refresh failed")


def _refresh_task_done(task: asyncio.Task) -> None:
    global _quota_refresh_task
    if _quota_refresh_task is task:
        _quota_refresh_task = None
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:  # pragma: no cover - defensive
        logger.warning("background quota refresh failed: %s", exc)


def _refresh_quotas_background() -> None:
    """Refresh stale quota data without blocking the request being routed.

    A stale balance endpoint used to be awaited before every request (up to the
    probe timeout, 8s by default, serialised by a lock).  The refreshers are
    cheap when nothing is stale and routing falls back to the last known usage;
    the next requests route before the refresh finishes.
    """
    global _quota_refresh_task, _next_quota_refresh_at
    now = time.monotonic()
    if now < _next_quota_refresh_at:
        return
    if _quota_refresh_task is not None and not _quota_refresh_task.done():
        return
    _next_quota_refresh_at = now + float(
        settings.BRIDGE.get("QUOTA_CHECK_INTERVAL_SECONDS", 5)
    )
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # pragma: no cover - no loop means no proxy request
        return
    _quota_refresh_task = loop.create_task(_refresh_quotas_now())
    _quota_refresh_task.add_done_callback(_refresh_task_done)


async def _refresh_quota_sources() -> None:
    if settings.BRIDGE.get("QUOTA_REFRESH_IN_BACKGROUND", True):
        _refresh_quotas_background()
    else:  # tests / deterministic scenarios keep the synchronous behaviour
        await _refresh_quotas_now()


def _timing_header(timings: dict) -> str:
    return ",".join(f"{name}={value:.1f}ms" for name, value in timings.items())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _looks_like_wedged_connector(exc: Exception) -> bool:
    """True for the "all connection attempts failed" state of a stale client."""
    return "all connection attempts failed" in str(exc).lower()


def _error(status: int, error_type: str, message: str) -> JsonResponse:
    return JsonResponse(
        {"type": "error", "error": {"type": error_type, "message": message}}, status=status
    )


def _authorized(request) -> bool:
    if settings.BRIDGE.get("ALLOW_LOCALHOST_UNAUTH") and request.META.get(
        "REMOTE_ADDR"
    ) in ("127.0.0.1", "::1"):
        return True
    token = settings.BRIDGE.get("TOKEN") or ""
    if not token:
        return False
    provided = [request.headers.get("x-bridge-token")]
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        provided.append(authorization[7:])
    provided.append(request.headers.get("x-api-key"))
    return any(value and hmac.compare_digest(value, token) for value in provided)


def _decode_body(body: bytes, encoding: str) -> bytes:
    """Decompress a request body before parsing/forwarding it upstream."""
    encoding = (encoding or "").strip().lower()
    if not encoding or encoding == "identity":
        return body
    if encoding in ("gzip", "x-gzip"):
        return gzip.decompress(body)
    if encoding == "deflate":
        return zlib.decompress(body)
    if encoding == "zstd":
        import zstandard

        return zstandard.ZstdDecompressor().decompress(
            body, max_output_size=64 * 1024 * 1024
        )
    raise ValueError(f"unsupported content-encoding: {encoding}")


async def _read_body(request) -> bytes:
    # ASGIHandler buffers the request body before invoking the view, so the
    # synchronous ``body`` property is safe (and replayable) here.
    return _decode_body(request.body, request.headers.get("content-encoding", ""))


def _protocols_for_path(path: str) -> list[str] | None:
    if path == "messages" or path.startswith("messages/"):
        return [Account.PROTOCOL_ANTHROPIC]
    if path.startswith("responses") or path.startswith("chat/completions"):
        # Official ChatGPT account first, third-party OpenAI-compatible fallback.
        return [Account.PROTOCOL_CODEX, Account.PROTOCOL_OPENAI]
    return None


def _session_key(request) -> str:
    """Stable per-conversation key used for account affinity."""
    for header in ("session_id", "conversation_id"):
        value = request.headers.get(header)
        if value:
            return f"{header}:{value}"
    return ""


def _prune_session_cache(cache: dict, now: float) -> None:
    if len(cache) <= 512:
        return
    for key, value in list(cache.items()):
        expires = value[1] if isinstance(value, tuple) else value
        if expires < now:
            cache.pop(key, None)


def _session_preferred_account(session_key: str) -> str:
    if not session_key:
        return ""
    entry = _session_accounts.get(session_key)
    if not entry:
        return ""
    account_id, expires = entry
    if expires < time.monotonic():
        _session_accounts.pop(session_key, None)
        return ""
    return str(account_id)


def _remember_session_account(session_key: str, account_id) -> None:
    if not session_key:
        return
    now = time.monotonic()
    _prune_session_cache(_session_accounts, now)
    _session_accounts[session_key] = (str(account_id), now + _SESSION_AFFINITY_TTL)


def _session_needs_strip(session_key: str) -> bool:
    if not session_key:
        return False
    entry = _encrypted_sessions.get(session_key)
    if not entry:
        return False
    if entry < time.monotonic():
        _encrypted_sessions.pop(session_key, None)
        return False
    return True


def _remember_encrypted_session(session_key: str) -> None:
    if not session_key:
        return
    now = time.monotonic()
    _prune_session_cache(_encrypted_sessions, now)
    _encrypted_sessions[session_key] = now + _ENCRYPTED_SESSION_TTL


def _strip_encrypted(payload: dict, body: bytes) -> tuple[bytes, dict, int]:
    """Strip provider-bound encrypted content; returns (body, payload, removed)."""
    stripped_body, removed = strip_encrypted_content(body)
    if not removed:
        return body, payload, 0
    try:
        stripped_payload = json.loads(stripped_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body, payload, 0
    if not isinstance(stripped_payload, dict):
        return body, payload, 0
    return stripped_body, stripped_payload, removed


def _temp_block_model(account_id, model: str, seconds: int = 60) -> None:
    account = Account.objects.filter(pk=account_id).first()
    if account is None or not model:
        return
    blocks = dict(account.model_block_until or {})
    blocks[model] = int(time.time()) + seconds
    account.model_block_until = blocks
    account.save(update_fields=["model_block_until"])


def _looks_overloaded(message: str) -> bool:
    lowered = (message or "").lower()
    return any(
        marker in lowered
        for marker in ("overload", "at capacity", "server_is_overloaded", "try again later")
    )


def _block_model(account_id, model: str) -> None:
    account = Account.objects.filter(pk=account_id).first()
    if account is None or not model:
        return
    blocked = list(account.blocked_models or [])
    if model not in blocked:
        blocked.append(model)
        account.blocked_models = blocked
        account.save(update_fields=["blocked_models"])


# ---------------------------------------------------------------------------
# First-content watchdog (bounded wait on a known-slow channel)
# ---------------------------------------------------------------------------
def _recently_slow(account: Account, now=None) -> bool:
    """True when the account was flagged slow within the penalty window."""
    if not account.last_slow_at:
        return False
    penalty = int(settings.BRIDGE.get("SLOW_PENALTY_SECONDS", 600))
    now = now or timezone.now()
    return (now - account.last_slow_at).total_seconds() < penalty


def _account_looks_slow(account: Account) -> bool:
    """True when fresh measurements say the channel is currently degraded."""
    if _recently_slow(account):
        return True
    slow_ttft = float(settings.BRIDGE.get("SLOW_TTFT_MS", 10000))
    return bool(account.ewma_ttft_ms and account.ewma_ttft_ms > slow_ttft)


def _mark_slow_now(account_id) -> None:
    """Flag the account as recently slow so routing avoids it immediately."""
    Account.objects.filter(pk=account_id).update(last_slow_at=timezone.now())


async def _first_content_budget(
    account: Account,
    excluded_pks,
    protocols: list[str] | None,
    model: str,
) -> float | None:
    """Seconds to wait for the first content event before failing over.

    The watchdog only applies when the selected account measurably looks slow
    *and* a clearly faster healthy alternative is routable: a healthy request is
    never aborted early and the last remaining candidate is never wasted.
    ``None`` means "keep waiting for the upstream" (the pre-watchdog
    behaviour); the disabled/non-applicable paths return before touching the
    database.
    """
    timeout = float(settings.BRIDGE.get("STREAM_FIRST_CONTENT_TIMEOUT_SECONDS", 0) or 0)
    if timeout <= 0:
        return None
    # Official Codex streams are buffered until completion; no watchdog there.
    if account.protocol == Account.PROTOCOL_CODEX:
        return None
    if not _account_looks_slow(account):
        return None

    excluded = set(excluded_pks or ())
    excluded.add(account.pk)
    alternatives = await sync_to_async(available_accounts)(
        protocols=protocols, model=model
    )
    fastest_alt = min(
        (
            float(alternative.ewma_ttft_ms)
            for alternative in alternatives
            if alternative.pk not in excluded
            and alternative.stats_samples
            and alternative.ewma_ttft_ms
        ),
        default=None,
    )
    if not fastest_alt or fastest_alt <= 0:
        # No measured healthy alternative: waiting is the only safe option.
        return None

    current = float(account.ewma_ttft_ms) if account.ewma_ttft_ms else None
    factor = float(settings.BRIDGE.get("STREAM_FIRST_CONTENT_FACTOR", 2.0))
    recent_slow = _recently_slow(account)
    if current is not None:
        if current <= fastest_alt:
            return None
        # "Clearly slower": several times the best alternative, or a fresh
        # slow marker (the EWMA may be stale/missing after a bad spike).
        if current <= fastest_alt * factor and not recent_slow:
            return None
    elif not recent_slow:
        return None

    floor = float(settings.BRIDGE.get("STREAM_FIRST_CONTENT_MIN_SECONDS", 15))
    budget = max(floor, min(timeout, (fastest_alt / 1000.0) * factor))
    if budget <= 0:
        return None
    logger.info(
        "first-content watchdog for %s: budget %.2fs (ewma %sms, fastest alternative %sms)",
        account.name,
        budget,
        f"{current:.0f}" if current else "?",
        f"{fastest_alt:.0f}",
    )
    return budget


def _extract_error_message(content: bytes) -> str:
    try:
        payload = json.loads(content)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return content.decode("utf-8", "replace")[:500]
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error)[:500]
    return str(payload)[:500]


def _copy_headers(response: httpx.Response) -> dict[str, str]:
    return {
        key: value
        for key, value in response.headers.items()
        if key.lower() not in HOP_BY_HOP
        and key.lower() != "content-type"
        and not key.lower().startswith("access-control-")
    }


async def _close(response: httpx.Response) -> None:
    """Return an upstream response's connection to the shared pool."""
    try:
        await response.aclose()
    except Exception:  # pragma: no cover - defensive
        logger.debug("failed to close upstream response", exc_info=True)


def _log_request(**fields) -> None:
    account = fields.get("account")
    if account is not None:
        fields.setdefault("account_name", account.name)
        fields.setdefault("channel", account.channel)
        fields.setdefault("tier", account.tier)
        fields.setdefault("base_url", account.base_url)
    RequestLog.objects.create(**fields)
    status_code = fields.get("status_code")
    # Only client-visible successes belong in CC Switch's usage statistics, and
    # the SQLite attribution runs in a worker thread: polling CC Switch's DB on
    # the request thread used to add up to 4s per attempt (and per log write).
    if account is None or status_code is None or status_code >= 400:
        return
    try:
        enqueue_mirror(
            account,
            request_id=fields.get("request_id", ""),
            path=fields.get("path", ""),
            model=fields.get("model", ""),
            status_code=status_code,
            error_message=fields.get("blocked_reason", ""),
            input_tokens=fields.get("input_tokens", 0),
            output_tokens=fields.get("output_tokens", 0),
            cost_usd=fields.get("cost_usd"),
            duration_ms=fields.get("duration_ms"),
            ttft_ms=fields.get("ttft_ms"),
            created_at=int(time.time()),
        )
    except Exception:  # pragma: no cover - defensive
        logger.exception("failed to enqueue CC Switch mirror")


async def _record(
    account: Account,
    *,
    request_id: str,
    path: str,
    model: str,
    status_code: int,
    usage: dict | None,
    started: float,
    ttft_ms: float | None = None,
    blocked_reason: str = "",
) -> None:
    usage = usage or {}
    duration_ms = int((time.monotonic() - started) * 1000)
    ttft = int(ttft_ms) if ttft_ms is not None else None
    output_tokens = int(usage.get("output_tokens") or 0)
    tps = None
    if output_tokens and ttft is not None and duration_ms > ttft:
        tps = output_tokens / max(0.001, (duration_ms - ttft) / 1000.0)
    cost = await sync_to_async(calculate_cost)(model, usage)
    if cost is None and account.quota_mode == Account.QUOTA_BUDGET:
        logger.warning("no ModelPrice for %r: budget spend was not recorded", model)
    if cost is not None and account.quota_mode == Account.QUOTA_BUDGET:
        await sync_to_async(record_budget_spend)(account, cost)
    total_tokens = sum(
        int(usage.get(key) or 0)
        for key in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        )
    )
    await sync_to_async(update_account_stats)(
        account.pk,
        ttft_ms=ttft,
        duration_ms=duration_ms,
        total_tokens=total_tokens,
        output_tokens=output_tokens,
        cost_usd=cost,
        success=True,
    )
    await sync_to_async(_log_request)(
        account=account,
        request_id=request_id,
        path=path,
        model=model,
        status_code=status_code,
        blocked_reason=blocked_reason,
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
        cache_write_tokens=int(usage.get("cache_creation_input_tokens") or 0),
        cost_usd=cost,
        duration_ms=duration_ms,
        ttft_ms=ttft,
        tps=tps,
    )


async def _send(account: Account, request, body: bytes, path: str) -> httpx.Response:
    client = async_client()
    url = upstream_url(account, path)
    if request.META.get("QUERY_STRING"):
        url = f"{url}?{request.META['QUERY_STRING']}"
    headers = build_upstream_headers(account, request.headers)
    timeout = httpx.Timeout(
        float(settings.BRIDGE.get("TIMEOUT_SECONDS", 600)),
        connect=float(settings.BRIDGE.get("CONNECT_TIMEOUT_SECONDS", 20)),
    )
    upstream_request = client.build_request(
        request.method, url, headers=headers, content=body, timeout=timeout
    )
    return await client.send(upstream_request, stream=True)


# ---------------------------------------------------------------------------
# Proxy
# ---------------------------------------------------------------------------
@csrf_exempt
async def proxy(request, path: str):
    if not _authorized(request):
        return _error(401, "authentication_error", "Invalid or missing bridge token")

    # Never forward transport probes to paid upstreams.
    if request.headers.get("upgrade", "").lower() == "websocket":
        return HttpResponse(status=426)
    if request.method in ("GET", "HEAD") and path.strip("/") in ("", "v1"):
        return JsonResponse({"ok": True, "service": "cc-switch-bridge"})

    body = await _read_body(request)
    try:
        payload = json.loads(body) if body else {}
    except json.JSONDecodeError:
        return _error(400, "invalid_request_error", "Request body is not valid JSON")
    if not isinstance(payload, dict):
        return _error(400, "invalid_request_error", "Request body must be a JSON object")

    model = str(payload.get("model") or "")
    wants_stream = bool(payload.get("stream"))
    protocols = _protocols_for_path(path)
    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
    started = time.monotonic()
    path_only = f"/v1/{path}"
    session_key = _session_key(request)

    # A conversation that already lost its encrypted reasoning history keeps
    # sending the same unverifiable blobs; strip them up front for later turns.
    encrypted_stripped = False
    if _session_needs_strip(session_key):
        body, payload, stripped = _strip_encrypted(payload, body)
        if stripped:
            encrypted_stripped = True
            model = str(payload.get("model") or model)
            logger.info(
                "proactively stripped %s encrypted content item(s) for session %s",
                stripped,
                session_key,
            )

    # Multi-agent (sub-agent) payloads are encrypted by the provider that
    # created them; replaying them to another account always fails hydration.
    # Drop them up front so a conversation keeps working across accounts.
    if (
        not encrypted_stripped
        and b'"agent_message"' in body
        and b'"encrypted_content"' in body
    ):
        body, payload, stripped = _strip_encrypted(payload, body)
        if stripped:
            encrypted_stripped = True
            model = str(payload.get("model") or model)
            _remember_encrypted_session(session_key)
            logger.info(
                "proactively stripped %s encrypted sub-agent payload(s) for session %s",
                stripped,
                session_key,
            )

    # Refresh quota sources in the background; routing uses the last known
    # values so a stale balance endpoint can no longer block a request.
    await _refresh_quota_sources()
    timings: dict[str, float] = {
        "prep": round((time.monotonic() - started) * 1000.0, 1)
    }

    max_attempts = max(1, int(settings.BRIDGE.get("MAX_ATTEMPTS", 3)))
    round_delay = float(settings.BRIDGE.get("RETRY_ROUND_DELAY", 0.5))
    failover_budget = float(settings.BRIDGE.get("MAX_FAILOVER_SECONDS", 60))
    failover_deadline = (
        time.monotonic() + failover_budget if failover_budget > 0 else None
    )
    attempts = 0
    round_no = 0
    forced_ignore_cooldown = False
    round_excluded: set = set()
    always_excluded: set = set()
    if not wants_stream:
        # Official Codex only supports streaming responses; skip it for
        # non-streaming calls (e.g. remote compaction).
        always_excluded = set(
            await sync_to_async(
                lambda: list(
                    Account.objects.filter(
                        tier=Account.TIER_OFFICIAL,
                        protocol=Account.PROTOCOL_CODEX,
                    ).values_list("pk", flat=True)
                )
            )()
        )
    last_error_message = ""
    last_error_status = None
    last_error_content = b""
    last_error_type = "application/json"

    while attempts < max_attempts:
        if (
            attempts
            and failover_deadline is not None
            and time.monotonic() >= failover_deadline
        ):
            logger.warning(
                "failover budget %.0fs exhausted for %s after %s attempt(s)",
                failover_budget,
                request_id,
                attempts,
            )
            break
        reserve_started = time.monotonic()
        account = await sync_to_async(reserve_next_account)(
            round_excluded | always_excluded,
            protocols=protocols,
            model=model,
            ignore_cooldown=round_no > 0,
            preferred_account_id=_session_preferred_account(session_key),
        )
        timings.setdefault(
            "reserve", round((time.monotonic() - reserve_started) * 1000.0, 1)
        )
        if account is None:
            if attempts == 0 and not forced_ignore_cooldown:
                # Everyone may be in a short pool cooldown; try one bypass
                # pass before declaring the whole pool unavailable.
                forced_ignore_cooldown = True
                round_no += 1
                continue
            if attempts == 0:
                break
            # All accounts in this round failed; start another round until the
            # global attempt budget is exhausted. Quota-exhausted accounts are
            # still filtered out, so this cannot loop forever on dead quota.
            remaining = await sync_to_async(available_accounts)(
                protocols=protocols,
                model=model,
                ignore_cooldown=True,
                preferred_account_id=_session_preferred_account(session_key),
            )
            if not remaining:
                break
            round_no += 1
            round_excluded.clear()
            await asyncio.sleep(round_delay)
            continue
        attempts += 1
        round_excluded.add(account.pk)
        handed_off = False
        try:
            if account.cc_provider_id and account.auth_type == Account.AUTH_API_KEY:
                fresh_key = await sync_to_async(provider_api_key)(
                    account.cc_provider_id
                )
                if fresh_key and fresh_key != account.credential_plain:
                    account.set_credential(fresh_key)
                    await sync_to_async(account.save)(update_fields=["credential"])
                    logger.info("credential refreshed for %s", account.name)
            forward_body = body
            if account.protocol == Account.PROTOCOL_CODEX:
                forward_body = prepare_codex_body(body)
            else:
                forward_body = normalize_codex_reasoning_effort(body)
            send_started = time.monotonic()
            try:
                response = await _send(account, request, forward_body, path_only)
            except Exception as exc:  # noqa: BLE001 - network failures are retried
                logger.warning("upstream request failed for %s: %s", account.name, exc)
                last_error_message = str(exc)
                if _looks_like_wedged_connector(exc):
                    # The pooled client (not the upstream) is broken; recreate it
                    # so the next attempt/request can actually connect again.
                    try:
                        await reset_async_client(str(exc))
                    except Exception:  # pragma: no cover - defensive
                        logger.exception("failed to reset shared HTTP client")
                if account.protocol != Account.PROTOCOL_CODEX:
                    await sync_to_async(mark_failure)(account.pk, str(exc))
                await sync_to_async(_log_request)(
                    account=account,
                    request_id=request_id,
                    path=path_only,
                    model=model,
                    status_code=None,
                    blocked_reason=f"transport: {exc}",
                )
                continue

            timings.setdefault(
                "upstream", round((time.monotonic() - send_started) * 1000.0, 1)
            )
            try:
                await sync_to_async(apply_header_usage)(account, response.headers)
            except Exception:  # pragma: no cover - defensive
                logger.exception("failed to persist quota headers")

            if response.status_code < 400:
                # Bounded first-content wait when this account is known-slow and
                # a clearly faster healthy alternative is routable right now.
                first_content_budget = await _first_content_budget(
                    account,
                    round_excluded | always_excluded | {account.pk},
                    protocols,
                    model,
                )
                try:
                    result = await _success(
                        account,
                        response,
                        request,
                        path_only,
                        request_id,
                        model,
                        started,
                        wants_stream,
                        timings,
                        first_content_budget=first_content_budget,
                        hold_for_encrypted=(
                            not encrypted_stripped
                            and b'"encrypted_content"' in body
                        ),
                    )
                except StreamRejected as exc:
                    last_error_message = str(exc)
                    last_error_status = 502
                    if (
                        not encrypted_stripped
                        and looks_like_encrypted_content_error(last_error_message)
                    ):
                        new_body, new_payload, removed = _strip_encrypted(payload, body)
                        if removed:
                            body, payload = new_body, new_payload
                            encrypted_stripped = True
                            _remember_encrypted_session(session_key)
                            round_excluded.discard(account.pk)
                            logger.warning(
                                "stripped %s encrypted content item(s) after %s rejection; retrying",
                                removed,
                                account.name,
                            )
                            await sync_to_async(_log_request)(
                                account=account,
                                request_id=request_id,
                                path=path_only,
                                model=model,
                                status_code=502,
                                blocked_reason=f"stripped encrypted content: {last_error_message}",
                            )
                            continue
                    if account.protocol == Account.PROTOCOL_CODEX:
                        # Official overload: stop paying the failed peek on every
                        # new request for a short while, then try it again.
                        bench = int(
                            settings.BRIDGE.get(
                                "OFFICIAL_OVERLOAD_COOLDOWN_SECONDS", 30
                            )
                        )
                        if bench > 0 and _looks_overloaded(last_error_message):
                            await sync_to_async(_temp_block_model)(
                                account.pk, model, bench
                            )
                    else:
                        await sync_to_async(mark_failure)(account.pk, str(exc), 502)
                    await sync_to_async(_log_request)(
                        account=account,
                        request_id=request_id,
                        path=path_only,
                        model=model,
                        status_code=502,
                        blocked_reason=str(exc),
                    )
                    continue
                # Streaming responses release the account in their generator.
                _remember_session_account(session_key, account.pk)
                handed_off = isinstance(result, StreamingHttpResponse)
                return result

            content = await response.aread()
            status_code = response.status_code
            message = _extract_error_message(content)
            if status_code and status_code >= 400:
                logger.warning(
                    "upstream %s from %s: %s",
                    status_code,
                    account.name,
                    content[:1500].decode("utf-8", "replace"),
                )
            last_error_message = message
            await _close(response)

            model_unavailable = status_code == 404 and "model" in message.lower()
            if model_unavailable and model:
                await sync_to_async(_block_model)(account.pk, model)
            # Any upstream error is channel-specific as far as we are concerned:
            # try the next account instead of surfacing it immediately.
            retryable = status_code >= 400
            last_error_status = status_code
            last_error_content = content
            last_error_type = response.headers.get("content-type", "application/json")

            # Provider-bound encrypted state that this account cannot verify:
            # drop the blobs and retry instead of walking the whole failover
            # chain with the same poisoned conversation.
            if (
                retryable
                and not encrypted_stripped
                and looks_like_encrypted_content_error(message)
            ):
                new_body, new_payload, removed = _strip_encrypted(payload, body)
                if removed:
                    body, payload = new_body, new_payload
                    encrypted_stripped = True
                    _remember_encrypted_session(session_key)
                    round_excluded.discard(account.pk)
                    logger.warning(
                        "stripped %s encrypted content item(s) after %s rejection; retrying",
                        removed,
                        account.name,
                    )
                    await sync_to_async(_log_request)(
                        account=account,
                        request_id=request_id,
                        path=path_only,
                        model=model,
                        status_code=status_code,
                        blocked_reason=f"stripped encrypted content: {message}",
                    )
                    continue

            if retryable and account.protocol != Account.PROTOCOL_CODEX:
                await sync_to_async(mark_failure)(account.pk, message, status_code)
            await sync_to_async(_log_request)(
                account=account,
                request_id=request_id,
                path=path_only,
                model=model,
                status_code=status_code,
                blocked_reason=message,
            )

            if not retryable:
                headers = _copy_headers(response)
                if timings:
                    headers["X-Bridge-Timing"] = _timing_header(timings)
                return HttpResponse(
                    content,
                    status=status_code,
                    content_type=response.headers.get("content-type", "application/json"),
                    headers=headers,
                )
        finally:
            if not handed_off:
                await sync_to_async(release_account)(account.pk)

    if last_error_status is not None and last_error_content:
        headers = {"X-Bridge-Timing": _timing_header(timings)} if timings else {}
        return HttpResponse(
            last_error_content,
            status=last_error_status,
            content_type=last_error_type,
            headers=headers,
        )

    account_query = Account.objects.filter(enabled=True)
    if protocols:
        account_query = account_query.filter(protocol__in=protocols)
    total = await sync_to_async(account_query.count)()
    if total == 0:
        return _error(
            503,
            "overloaded_error",
            "No enabled upstream account is configured for protocols "
            f"{protocols or 'any'}",
        )
    now = timezone.now()
    cooling = await sync_to_async(
        lambda: Account.objects.filter(
            enabled=True, cooldown_until__gt=now
        ).count()
    )()
    if total and cooling == total:
        response = _error(
            429,
            "rate_limit_error",
            "All upstream channels are cooling down; retry shortly",
        )
        response["Retry-After"] = "3"
        return response
    return _error(
        429,
        "rate_limit_error",
        "All upstream accounts are at or beyond their 5% reserve"
        + (f" (last error: {last_error_message})" if last_error_message else ""),
    )


def _discard_peek_task(task: asyncio.Task | None) -> None:
    """Cancel or reap a pending ``anext`` task without leaking its exception."""
    if task is None:
        return
    if task.done():
        if not task.cancelled():
            task.exception()  # mark a stored exception as retrieved
        return
    task.cancel()


def _resume_stream(iterator, pending: asyncio.Task | None):
    """Continue a stream after the peek window expired with a read in flight.

    The in-flight ``anext`` is deliberately left *pending*: cancelling it would
    close httpx's async byte stream and silently truncate the response (the
    client got a 200 with a prelude and premature EOF, and Codex retried the
    whole request).  The wrapper drains that read first, then keeps iterating
    normally.  ``None`` means no read was in flight, so the original iterator is
    returned untouched.
    """
    if pending is None:
        return iterator

    async def resumed():
        try:
            try:
                chunk = await asyncio.shield(pending)
            except asyncio.CancelledError:
                if pending.cancelled():
                    return
                raise
            except StopAsyncIteration:
                return
            except Exception:  # noqa: BLE001 - upstream error ends the stream
                logger.debug("pending peek read failed", exc_info=True)
                return
            if chunk is not None:
                yield chunk
            async for chunk in iterator:
                yield chunk
        finally:
            # Caller stopped early (client disconnect): don't leave a read open.
            _discard_peek_task(pending)

    return resumed()


async def _peek_stream(
    parser: SSEUsageParser,
    response,
    timeout: float | None = None,
    content_deadline: float | None = None,
    wait_for_content: bool = False,
):
    """Buffer briefly to catch immediate failures, then start forwarding.

    The bridge used to keep reading until a *content* event showed up, which
    could hold reasoning/keepalive events for up to 20s even though the upstream
    was already streaming.  Now bytes are forwarded after a short configurable
    window (``BRIDGE_STREAM_PEEK_SECONDS``), still catching errors that arrive
    immediately at the start of the stream.

    ``content_deadline`` (first-content watchdog) is an absolute ``loop.time()``
    value: buffer until the first *content* event or that deadline, whichever
    comes first.  Reaching the deadline without any content returns
    ``rejected=True`` so the caller can fail over to a faster account.  Error
    and end-of-stream events still short-circuit immediately.

    A read that is still in flight when either deadline expires is never
    cancelled for the forwarding path: it is handed to the returned iterator,
    which drains it before continuing, so no upstream bytes are lost. Watchdog
    rejection and error/end paths may cancel the read (the response is closed
    anyway).
    """
    if timeout is None:
        timeout = float(settings.BRIDGE.get("STREAM_PEEK_SECONDS", 2.0))
    buffered: list[bytes] = []
    total = 0
    iterator = response.aiter_bytes()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, timeout)
    watchdog = content_deadline is not None
    while True:
        remaining = (content_deadline if watchdog else deadline) - loop.time()
        if remaining <= 0:
            if watchdog:
                # Budget exhausted without first content: fail over.
                return buffered, False, parser.first_content_at is None, iterator
            return buffered, False, bool(parser.error_message), iterator
        # Keep the in-flight read as a task: a bare ``wait_for`` would cancel it
        # and close the response stream, losing everything the upstream had not
        # sent yet.
        pending = asyncio.ensure_future(iterator.__anext__())
        try:
            chunk = await asyncio.wait_for(asyncio.shield(pending), remaining)
        except StopAsyncIteration:
            return buffered, True, bool(parser.error_message), iterator
        except asyncio.TimeoutError:
            if watchdog:
                _discard_peek_task(pending)
                return buffered, False, parser.first_content_at is None, iterator
            return buffered, False, bool(parser.error_message), _resume_stream(
                iterator, pending
            )
        except asyncio.CancelledError:
            _discard_peek_task(pending)
            raise
        parser.feed(chunk)
        buffered.append(chunk)
        total += len(chunk)
        if parser.error_message:
            return buffered, False, True, iterator
        if parser.first_content_at is not None:
            return buffered, False, False, iterator
        if wait_for_content:
            # Hold the stream until real content (or a rejection/end) so an
            # encrypted-state rejection can still be stripped and retried.
            if total >= 8 * 1024 * 1024:
                return buffered, False, True, iterator
            continue
        if total >= 65536:
            return buffered, False, False, iterator


async def _buffer_stream(
    parser: SSEUsageParser,
    response,
    max_bytes: int = 64 * 1024 * 1024,
    idle: float = 120.0,
    timeout: float | None = None,
    stop_at_content: bool = False,
    stop_after_events: int = 0,
):
    """Buffer up to `timeout` seconds; then let the caller stream the rest."""
    chunks: list[bytes] = []
    total = 0
    iterator = response.aiter_bytes()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout if timeout else None
    while True:
        wait = idle
        if deadline is not None:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return b"".join(chunks), iterator, False
            wait = min(wait, remaining)
        try:
            chunk = await asyncio.wait_for(iterator.__anext__(), wait)
        except StopAsyncIteration:
            parser.finish()
            return b"".join(chunks), iterator, True
        except asyncio.TimeoutError:
            if deadline is not None and loop.time() >= deadline:
                return b"".join(chunks), iterator, False
            raise StreamRejected("upstream stream timed out")
        parser.feed(chunk)
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise StreamRejected("upstream stream too large to buffer")
        if parser.error_message:
            # Fail over now instead of waiting out the validation window.
            return b"".join(chunks), iterator, False
        if stop_at_content and parser.first_content_at is not None:
            return b"".join(chunks), iterator, False
        if stop_after_events and parser.events >= stop_after_events:
            return b"".join(chunks), iterator, False


async def _finalize_stream(
    account,
    response,
    request_id,
    path,
    model,
    usage,
    first_content_at,
    started,
    status_code,
    completed=True,
):
    try:
        await _close(response)
        reason = ""
        final_status = status_code
        if not completed:
            # The upstream closed the stream without a ``response.completed``
            # event.  Record it for diagnosis even when the client already got
            # a 200 (a third-party relay can truncate mid-stream); official
            # capacity errors additionally fail the request so the next one
            # falls back to third parties.
            reason = "stream ended before completion"
            if account.protocol == Account.PROTOCOL_CODEX and not usage:
                # Official capacity errors look like a truncated stream with no
                # usage. Bench it briefly (pool cooldown ~5s) so an immediate
                # retry falls back to third parties, while the next new request
                # still tries the official account first.
                final_status = 502
            else:
                logger.warning(
                    "upstream stream for %s ended before response.completed "
                    "(request %s, model %s)",
                    account.name,
                    request_id,
                    model,
                )
        await _record(
            account,
            request_id=request_id,
            path=path,
            model=model,
            status_code=final_status,
            blocked_reason=reason,
            usage=usage,
            started=started,
            ttft_ms=(
                (first_content_at - started) * 1000 if first_content_at else None
            ),
        )
    except Exception:  # pragma: no cover - defensive
        logger.exception("stream finalizer failed")
    finally:
        await sync_to_async(release_account)(account.pk)


async def _success(
    account,
    response,
    request,
    path,
    request_id,
    model,
    started,
    wants_stream=False,
    timings: dict | None = None,
    first_content_budget: float | None = None,
    hold_for_encrypted: bool = False,
):
    content_type = response.headers.get("content-type", "application/json")
    upstream_is_sse = "text/event-stream" in content_type.lower()
    headers = _copy_headers(response)
    timings = timings if timings is not None else {}

    def finish(result):
        if timings:
            result["X-Bridge-Timing"] = _timing_header(timings)
            if settings.BRIDGE.get("TIMING_LOG"):
                logger.info("bridge timing %s: %s", request_id, _timing_header(timings))
        return result

    # Official Codex returns SSE with an application/json content-type.
    is_stream = wants_stream or "text/event-stream" in content_type
    if is_stream and account.protocol == Account.PROTOCOL_CODEX:
        # Official streams can be truncated mid-response when overloaded.
        # Buffer until response.completed so a truncated stream can be retried
        # on another provider before anything reaches Codex.
        content_type = "text/event-stream"
        parser = SSEUsageParser()
        buffer_started = time.monotonic()
        body, iterator, ended = await _buffer_stream(parser, response)
        timings.setdefault(
            "official_buffer", round((time.monotonic() - buffer_started) * 1000.0, 1)
        )
        if parser.error_message or not parser.completed:
            await _close(response)
            raise StreamRejected(
                parser.error_message or "official stream ended before completion"
            )
        await _record(
            account,
            request_id=request_id,
            path=path,
            model=model,
            status_code=response.status_code,
            usage=parser.usage,
            started=started,
            ttft_ms=(
                (parser.first_content_at - started) * 1000
                if parser.first_content_at
                else None
            ),
        )

        async def replay():
            try:
                if body:
                    yield body
            finally:
                await _close(response)
                await sync_to_async(release_account)(account.pk)

        streaming = StreamingHttpResponse(
            replay(), status=response.status_code, content_type=content_type
        )
        for key, value in headers.items():
            streaming[key] = value
        streaming["X-Accel-Buffering"] = "no"
        return finish(streaming)

    if is_stream:
        content_type = "text/event-stream"
        parser = SSEUsageParser()
        peek_started = time.monotonic()
        content_deadline = None
        if first_content_budget is not None and first_content_budget > 0:
            content_deadline = (
                asyncio.get_running_loop().time() + float(first_content_budget)
            )
        # Provider-bound encrypted state is rejected by the upstream that does
        # not own it, sometimes only as an in-stream ``response.failed`` after
        # the HTTP 200.  Withhold the stream until the first content event so
        # that such a rejection can be retried below with the blobs stripped,
        # instead of reaching Codex as a broken stream ("stream disconnected
        # before completion").
        encrypted_hold = hold_for_encrypted and content_deadline is None
        if encrypted_hold:
            content_deadline = asyncio.get_running_loop().time() + float(
                settings.BRIDGE.get("ENCRYPTED_HOLD_SECONDS", 20)
            )
        buffered, ended, rejected, iterator = await _peek_stream(
            parser,
            response,
            content_deadline=content_deadline,
            wait_for_content=encrypted_hold,
        )
        timings.setdefault(
            "peek", round((time.monotonic() - peek_started) * 1000.0, 1)
        )
        if (
            encrypted_hold
            and rejected
            and not parser.error_message
            and parser.first_content_at is None
            and not ended
        ):
            # No output yet within the encrypted-state hold window: fail over
            # with a strip/retry marker so this conversation can continue.
            await _close(response)
            raise StreamRejected(
                "encrypted content hold expired before first content"
            )
        if (
            content_deadline is not None
            and rejected
            and not parser.error_message
            and parser.first_content_at is None
            and not ended
            and not encrypted_hold
        ):
            # The channel proved too slow and a clearly faster healthy channel
            # is available: abandon this attempt and let the failover loop pick
            # the next account instead of holding the client for minutes.
            await _close(response)
            await sync_to_async(_mark_slow_now)(account.pk)
            raise StreamRejected(
                f"no first content within {float(first_content_budget):.2f}s budget"
            )
        incomplete_official = (
            account.protocol == Account.PROTOCOL_CODEX
            and ended
            and not parser.completed
            and parser.first_content_at is None
        )
        # Third-party relay died before emitting any content: nothing useful
        # reached the client yet, so retry on another account instead of
        # forwarding a truncated stream.
        incomplete_third_party = (
            account.protocol == Account.PROTOCOL_OPENAI
            and upstream_is_sse
            and ended
            and not parser.completed
            and parser.first_content_at is None
            and not parser.error_message
        )
        if rejected or incomplete_official or incomplete_third_party:
            await _close(response)
            reason = (
                parser.error_message or "upstream stream ended before completion"
            )
            if encrypted_hold and not parser.error_message:
                reason = "upstream encrypted content stream ended before output"
            raise StreamRejected(reason)

        async def stream_body():
            try:
                for chunk in buffered:
                    yield chunk
                async for chunk in iterator:
                    parser.feed(chunk)
                    yield chunk
                parser.finish()
            except Exception as exc:  # noqa: BLE001 - client disconnect etc.
                logger.warning("stream aborted for %s: %s", account.name, exc)
            finally:
                # Run outside the cancelled request task so disconnects cannot
                # swallow the usage log / CC Switch attribution.
                asyncio.create_task(
                    _finalize_stream(
                        account,
                        response,
                        request_id,
                        path,
                        model or parser.model,
                        parser.usage,
                        parser.first_content_at,
                        started,
                        response.status_code,
                        parser.completed,
                    )
                )

        streaming = StreamingHttpResponse(
            stream_body(), status=response.status_code, content_type=content_type
        )
        for key, value in headers.items():
            streaming[key] = value
        streaming["X-Accel-Buffering"] = "no"
        return finish(streaming)

    content = await response.aread()
    status_code = response.status_code
    await _close(response)
    usage: dict = {}
    try:
        data = json.loads(content)
        if isinstance(data, dict):
            usage = data.get("usage") or {}
            model = data.get("model") or model
    except (json.JSONDecodeError, UnicodeDecodeError):
        pass
    await _record(
        account,
        request_id=request_id,
        path=path,
        model=model,
        status_code=status_code,
        usage=usage,
        started=started,
    )
    return finish(
        HttpResponse(
            content, status=status_code, content_type=content_type, headers=headers
        )
    )


# ---------------------------------------------------------------------------
# Status API
# ---------------------------------------------------------------------------
def _window_payload(window) -> dict:
    return {
        "key": window.key,
        "utilization": float(window.utilization),
        "status": window.status,
        "resets_at": window.resets_at.isoformat() if window.resets_at else None,
        "cost_usd": str(window.cost_usd),
    }


@csrf_exempt
async def status(request):
    if not _authorized(request):
        return _error(401, "authentication_error", "Invalid or missing bridge token")
    if request.GET.get("refresh") in ("1", "true"):
        await refresh_stale_probes(force=True)

    def snapshot():
        accounts = list(Account.objects.prefetch_related("windows").order_by("tier", "priority"))
        now = timezone.now()
        payload = []
        for account in accounts:
            payload.append(
                {
                    "name": account.name,
                    "channel": account.channel,
                    "tier": account.tier,
                    "auth_type": account.auth_type,
                    "quota_mode": account.quota_mode,
                    "base_url": account.base_url,
                    "enabled": account.enabled,
                    "available": account.is_available(now),
                    "utilization": float(account.utilization()),
                    "remaining": float(account.remaining_ratio()),
                    "limit": float(account.quota_limit()),
                    "soft_limit": float(account.soft_quota_limit()),
                    "soft_reserve": account.at_soft_reserve(),
                    "reserve_ratio": float(account.reserve_ratio),
                    "inflight": account.inflight,
                    "cooldown_until": account.cooldown_until.isoformat() if account.cooldown_until else None,
                    "last_error": account.last_error,
                    "last_probe_error": account.last_probe_error,
                    "price_multiplier": float(account.price_multiplier or 1),
                    "ttft_ms": account.ewma_ttft_ms,
                    "tps": account.ewma_tps,
                    "cost_per_1k": float(account.ewma_cost_per_1k)
                    if account.ewma_cost_per_1k is not None
                    else None,
                    "success_rate": account.ewma_success,
                    "samples": account.stats_samples,
                    "windows": [_window_payload(w) for w in account.windows.all()],
                }
            )
        return payload

    return JsonResponse({"accounts": await sync_to_async(snapshot)()})


@csrf_exempt
async def logs(request):
    if not _authorized(request):
        return _error(401, "authentication_error", "Invalid or missing bridge token")

    try:
        limit = min(max(int(request.GET.get("limit", 50)), 1), 500)
    except ValueError:
        return _error(400, "invalid_request_error", "limit must be an integer")

    def snapshot():
        queryset = RequestLog.objects.select_related("account").order_by("-created_at")
        channel = request.GET.get("channel")
        account_name = request.GET.get("account")
        if channel:
            queryset = queryset.filter(channel=channel)
        if account_name:
            queryset = queryset.filter(account_name=account_name)
        rows = []
        for log in queryset[:limit]:
            rows.append(
                {
                    "time": log.created_at.isoformat(),
                    "channel": log.channel,
                    "account": log.account_name,
                    "tier": log.tier,
                    "base_url": log.base_url,
                    "path": log.path,
                    "model": log.model,
                    "status": log.status_code,
                    "blocked_reason": log.blocked_reason,
                    "input_tokens": log.input_tokens,
                    "output_tokens": log.output_tokens,
                    "cache_read_tokens": log.cache_read_tokens,
                    "cost_usd": str(log.cost_usd) if log.cost_usd is not None else None,
                    "duration_ms": log.duration_ms,
                    "ttft_ms": log.ttft_ms,
                    "tps": log.tps,
                }
            )
        return rows

    return JsonResponse({"logs": await sync_to_async(snapshot)()})


async def health(request):
    return JsonResponse({"status": "ok"})


@csrf_exempt
async def refresh_account(request, account_id):
    if not _authorized(request):
        return _error(401, "authentication_error", "Invalid or missing bridge token")
    try:
        account = await sync_to_async(Account.objects.get)(pk=account_id)
    except Account.DoesNotExist:
        return _error(404, "not_found_error", "Account not found")
    if account.quota_mode != Account.QUOTA_PROBE:
        return _error(400, "invalid_request_error", "Account does not use a quota probe")
    ok = await probe_account(account.pk, force=True)
    return JsonResponse({"ok": ok, "account": account.name})
