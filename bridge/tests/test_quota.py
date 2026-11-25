from datetime import datetime, timezone as dt_timezone
from decimal import Decimal

import pytest
from django.test import override_settings
from django.utils import timezone

from bridge.models import Account, UsageWindow
from bridge.quotas import (
    available_accounts,
    parse_ratio,
    parse_timestamp,
    parse_unified_headers,
    record_budget_spend,
    record_probe_usage,
    reserve_next_account,
    release_account,
)

BRIDGE = {
    "TOKEN": "test-token",
    "MAX_ATTEMPTS": 3,
    "TIMEOUT_SECONDS": 30,
    "RESERVE_RATIO": "0.05",
    "SAFETY_MARGIN": "0.005",
    "PROBE_TTL_SECONDS": 300,
    "PROBE_REQUIRED": True,
    "PROBE_TIMEOUT_SECONDS": 5,
}


def make_account(name, **kwargs):
    defaults = {
        "tier": Account.TIER_OFFICIAL,
        "auth_type": Account.AUTH_OAUTH,
        "quota_mode": Account.QUOTA_HEADERS,
    }
    defaults.update(kwargs)
    return Account.objects.create(name=name, **defaults)


def test_parse_ratio_variants():
    assert parse_ratio("0.42") == pytest.approx(0.42)
    assert parse_ratio("42%") == pytest.approx(0.42)
    assert parse_ratio(42) == pytest.approx(0.42)
    assert parse_ratio("1") == pytest.approx(1.0)
    assert parse_ratio("bad") is None
    assert parse_ratio(None) is None
    assert parse_ratio("-1") == 0.0


def test_parse_timestamp_iso():
    parsed = parse_timestamp("2026-10-17T12:00:00Z")
    assert parsed == datetime(2026, 10, 17, 12, tzinfo=dt_timezone.utc)
    assert parse_timestamp("") is None


def test_parse_unified_headers():
    parsed = parse_unified_headers(
        {
            "anthropic-ratelimit-unified-5h-utilization": "0.94",
            "anthropic-ratelimit-unified-7d-utilization": "12%",
            "anthropic-ratelimit-unified-status": "allowed_warning",
        }
    )
    assert parsed["5h"]["utilization"] == pytest.approx(0.94)
    assert parsed["7d"]["utilization"] == pytest.approx(0.12)
    assert parsed["5h"]["status"] == "allowed_warning"


@override_settings(BRIDGE=BRIDGE)
@pytest.mark.django_db
def test_reserve_threshold_uses_five_percent():
    account = make_account("official")
    UsageWindow.objects.create(
        account=account, key=UsageWindow.FIVE_HOURS, utilization=Decimal("0.96")
    )
    account = Account.objects.prefetch_related("windows").get(pk=account.pk)
    assert account.quota_limit() == Decimal("0.945")
    assert account.at_reserve() is True
    assert account.is_available() is False


@override_settings(BRIDGE=BRIDGE)
@pytest.mark.django_db
def test_account_below_reserve_is_available():
    account = make_account("official")
    UsageWindow.objects.create(
        account=account, key=UsageWindow.FIVE_HOURS, utilization=Decimal("0.90")
    )
    account = Account.objects.prefetch_related("windows").get(pk=account.pk)
    assert account.is_available() is True


@override_settings(BRIDGE=BRIDGE)
@pytest.mark.django_db
def test_official_is_preferred_over_third_party():
    official = make_account("official")
    third = make_account(
        "relay",
        tier=Account.TIER_THIRD_PARTY,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_PROBE,
        base_url="https://relay.test",
        budget_usd=Decimal("100"),
    )
    record_probe_usage(third, remaining=90, total=None, active=True)
    UsageWindow.objects.create(
        account=official, key=UsageWindow.FIVE_HOURS, utilization=Decimal("0.10")
    )
    ordered = available_accounts()
    assert [a.name for a in ordered] == ["official", "relay"]


@override_settings(BRIDGE=BRIDGE)
@pytest.mark.django_db
def test_third_party_used_when_official_is_at_reserve():
    official = make_account("official")
    third = make_account(
        "relay",
        tier=Account.TIER_THIRD_PARTY,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_PROBE,
        base_url="https://relay.test",
        budget_usd=Decimal("100"),
    )
    record_probe_usage(third, remaining=90, total=None, active=True)
    UsageWindow.objects.create(
        account=official, key=UsageWindow.FIVE_HOURS, utilization=Decimal("0.99")
    )
    ordered = available_accounts()
    assert [a.name for a in ordered] == ["relay"]


