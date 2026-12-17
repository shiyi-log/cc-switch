import json
from decimal import Decimal

import pytest

from bridge.models import Account, ModelPrice
from bridge.upstream import SSEUsageParser, build_upstream_headers, calculate_cost, upstream_url


def test_upstream_url_keeps_base_path():
    account = Account(base_url="https://relay.test/anthropic/")
    assert upstream_url(account, "/v1/messages") == "https://relay.test/anthropic/v1/messages"


def test_oauth_headers_replace_client_credentials():
    account = Account(auth_type=Account.AUTH_OAUTH)
    account.set_credential("oauth-secret")
    headers = build_upstream_headers(
        account,
        {
            "content-type": "application/json",
            "anthropic-version": "2023-06-01",
            "authorization": "Bearer client-token",
            "x-api-key": "client-key",
        },
    )
    assert headers["authorization"] == "Bearer oauth-secret"
    assert "x-api-key" not in headers
    assert "oauth-2025-04-20" in headers["anthropic-beta"]


def test_api_key_headers_use_account_key():
    account = Account(auth_type=Account.AUTH_API_KEY)
    account.set_credential("sk-ant-test")
    headers = build_upstream_headers(account, {"x-api-key": "bridge-token"})
    assert headers["x-api-key"] == "sk-ant-test"
    assert "authorization" not in headers


def test_sse_parser_extracts_usage_and_model():
    parser = SSEUsageParser()
    events = [
        "event: message_start\n"
        'data: {"type":"message_start","message":{"model":"claude-sonnet-4-5",'
        '"usage":{"input_tokens":12,"cache_read_input_tokens":3}}}\n\n',
        "event: message_delta\n"
        'data: {"type":"message_delta","usage":{"output_tokens":7}}\n\n',
    ]
    for event in events:
        parser.feed(event.encode())
    parser.finish()
    assert parser.model == "claude-sonnet-4-5"
    assert parser.usage == {
        "input_tokens": 12,
        "cache_read_input_tokens": 3,
        "output_tokens": 7,
    }


@pytest.mark.django_db
def test_calculate_cost_uses_longest_prefix():
    ModelPrice.objects.create(
        model_prefix="acme-model",
        input_per_mtok=Decimal("3"),
        output_per_mtok=Decimal("15"),
        cache_read_per_mtok=Decimal("0.3"),
        cache_write_per_mtok=Decimal("3.75"),
    )
    ModelPrice.objects.create(
        model_prefix="acme-model-v2",
        input_per_mtok=Decimal("4"),
        output_per_mtok=Decimal("20"),
        cache_read_per_mtok=Decimal("0.4"),
        cache_write_per_mtok=Decimal("5"),
    )
    cost = calculate_cost(
        "acme-model-v2-20260101",
        {"input_tokens": 1_000_000, "output_tokens": 0},
    )
    assert cost == Decimal("4.000000")


@pytest.mark.django_db
def test_calculate_cost_without_price_returns_none():
    assert calculate_cost("unknown-model", {"input_tokens": 10}) is None


def test_sse_parser_ignores_non_data_lines():
    parser = SSEUsageParser()
    parser.feed(b"event: ping\ndata: not-json\n\n")
    parser.finish()
    assert parser.usage == {}


def test_openai_headers_use_bearer_and_drop_anthropic_headers():
    account = Account(
        protocol=Account.PROTOCOL_OPENAI, auth_type=Account.AUTH_API_KEY
    )
    account.set_credential("sk-pp")
    headers = build_upstream_headers(
        account,
        {
            "x-api-key": "bridge-token",
            "anthropic-version": "2023-06-01",
            "openai-beta": "responses=experimental",
            "session_id": "sess-1",
        },
    )
    assert headers["authorization"] == "Bearer sk-pp"
    assert headers["openai-beta"] == "responses=experimental"
    assert headers["session_id"] == "sess-1"
    assert "x-api-key" not in headers
    assert "anthropic-version" not in headers


def test_sse_parser_extracts_openai_responses_usage():
    parser = SSEUsageParser()
    parser.feed(
        b'event: response.created\n'
        b'data: {"type":"response.created","response":{"model":"gpt-6.1-sol"}}\n\n'
    )
    parser.feed(
        b'event: response.completed\n'
        b'data: {"type":"response.completed","response":{"model":"gpt-6.1-sol",'
        b'"usage":{"input_tokens":100,"output_tokens":20,'
        b'"input_tokens_details":{"cached_tokens":40}}}}\n\n'
    )
    parser.finish()
    assert parser.model == "gpt-6.1-sol"
    assert parser.usage == {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_input_tokens": 40,
    }


def test_prepare_codex_body_strips_history_ids():
    from bridge.upstream import prepare_codex_body

    body = json.dumps(
        {
            "model": "gpt-6.1-sol",
            "previous_response_id": "resp_from_relay",
            "input": [
                {"id": "item_123", "role": "user", "content": []},
                {"id": "msg_456", "role": "assistant", "content": []},
            ],
        }
    ).encode()
    prepared = json.loads(prepare_codex_body(body))
    assert "previous_response_id" not in prepared
    assert all("id" not in item for item in prepared["input"])


