"""Upstream request construction, SSE usage extraction and cost accounting."""

from __future__ import annotations

import json
import logging
import time
from decimal import Decimal

from django.conf import settings

from .models import Account, ModelPrice
from .official import load_tokens

logger = logging.getLogger("bridge")

OAUTH_BETA = "oauth-2025-04-20"


def upstream_url(account: Account, path: str) -> str:
    base = account.base_url.rstrip("/")
    if not path.startswith("/"):
        path = "/" + path
    if account.protocol == Account.PROTOCOL_CODEX and path.startswith("/v1/"):
        # Codex official base is .../backend-api/codex and expects /responses.
        path = path[3:]
    return base + path


OPENAI_FORWARD_HEADERS = (
    "content-type",
    "accept",
    "user-agent",
    "openai-beta",
    "originator",
    "session_id",
    "conversation_id",
    "chatgpt-account-id",
)


def prepare_codex_body(body: bytes) -> bytes:
    """Official ChatGPT rejects third-party item IDs in conversation history."""
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body
    if not isinstance(payload, dict):
        return body
    payload.pop("previous_response_id", None)
    items = payload.get("input")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                item.pop("id", None)
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


UNSUPPORTED_CODEX_EFFORTS = {"ultra": "max"}


def normalize_codex_reasoning_effort(body: bytes) -> bytes:
    """Map Codex-only reasoning efforts to what third-party relays accept.

    Official gpt-6.3-astra accepts ``ultra``; the OpenAI-compatible relays in
    the pool stop at ``max``.  Keeping the client value would make every
    account reject the request with ``Invalid value: 'ultra'``.
    """
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body
    if not isinstance(payload, dict):
        return body
    reasoning = payload.get("reasoning")
    if not isinstance(reasoning, dict):
        return body
    effort = reasoning.get("effort")
    if not isinstance(effort, str):
        return body
    mapped = UNSUPPORTED_CODEX_EFFORTS.get(effort)
    if mapped is None or mapped == effort:
        return body
    reasoning["effort"] = mapped
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


# Codex runs the Responses API with ``store=false`` and carries its hidden
# reasoning/agent state in ``encrypted_content`` blobs.  Those blobs are bound
# to the account that produced them, so a conversation routed to a different
# account fails with "encrypted content could not be verified".  These markers
# cover the upstream wordings seen so far (OpenAI, sub2api, third-party relays).
ENCRYPTED_CONTENT_MARKERS = (
    "encrypted content",
    "encrypted_content",
    "encrypted continuation",
    "encrypted reasoning",
    "encrypted function output",
    "decrypted or decoded",
    "could not be decrypted",
    "unreadable_encrypted_agent_task",
    "invalid_encrypted_content",
    "invalid encrypted reasoning",
    "encrypted_content was not issued",
    "compaction blob",
    "could not decode the compaction",
    "sub-agent task was encrypted",
    "hydration failed",
)

# Codex compaction entries are opaque provider-bound blobs.  Replaying one
# without its `encrypted_content` makes the upstream reject the whole request
# with `Missing required parameter: 'input[N].encrypted_content'`, so replace
# the entry with a plain marker instead of stripping just the field.
COMPACTION_ITEM_TYPES = ("compaction", "compaction_summary", "context_compaction")
OPAQUE_COMPACTION_NOTE = (
    "[earlier conversation was compacted; the summary is stored in a format "
    "this model cannot read]"
)


def looks_like_encrypted_content_error(message: str) -> bool:
    """True when an upstream error is an unverifiable encrypted-content blob."""
    text = (message or "").lower()
    return bool(text) and any(marker in text for marker in ENCRYPTED_CONTENT_MARKERS)


def strip_encrypted_content(body: bytes) -> tuple[bytes, int]:
    """Drop provider-bound encrypted blobs so another account can take over.

    Returns the rewritten body (or the original when nothing was stripped) and
    the number of removed blobs.  Reasoning items whose only payload is the
    encrypted blob are removed entirely; agent messages keep their visible
    content parts.
    """
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body, 0
    if not isinstance(payload, dict):
        return body, 0

    removed = 0

    def clean_part(part):
        nonlocal removed
        if not isinstance(part, dict):
            return part
        part_type = str(part.get("type") or "").lower()
        if "encrypted" in part_type:
            removed += 1
            return None
        if "encrypted_content" in part:
            # Some relays/agents keep the blob on an otherwise plain part.
            removed += 1
            part = {
                key: value
                for key, value in part.items()
                if key != "encrypted_content"
            }
            if set(part) <= {"type"}:
                return None
        return part

    def clean_item(item):
        nonlocal removed
        if not isinstance(item, dict):
            return item
        item_type = str(item.get("type") or "").lower()
        has_blob = "encrypted_content" in item
        if has_blob:
            removed += 1
            if item_type == "reasoning":
                # Nothing left to send without the encrypted payload.
                return None
            if item_type in COMPACTION_ITEM_TYPES:
                # The field is mandatory for compaction entries; keep a plain
                # marker so the history still tells the model it was compacted.
                return {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": OPAQUE_COMPACTION_NOTE}],
                }
            item = {key: value for key, value in item.items() if key != "encrypted_content"}
        content = item.get("content")
        if isinstance(content, list):
            item["content"] = [
                part for part in (clean_part(part) for part in content) if part is not None
            ]
        return item

    items = payload.get("input")
    if isinstance(items, list):
        payload["input"] = [
            item for item in (clean_item(item) for item in items) if item is not None
        ]
    if payload.pop("encrypted_content", None) is not None:
        removed += 1

    if not removed:
        return body, 0
    return json.dumps(payload, ensure_ascii=False).encode("utf-8"), removed