@override_settings(BRIDGE=BRIDGE)
@pytest.mark.django_db
def test_probe_account_requires_balance_before_use():
    third = make_account(
        "relay",
        tier=Account.TIER_THIRD_PARTY,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_PROBE,
        base_url="https://relay.test",
        budget_usd=Decimal("100"),
    )
    third = Account.objects.prefetch_related("windows").get(pk=third.pk)
    assert third.is_available() is False

    record_probe_usage(third, remaining=90, total=None, active=True)
    third = Account.objects.prefetch_related("windows").get(pk=third.pk)
    assert third.is_available() is True


@override_settings(BRIDGE=BRIDGE)
@pytest.mark.django_db
def test_budget_mode_stops_at_reserve():
    account = make_account(
        "api-key",
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_BUDGET,
        budget_usd=Decimal("10"),
    )
    record_budget_spend(account, Decimal("9.6"))
    account = Account.objects.prefetch_related("windows").get(pk=account.pk)
    assert account.utilization() == Decimal("0.960000")
    assert account.is_available() is False


@override_settings(BRIDGE=BRIDGE)
@pytest.mark.django_db
def test_reserve_next_account_increments_inflight():
    make_account("official")
    account = reserve_next_account()
    assert account is not None
    assert Account.objects.get(pk=account.pk).inflight == 1
    release_account(account.pk)
    assert Account.objects.get(pk=account.pk).inflight == 0


@override_settings(BRIDGE=BRIDGE)
@pytest.mark.django_db
def test_primary_account_is_pinned_ahead_of_official_and_third_party():
    official = make_account("official")
    UsageWindow.objects.create(
        account=official, key=UsageWindow.FIVE_HOURS, utilization=Decimal("0.10")
    )
    primary = make_account(
        "local-sub2api",
        tier=Account.TIER_THIRD_PARTY,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_PROBE,
        base_url="http://127.0.0.1:8080",
        budget_usd=Decimal("100"),
    )
    record_probe_usage(primary, remaining=100, total=100, active=True)
    other = make_account(
        "relay",
        tier=Account.TIER_THIRD_PARTY,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_PROBE,
        base_url="https://relay.test",
        budget_usd=Decimal("100"),
    )
    record_probe_usage(other, remaining=90, total=100, active=True)

    with override_settings(BRIDGE={**BRIDGE, "PRIMARY_ACCOUNT_ID": str(primary.pk)}):
        assert [a.name for a in available_accounts()][0] == "local-sub2api"
        assert [a.name for a in available_accounts()] == ["local-sub2api", "official", "relay"]


@override_settings(BRIDGE=BRIDGE)
@pytest.mark.django_db
def test_slow_primary_account_stays_pinned_first():
    official = make_account("official")
    UsageWindow.objects.create(
        account=official, key=UsageWindow.FIVE_HOURS, utilization=Decimal("0.10")
    )
    primary = make_account(
        "local-sub2api",
        tier=Account.TIER_THIRD_PARTY,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_PROBE,
        base_url="http://127.0.0.1:8080",
        budget_usd=Decimal("100"),
        last_slow_at=timezone.now(),
    )
    record_probe_usage(primary, remaining=100, total=100, active=True)
    other = make_account(
        "relay",
        tier=Account.TIER_THIRD_PARTY,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_PROBE,
        base_url="https://relay.test",
        budget_usd=Decimal("100"),
    )
    record_probe_usage(other, remaining=90, total=100, active=True)

    with override_settings(BRIDGE={**BRIDGE, "PRIMARY_ACCOUNT_ID": str(primary.pk)}):
        assert [a.name for a in available_accounts()] == ["local-sub2api", "official", "relay"]


@override_settings(BRIDGE=BRIDGE)
@pytest.mark.django_db
def test_preferred_account_moves_to_front_for_session_affinity():
    official = make_account("official")
    UsageWindow.objects.create(
        account=official, key=UsageWindow.FIVE_HOURS, utilization=Decimal("0.10")
    )
    sticky = make_account(
        "sticky-relay",
        tier=Account.TIER_THIRD_PARTY,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_PROBE,
        base_url="https://sticky.test",
        budget_usd=Decimal("100"),
    )
    record_probe_usage(sticky, remaining=90, total=100, active=True)
    other = make_account(
        "other-relay",
        tier=Account.TIER_THIRD_PARTY,
        auth_type=Account.AUTH_API_KEY,
        quota_mode=Account.QUOTA_PROBE,
        base_url="https://other.test",
        budget_usd=Decimal("100"),
    )
    record_probe_usage(other, remaining=90, total=100, active=True)

    ordered = available_accounts(preferred_account_id=str(sticky.pk))
    assert ordered[0].pk == sticky.pk
    # Without affinity the official account keeps its normal priority.
    assert available_accounts()[0].pk == official.pk