def test_looks_like_encrypted_content_error_matches_upstream_wordings():
    from bridge.upstream import looks_like_encrypted_content_error

    assert looks_like_encrypted_content_error(
        "The encrypted content for item amsg_1 could not be verified. "
        "Reason: encrypted content hydration failed"
    )
    assert looks_like_encrypted_content_error(
        "The upstream could not validate encrypted continuation context."
    )
    assert looks_like_encrypted_content_error(
        "Encrypted content is invalid for this conversation."
    )
    assert looks_like_encrypted_content_error('{"code":"invalid_encrypted_content"}')
    assert looks_like_encrypted_content_error(
        "stream disconnected before completion: Encrypted function output "
        "content could not be decrypted or decoded."
    )
    assert looks_like_encrypted_content_error(
        '{"code":"unreadable_encrypted_agent_task"}'
    )
    assert not looks_like_encrypted_content_error("model gpt-6.1-sol is not available")


def test_normalize_codex_reasoning_effort_maps_ultra_to_max():
    from bridge.upstream import normalize_codex_reasoning_effort

    body = json.dumps(
        {
            "model": "gpt-6.3-astra",
            "reasoning": {"effort": "ultra", "summary": "auto"},
        }
    ).encode()
    normalized = normalize_codex_reasoning_effort(body)
    payload = json.loads(normalized)
    assert payload["reasoning"] == {"effort": "max", "summary": "auto"}

    supported = json.dumps(
        {"model": "gpt-6.3-astra", "reasoning": {"effort": "high"}}
    ).encode()
    assert normalize_codex_reasoning_effort(supported) == supported
    assert normalize_codex_reasoning_effort(b"not json") == b"not json"


def test_strip_encrypted_content_removes_reasoning_and_agent_blobs():
    from bridge.upstream import strip_encrypted_content

    body = json.dumps(
        {
            "model": "gpt-6.1-sol",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                {
                    "type": "reasoning",
                    "id": "rs_1",
                    "encrypted_content": "opaque-reasoning-blob",
                    "summary": [],
                },
                {
                    "type": "agent_message",
                    "id": "amsg_1",
                    "content": [
                        {"type": "input_text", "text": "delegated task"},
                        {"type": "encrypted_content", "encrypted_content": "opaque"},
                    ],
                },
            ],
        }
    ).encode()
    stripped, removed = strip_encrypted_content(body)
    payload = json.loads(stripped)
    assert removed == 2  # reasoning item + encrypted content part
    assert [item.get("type") for item in payload["input"]] == [None, "agent_message"]
    agent = payload["input"][1]
    assert agent["content"] == [{"type": "input_text", "text": "delegated task"}]
    assert "encrypted_content" not in json.dumps(payload)


def test_strip_encrypted_content_replaces_opaque_compaction_item():
    from bridge.upstream import OPAQUE_COMPACTION_NOTE, strip_encrypted_content

    body = json.dumps(
        {
            "model": "gpt-6.2-sol",
            "input": [
                {"type": "message", "role": "developer", "content": "rules"},
                {
                    "type": "compaction",
                    "id": "cmp_1",
                    "encrypted_content": "opaque-compaction-blob",
                },
                {
                    "type": "reasoning",
                    "id": "rs_1",
                    "encrypted_content": "opaque-reasoning-blob",
                    "summary": [],
                },
                {"type": "message", "role": "user", "content": "continue"},
            ],
        }
    ).encode()
    stripped, removed = strip_encrypted_content(body)
    payload = json.loads(stripped)
    assert removed == 2
    assert [item.get("type") for item in payload["input"]] == [
        "message",
        "message",
        "message",
    ]
    assert "compaction" not in json.dumps(payload)
    assert OPAQUE_COMPACTION_NOTE in json.dumps(payload, ensure_ascii=False)
    assert "encrypted_content" not in json.dumps(payload)


def test_strip_encrypted_content_removes_blob_key_from_plain_content_part():
    from bridge.upstream import strip_encrypted_content

    body = json.dumps(
        {
            "model": "gpt-6.1-sol",
            "input": [
                {
                    "type": "agent_message",
                    "id": "amsg_1",
                    "content": [
                        {"type": "input_text", "text": "envelope"},
                        {
                            "type": "input_text",
                            "text": "task",
                            "encrypted_content": "opaque",
                        },
                    ],
                }
            ],
        }
    ).encode()
    stripped, removed = strip_encrypted_content(body)
    payload = json.loads(stripped)
    assert removed == 1
    assert "encrypted_content" not in json.dumps(payload)


def test_strip_encrypted_content_leaves_clean_payload_untouched():
    from bridge.upstream import strip_encrypted_content

    body = json.dumps({"model": "gpt-6.1-sol", "input": [{"role": "user", "content": "hi"}]}).encode()
    stripped, removed = strip_encrypted_content(body)
    assert removed == 0
    assert stripped == body