def build_upstream_headers(account: Account, incoming) -> dict[str, str]:
    """Copy the client headers that matter and swap in the account credentials."""
    if account.protocol == Account.PROTOCOL_CODEX:
        headers: dict[str, str] = {}
        for key in (
            "content-type",
            "accept",
            "user-agent",
            "openai-beta",
            "originator",
            "session_id",
            "conversation_id",
        ):
            value = incoming.get(key)
            if value:
                headers[key] = value
        token, account_id = load_tokens()
        headers["authorization"] = f"Bearer {token}"
        if account_id:
            headers["chatgpt-account-id"] = account_id
        for key, value in (account.extra_headers or {}).items():
            headers[str(key)] = str(value)
        return headers

    if account.protocol == Account.PROTOCOL_OPENAI:
        headers: dict[str, str] = {}
        for key in OPENAI_FORWARD_HEADERS:
            value = incoming.get(key)
            if value:
                headers[key] = value
        headers["authorization"] = f"Bearer {account.credential_plain}"
        for key, value in (account.extra_headers or {}).items():
            headers[str(key)] = str(value)
        return headers

    headers: dict[str, str] = {}
    content_type = incoming.get("content-type")
    if content_type:
        headers["content-type"] = content_type
    accept = incoming.get("accept")
    if accept:
        headers["accept"] = accept
    headers["anthropic-version"] = incoming.get("anthropic-version") or "2023-06-01"
    user_agent = incoming.get("user-agent")
    if user_agent:
        headers["user-agent"] = user_agent

    beta = incoming.get("anthropic-beta") or ""
    if account.auth_type == Account.AUTH_OAUTH:
        headers["authorization"] = f"Bearer {account.credential_plain}"
        if OAUTH_BETA not in beta:
            beta = ",".join(part for part in (beta, OAUTH_BETA) if part)
    else:
        headers["x-api-key"] = account.credential_plain

    if beta:
        headers["anthropic-beta"] = beta
    for key, value in (account.extra_headers or {}).items():
        headers[str(key)] = str(value)
    return headers


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------
def price_for(model: str) -> ModelPrice | None:
    if not model:
        return None
    # ModelPrice is ordered by -model_prefix, so the longest prefix matches first.
    for price in ModelPrice.objects.all():
        if model.startswith(price.model_prefix):
            return price
    return None


def calculate_cost(model: str, usage: dict) -> Decimal | None:
    price = price_for(model)
    if price is None:
        return None
    million = Decimal("1000000")
    cost = (
        Decimal(int(usage.get("input_tokens") or 0)) * price.input_per_mtok
        + Decimal(int(usage.get("output_tokens") or 0)) * price.output_per_mtok
        + Decimal(int(usage.get("cache_read_input_tokens") or 0)) * price.cache_read_per_mtok
        + Decimal(int(usage.get("cache_creation_input_tokens") or 0)) * price.cache_write_per_mtok
    ) / million
    return cost.quantize(Decimal("0.000001"))


# ---------------------------------------------------------------------------
# Streaming usage
# ---------------------------------------------------------------------------
USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


class SSEUsageParser:
    """Incrementally sniff Anthropic SSE events for ``usage`` and ``model``."""

    def __init__(self) -> None:
        self.buffer = b""
        self.usage: dict[str, int] = {}
        self.model = ""
        self.first_content_at: float | None = None
        self.error_message: str = ""
        self.completed: bool = False
        self.events: int = 0

    def feed(self, chunk: bytes) -> None:
        self.buffer += chunk
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            self._handle_line(line.strip())

    def finish(self) -> None:
        self._handle_line(self.buffer.strip())
        self.buffer = b""

    def _merge_usage(self, usage: dict | None) -> None:
        if not isinstance(usage, dict):
            return
        for key in USAGE_KEYS:
            value = usage.get(key)
            if isinstance(value, (int, float)):
                self.usage[key] = max(self.usage.get(key, 0), int(value))

    def _handle_line(self, line: bytes) -> None:
        if not line.startswith(b"data:"):
            return
        payload = line[5:].strip()
        if not payload or payload == b"[DONE]":
            return
        try:
            event = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(event, dict):
            return
        self.events += 1
        event_type = event.get("type")
        if event_type == "error":
            error = event.get("error") if isinstance(event.get("error"), dict) else event
            self.error_message = str(error.get("message") or "upstream error")
            return
        if event_type == "response.failed":
            response = event.get("response") or {}
            error = response.get("error") or event.get("error") or {}
            self.error_message = str(error.get("message") or "response failed")
            return
        if event_type in (
            "content_block_delta",
            "response.output_text.delta",
            "response.content_part.added",
        ) and self.first_content_at is None:
            self.first_content_at = time.monotonic()
        if event_type == "response.completed":
            self.completed = True
        if event_type in (
            "response.created",
            "response.in_progress",
            "response.completed",
            "response.incomplete",
            "response.failed",
        ):
            response = event.get("response") or {}
            self.model = response.get("model") or self.model
            usage = response.get("usage") or {}
            if usage:
                self._merge_usage(
                    {
                        "input_tokens": usage.get("input_tokens"),
                        "output_tokens": usage.get("output_tokens"),
                        "cache_read_input_tokens": (
                            usage.get("input_tokens_details") or {}
                        ).get("cached_tokens"),
                    }
                )
        elif event_type == "message_start":
            message = event.get("message") or {}
            self.model = message.get("model") or self.model
            self._merge_usage(message.get("usage"))
        elif event_type in ("message_delta", "message"):
            self._merge_usage(event.get("usage"))
            if event_type == "message":
                self.model = event.get("model") or self.model