def _relay(name, priority=100, **kwargs):
    defaults = {
        "tier": Account.TIER_THIRD_PARTY,
        "auth_type": Account.AUTH_API_KEY,
        "quota_mode": Account.QUOTA_NONE,
        "priority": priority,
    }
    defaults.update(kwargs)
    return Account.objects.create(name=name, **defaults)


@pytest.mark.django_db
def test_primary_pin_yields_when_it_is_much_slower(settings):
    primary = _relay("primary", ewma_ttft_ms=90000, stats_samples=10)
    fast = _relay("fast", priority=10, ewma_ttft_ms=10000, stats_samples=10)
    settings.BRIDGE = {
        **BRIDGE,
        "PRIMARY_ACCOUNT_ID": str(primary.pk),
        "PRIMARY_YIELD_ON_SLOW": True,
        "PRIMARY_YIELD_MIN_MS": 15000,
        "PRIMARY_YIELD_RATIO": 2.0,
        "EXPLORE_RATE": 0,
    }

    ordered = available_accounts(protocols=[Account.PROTOCOL_ANTHROPIC])
    names = [a.name for a in ordered]
    assert names[0] == "fast"
    assert set(names) == {"primary", "fast"}


@pytest.mark.django_db
def test_primary_pin_kept_when_slow_yield_is_disabled(settings):
    primary = _relay("primary", ewma_ttft_ms=90000, stats_samples=10)
    _relay("fast", priority=10, ewma_ttft_ms=10000, stats_samples=10)
    settings.BRIDGE = {
        **BRIDGE,
        "PRIMARY_ACCOUNT_ID": str(primary.pk),
        "PRIMARY_YIELD_ON_SLOW": False,
        "EXPLORE_RATE": 0,
    }

    ordered = available_accounts(protocols=[Account.PROTOCOL_ANTHROPIC])
    assert ordered[0].pk == primary.pk


@pytest.mark.django_db
def test_pinned_primary_wins_over_session_affinity(settings):
    primary = _relay("primary", priority=1)
    sticky = _relay("sticky", priority=10)
    settings.BRIDGE = {**BRIDGE, "PRIMARY_ACCOUNT_ID": str(primary.pk)}

    ordered = available_accounts(preferred_account_id=str(sticky.pk))
    assert [a.name for a in ordered][:2] == ["primary", "sticky"]


@pytest.mark.django_db
def test_session_affinity_applies_when_no_primary_is_pinned(settings):
    first = _relay("first", priority=1)
    sticky = _relay("sticky", priority=10)
    settings.BRIDGE = {**BRIDGE}

    ordered = available_accounts(preferred_account_id=str(sticky.pk))
    assert [a.name for a in ordered][:2] == ["sticky", "first"]


@pytest.mark.django_db
def test_recently_slow_primary_yields_without_ewma(settings):
    """A slow marker alone must let the pin yield when the EWMA is missing."""
    primary = _relay("primary", last_slow_at=timezone.now())
    _relay("fast", priority=10, ewma_ttft_ms=10000, stats_samples=10)
    settings.BRIDGE = {
        **BRIDGE,
        "PRIMARY_ACCOUNT_ID": str(primary.pk),
        "PRIMARY_YIELD_ON_SLOW": True,
        "EXPLORE_RATE": 0,
    }

    ordered = available_accounts(protocols=[Account.PROTOCOL_ANTHROPIC])
    assert [a.name for a in ordered][0] == "fast"


@pytest.mark.django_db
def test_recently_slow_primary_stays_pinned_when_yield_is_disabled(settings):
    primary = _relay("primary", last_slow_at=timezone.now())
    _relay("fast", priority=10, ewma_ttft_ms=10000, stats_samples=10)
    settings.BRIDGE = {
        **BRIDGE,
        "PRIMARY_ACCOUNT_ID": str(primary.pk),
        "PRIMARY_YIELD_ON_SLOW": False,
        "EXPLORE_RATE": 0,
    }

    ordered = available_accounts(protocols=[Account.PROTOCOL_ANTHROPIC])
    assert ordered[0].pk == primary.pk


@pytest.mark.django_db
def test_primary_yield_is_not_undone_by_session_affinity(settings):
    """The measured bug: a yielding pin must not be promoted back by affinity."""
    primary = _relay("primary", ewma_ttft_ms=90000, stats_samples=10)
    _relay("fast", priority=10, ewma_ttft_ms=10000, stats_samples=10)
    settings.BRIDGE = {
        **BRIDGE,
        "PRIMARY_ACCOUNT_ID": str(primary.pk),
        "PRIMARY_YIELD_ON_SLOW": True,
        "AFFINITY_YIELD_ON_SLOW": True,
        "EXPLORE_RATE": 0,
    }

    ordered = available_accounts(preferred_account_id=str(primary.pk))
    assert [a.name for a in ordered] == ["fast", "primary"]


