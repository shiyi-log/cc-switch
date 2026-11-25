from decimal import Decimal

import pytest
from django.utils import timezone

from bridge.models import Account, RequestLog, UsageWindow
from bridge.mcp_server import account_overview, recent_request_logs
from bridge.mcp_security import is_allowed_peer, is_valid_bearer


@pytest.mark.django_db
def test_account_overview_reports_quota_without_exposing_credentials():
    account = Account.objects.create(
        name="lan-account",
        tier=Account.TIER_THIRD_PARTY,
        protocol=Account.PROTOCOL_OPENAI,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_PROBE,
        base_url="https://relay.example/v1",
    )
    account.set_credential("secret-api-key")
    account.save(update_fields=["credential"])
    UsageWindow.objects.create(
        account=account,
        key=UsageWindow.PROBE,
        utilization=Decimal("0.25"),
    )

    rows = account_overview()

    assert rows == [
        {
            "name": "lan-account",
            "channel": "",
            "tier": Account.TIER_THIRD_PARTY,
            "protocol": Account.PROTOCOL_OPENAI,
            "enabled": True,
            "available": True,
            "utilization": 0.25,
            "remaining": 0.75,
            "windows": [{"key": UsageWindow.PROBE, "utilization": 0.25}],
        }
    ]
    assert "secret-api-key" not in str(rows)


@pytest.mark.django_db
def test_recent_request_logs_clamps_limit_and_omits_request_body_data():
    for index in range(3):
        RequestLog.objects.create(
            account_name=f"account-{index}",
            path="/v1/responses",
            model="gpt-6.1-sol",
            status_code=200,
            input_tokens=index + 1,
            created_at=timezone.now(),
        )

    rows = recent_request_logs(limit=2)

    assert len(rows) == 2
    assert {row["account"] for row in rows} <= {"account-0", "account-1", "account-2"}
    assert all("body" not in row and "credential" not in row for row in rows)
    assert recent_request_logs(limit=1000) == recent_request_logs(limit=500)


def test_lan_access_requires_a_valid_shared_bearer_token():
    assert is_valid_bearer("shared-token", "shared-token")
    assert not is_valid_bearer("wrong-token", "shared-token")
    assert not is_valid_bearer("shared-token", "")


def test_lan_access_accepts_private_peers_and_rejects_public_peers():
    networks = [
        "127.0.0.0/8",
        "192.168.0.0/16",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "::1/128",
        "fc00::/7",
    ]

    assert is_allowed_peer("127.0.0.1", networks)
    assert is_allowed_peer("192.168.1.44", networks)
    assert is_allowed_peer("fd12::44", networks)
    assert not is_allowed_peer("8.8.8.8", networks)
    assert not is_allowed_peer(None, networks)