@pytest.mark.django_db
def test_affinity_yield_disabled_restores_promotion_after_primary_yield(settings):
    """``AFFINITY_YIELD_ON_SLOW=False`` keeps the old (buggy) affinity behaviour."""
    primary = _relay("primary", ewma_ttft_ms=90000, stats_samples=10)
    _relay("fast", priority=10, ewma_ttft_ms=10000, stats_samples=10)
    settings.BRIDGE = {
        **BRIDGE,
        "PRIMARY_ACCOUNT_ID": str(primary.pk),
        "PRIMARY_YIELD_ON_SLOW": True,
        "AFFINITY_YIELD_ON_SLOW": False,
        "EXPLORE_RATE": 0,
    }

    ordered = available_accounts(preferred_account_id=str(primary.pk))
    assert [a.name for a in ordered] == ["primary", "fast"]


@pytest.mark.django_db
def test_slow_sticky_account_is_not_promoted_by_affinity(settings):
    fast = _relay("fast", priority=10, ewma_ttft_ms=10000, stats_samples=10)
    sticky = _relay("sticky", priority=50, ewma_ttft_ms=90000, stats_samples=10)
    # AFFINITY_YIELD_ON_SLOW is unset: the default must be "yield".
    settings.BRIDGE = {**BRIDGE, "EXPLORE_RATE": 0}

    ordered = available_accounts(preferred_account_id=str(sticky.pk))
    assert [a.name for a in ordered] == ["fast", "sticky"]


@pytest.mark.django_db
def test_recently_slow_sticky_account_yields_affinity_without_ewma(settings):
    fast = _relay("fast", priority=10, ewma_ttft_ms=10000, stats_samples=10)
    sticky = _relay("sticky", priority=50, last_slow_at=timezone.now())
    settings.BRIDGE = {**BRIDGE, "EXPLORE_RATE": 0}

    ordered = available_accounts(preferred_account_id=str(sticky.pk))
    assert [a.name for a in ordered] == ["fast", "sticky"]


@pytest.mark.django_db
def test_affinity_yield_disabled_keeps_sticky_account_first(settings):
    fast = _relay("fast", priority=10, ewma_ttft_ms=10000, stats_samples=10)
    sticky = _relay("sticky", priority=50, ewma_ttft_ms=90000, stats_samples=10)
    settings.BRIDGE = {
        **BRIDGE,
        "AFFINITY_YIELD_ON_SLOW": False,
        "EXPLORE_RATE": 0,
    }

    ordered = available_accounts(preferred_account_id=str(sticky.pk))
    assert [a.name for a in ordered][:2] == ["sticky", "fast"]


@pytest.mark.django_db
def test_pinned_primary_keeps_first_slot_with_degraded_sticky(settings):
    """Affinity still only reorders behind an available pinned primary."""
    primary = _relay("primary", priority=1, ewma_ttft_ms=1000, stats_samples=10)
    _relay("fast", priority=10, ewma_ttft_ms=10000, stats_samples=10)
    sticky = _relay("sticky", priority=50, ewma_ttft_ms=90000, stats_samples=10)
    settings.BRIDGE = {
        **BRIDGE,
        "PRIMARY_ACCOUNT_ID": str(primary.pk),
        "AFFINITY_YIELD_ON_SLOW": True,
        "EXPLORE_RATE": 0,
    }

    ordered = available_accounts(preferred_account_id=str(sticky.pk))
    assert [a.name for a in ordered] == ["primary", "sticky", "fast"]


@override_settings(
    BRIDGE={
        **BRIDGE,
        "PRIMARY_ACCOUNT_ID": "",
    }
)
@pytest.mark.django_db
def test_official_near_reserve_is_serialized():
    official = make_account("official")
    UsageWindow.objects.create(
        account=official, key=UsageWindow.FIVE_HOURS, utilization=Decimal("0.94")
    )
    # reserve 0.05 + safety 0.005 => hard limit 0.945; 0.94 is within 3% buffer.
    official.inflight = 1
    official.save(update_fields=["inflight"])
    assert available_accounts(protocols=[Account.PROTOCOL_ANTHROPIC]) == []

    official.inflight = 0
    official.save(update_fields=["inflight"])
    ordered = available_accounts(protocols=[Account.PROTOCOL_ANTHROPIC])
    assert [a.name for a in ordered] == ["official"]
