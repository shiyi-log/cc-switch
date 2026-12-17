#!/usr/bin/env python3
"""Keep Codex in API-key mode and watch official ChatGPT credits.

Designed to be run by a LaunchAgent (one-shot invocation).  It:

* verifies that ~/.codex/config.toml uses an API-key provider (local or remote
  CC Switch provider) with requires_openai_auth disabled, or the 15799
  official-display relay route when account display is selected;
* auto-corrects requires_openai_auth = true to false for the current API-key
  provider (CC Switch's direct-mode writer sets it back to true after switches);
* verifies that the ChatGPT login is still present in auth.json;
* checks the 15799 relay and local sub2API (18088) health and logs usage;
* watches official ChatGPT credits and rate-limit availability, and notifies on
  any credit decrease or when the official quota becomes available again.

State and logs live under .run/.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import ssl
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUN = ROOT / ".run"
LOG = RUN / "codex-local-guard.log"
STATE_PATH = RUN / "codex-local-guard-state.json"
LOCK_PATH = RUN / "codex-local-guard.lock"

CODEX_HOME = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
CONFIG_PATH = CODEX_HOME / "config.toml"
AUTH_PATH = CODEX_HOME / "auth.json"
RELAY_KEY_PATH = CODEX_HOME / "sub2api_relay_key"

LOCAL_BASE_URL = "http://127.0.0.1:18088/v1"
LOCAL_HEALTH_URL = "http://127.0.0.1:18088/health"
LOCAL_USAGE_URL = "http://127.0.0.1:18088/v1/usage"
RELAY_BASE_URL = "http://127.0.0.1:15799/v1"
RELAY_HEALTH_URL = "http://127.0.0.1:15799/health"
OFFICIAL_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"

OFFICIAL_CHECK_INTERVAL = 120
LOCAL_USAGE_CHECK_INTERVAL = 300
OFFICIAL_FAILURE_ALERT_THRESHOLD = 3
CREDIT_EPSILON = 0.005


def _ssl_context() -> ssl.SSLContext:
    for ca_file in ("/etc/ssl/cert.pem",):
        if os.path.exists(ca_file):
            try:
                return ssl.create_default_context(cafile=ca_file)
            except Exception:
                pass
    return ssl.create_default_context()


SSL_CONTEXT = _ssl_context()


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def log(message: str) -> None:
    RUN.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(f"{now_iso()} {message}\n")


def load_state() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log(f"state load failed, starting fresh: {exc!r}")
        return {}


def save_state(state: dict) -> None:
    RUN.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def notify(title: str, message: str) -> None:
    log(f"NOTIFY [{title}] {message}")
    script = (
        f"display notification {json.dumps(message, ensure_ascii=False)} "
        f"with title {json.dumps(title, ensure_ascii=False)}"
    )
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            check=False,
            capture_output=True,
            timeout=5,
        )
    except Exception as exc:
        log(f"notification failed: {exc!r}")


def alert(state: dict, key: str, title: str, message: str, cooldown: int = 1800) -> None:
    alerts = state.setdefault("alerts", {})
    last = float(alerts.get(key) or 0)
    if time.time() - last >= cooldown:
        notify(title, message)
        alerts[key] = time.time()


def http_json(url: str, headers: dict[str, str] | None = None, timeout: int = 15):
    request = urllib.request.Request(url, headers=headers or {})
    if url.startswith("https://"):
        with urllib.request.urlopen(request, timeout=timeout, context=SSL_CONTEXT) as response:
            return json.loads(response.read().decode("utf-8"))
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def read_config() -> tuple[dict, str]:
    raw = CONFIG_PATH.read_text(encoding="utf-8")
    return tomllib.loads(raw), raw


def route_info(config: dict) -> dict:
    provider = config.get("model_provider")
    providers = config.get("model_providers")
    table = providers.get(provider) if isinstance(providers, dict) else None
    if not isinstance(table, dict):
        table = {}
    return {
        "provider": provider,
        "base_url": table.get("base_url"),
        "requires_openai_auth": table.get("requires_openai_auth"),
        "has_bearer_token": bool(table.get("experimental_bearer_token")),
        "top_level_openai_base_url": config.get("openai_base_url"),
    }


def route_mode(route: dict) -> str:
    """Return how the current Codex route authenticates."""
    provider = route.get("provider")
    top = (route.get("top_level_openai_base_url") or "").rstrip("/")
    if provider in (None, "openai") and top == RELAY_BASE_URL.rstrip("/"):
        return "official-relay"
    if (
        provider not in (None, "openai")
        and route.get("requires_openai_auth") is not True
        and route.get("has_bearer_token") is True
    ):
        return "api"
    return "other"


def enforce_requires_openai_auth_false(provider: str) -> bool:
    """Rewrite requires_openai_auth under [model_providers.<provider>]."""
    if not provider or provider == "openai":
        return False
    headers = {
        f"[model_providers.{provider}]",
        f'[model_providers."{provider}"]',
        f"[model_providers.'{provider}']",
    }
    lines = CONFIG_PATH.read_text(encoding="utf-8").splitlines(keepends=True)
    section = ""
    changed = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped
            continue
        if section in headers and re.match(
            r"^\s*requires_openai_auth\s*=\s*true\s*(?:#.*)?$", line
        ):
            indent = line[: len(line) - len(line.lstrip())]
            lines[index] = f"{indent}requires_openai_auth = false\n"
            changed = True
    if changed:
        tmp = CONFIG_PATH.with_suffix(".guard.tmp")
        tmp.write_text("".join(lines), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
    return changed


def local_api_key(route: dict) -> str | None:
    try:
        key = RELAY_KEY_PATH.read_text(encoding="utf-8").strip()
        if key:
            return key
    except OSError:
        pass
    try:
        config, _ = read_config()
        provider = config.get("model_provider")
        providers = config.get("model_providers")
        table = providers.get(provider) if isinstance(providers, dict) else None
        if isinstance(table, dict):
            token = table.get("experimental_bearer_token")
            if isinstance(token, str) and token.strip():
                return token.strip()
    except Exception:
        pass
    return None


def check_codex_config(state: dict) -> None:
    try:
        config, _ = read_config()
    except Exception as exc:
        log(f"config read failed: {exc!r}")
        alert(state, "config_read", "Codex 配置读取失败", f"无法读取 ~/.codex/config.toml: {exc!r}")
        return

    route = route_info(config)
    if (
        route.get("provider") not in (None, "openai")
        and route.get("requires_openai_auth") is True
        and route.get("has_bearer_token") is True
    ):
        if enforce_requires_openai_auth_false(route["provider"]):
            log(f"repaired requires_openai_auth true -> false for provider {route['provider']!r}")
            alert(
                state,
                "api_auth_repair",
                "已切回纯 API 模式",
                "检测到 CC Switch 把当前 API provider 的 requires_openai_auth 写成了 true，已自动改回 false。若 ChatGPT 已在运行，请重启客户端让配置生效。",
                cooldown=600,
            )
            try:
                config, _ = read_config()
                route = route_info(config)
            except Exception:
                pass
    mode = route_mode(route)
    state["route_mode"] = mode
    signature = json.dumps(route, sort_keys=True, ensure_ascii=False)
    if state.get("route_signature") != signature:
        state["route_signature"] = signature
        log(f"route: {signature}")

    if mode in {"official-relay", "api"}:
        state.get("alerts", {}).pop("route_drift", None)
    else:
        log(f"route drift: mode={mode} route={json.dumps(route, ensure_ascii=False)}")
        if route.get("provider") in (None, "openai") and not route.get(
            "top_level_openai_base_url"
        ):
            detail = "Codex 正在使用官方 openai provider 且没有指向本地中继，模型请求会消耗官方额度。"
        else:
            detail = "当前 provider 没有可用的 API key，或 requires_openai_auth 仍为 true。"
        detail += " 纯 API 模式需要 API-key provider + experimental_bearer_token，且 requires_openai_auth=false。"
        alert(
            state,
            "route_drift",
            "Codex API 模式/路由异常",
            f"{detail} 当前 provider={route.get('provider')!r}, base_url={route.get('base_url')!r}, "
            f"openai_base_url={route.get('top_level_openai_base_url')!r}, "
            f"requires_openai_auth={route.get('requires_openai_auth')!r}",
            cooldown=1800,
        )


def check_local_sub2api(state: dict) -> None:
    try:
        health = http_json(LOCAL_HEALTH_URL, timeout=5)
        if health.get("status") != "ok":
            raise RuntimeError(f"unexpected health: {health!r}")
        if not state.get("local_healthy", False):
            log("local sub2API healthy")
        state["local_healthy"] = True
        state.get("alerts", {}).pop("local_health", None)
    except Exception as exc:
        if state.get("local_healthy", True):
            log(f"local sub2API health failed: {exc!r}")
        state["local_healthy"] = False
        alert(
            state,
            "local_health",
            "本地 sub2API 不可用",
            f"127.0.0.1:18088 健康检查失败：{exc!r}",
            cooldown=900,
        )
        return

    try:
        relay = http_json(RELAY_HEALTH_URL, timeout=5)
        if relay.get("status") != "ok":
            raise RuntimeError(f"unexpected relay health: {relay!r}")
        if not state.get("relay_healthy", False):
            log("local relay healthy")
        state["relay_healthy"] = True
        state.get("alerts", {}).pop("relay_health", None)
    except Exception as exc:
        if state.get("relay_healthy", True):
            log(f"local relay health failed: {exc!r}")
        state["relay_healthy"] = False
        alert(
            state,
            "relay_health",
            "本地中继不可用",
            f"127.0.0.1:15799 健康检查失败：{exc!r}",
            cooldown=600,
        )

    last = float(state.get("local_usage_checked_at") or 0)
    if time.time() - last < LOCAL_USAGE_CHECK_INTERVAL:
        return
    key = local_api_key(None)
    if not key:
        alert(state, "local_key", "本地 sub2API Key 缺失", "无法读取 ~/.codex/sub2api_relay_key 或 config.toml 里的 Bearer token", cooldown=3600)
        return
    try:
        usage = http_json(LOCAL_USAGE_URL, {"Authorization": f"Bearer {key}"}, timeout=10)
        if usage.get("isValid") is False:
            raise RuntimeError("usage script reports isValid=false")
        today = datetime.now().astimezone().date().isoformat()
        daily = next((d for d in usage.get("daily_usage", []) if d.get("date") == today), {})
        cost = daily.get("actual_cost", daily.get("cost"))
        balance = usage.get("balance")
        state["local_usage_checked_at"] = time.time()
        state["local_balance"] = balance
        state["local_daily_cost"] = cost
        if usage.get("mode"):
            state["local_mode"] = usage.get("mode")
        log(f"local usage: balance={balance} today_actual_cost={cost} mode={usage.get('mode')}")
        state.get("alerts", {}).pop("local_usage", None)
    except Exception as exc:
        log(f"local usage check failed: {exc!r}")
        alert(
            state,
            "local_usage",
            "本地 sub2API 用量查询失败",
            f"/v1/usage 查询失败：{exc!r}",
            cooldown=1800,
        )


def check_account_login(state: dict) -> None:
    try:
        auth = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
        tokens = auth.get("tokens") or {}
        present = (
            auth.get("auth_mode") == "chatgpt"
            and bool(tokens.get("access_token"))
            and bool(tokens.get("refresh_token"))
        )
        state["account_login_present"] = present
        state["account_login_checked_iso"] = now_iso()
        if present:
            state.get("alerts", {}).pop("account_login", None)
        else:
            log("ChatGPT account login is missing or incomplete in auth.json")
            alert(
                state,
                "account_login",
                "ChatGPT 账号登录缺失",
                "~/.codex/auth.json 里没有完整的 ChatGPT 登录信息，请检查账号登录；本地 sub2API 路由不受影响。",
                cooldown=3600,
            )
    except Exception as exc:
        state["account_login_present"] = False
        state["account_login_checked_iso"] = now_iso()
        log(f"account login check failed: {exc!r}")
        alert(
            state,
            "account_login",
            "ChatGPT 账号登录检查失败",
            f"无法检查 ~/.codex/auth.json：{exc!r}",
            cooldown=3600,
        )


def check_official_credits(state: dict) -> None:
    last = float(state.get("official_checked_at") or 0)
    if time.time() - last < OFFICIAL_CHECK_INTERVAL:
        return
    state["official_checked_at"] = time.time()
    try:
        auth = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
        tokens = auth.get("tokens") or {}
        headers = {
            "authorization": f"Bearer {tokens.get('access_token', '')}",
            "chatgpt-account-id": tokens.get("account_id", ""),
            "User-Agent": "codex_cli_rs/0.0.0",
        }
        data = http_json(OFFICIAL_USAGE_URL, headers, timeout=20)
        credits = data.get("credits") or {}
        rate_limit = data.get("rate_limit") or {}
        balance_raw = credits.get("balance")
        balance = float(balance_raw) if balance_raw is not None else None
        primary = rate_limit.get("primary_window") or {}
        allowed = rate_limit.get("allowed")
        used = primary.get("used_percent")
        prev_checked = state.get("official_checked_iso")
        prev_allowed = state.get("official_rate_limit_allowed")
        prev_used = state.get("official_primary_used_percent")
        state["official_failure_count"] = 0
        state["official_rate_limit_allowed"] = allowed
        state["official_rate_limit_reached"] = rate_limit.get("limit_reached")
        state["official_primary_used_percent"] = used
        state["official_primary_reset_at"] = primary.get("reset_at")
        state["official_credits_has_credits"] = credits.get("has_credits")
        state["official_credits_balance"] = balance
        state["official_checked_iso"] = now_iso()
        if prev_checked:
            if prev_allowed is False and allowed is True:
                notify(
                    "官方 ChatGPT 额度恢复可用",
                    f"官方周额度窗口已恢复（当前已用 {used}%）。可以在 ChatGPT 里查看并决定是否切回官方额度。",
                )
            elif prev_allowed is True and allowed is False:
                notify(
                    "官方 ChatGPT 额度已用完",
                    f"官方额度现在不可用（已用 {used}%）；Codex 的本地 sub2API 路由不受影响。",
                )
            elif (
                prev_used is not None
                and used is not None
                and float(prev_used) >= 100
                and float(used) < 100
            ):
                notify(
                    "官方 ChatGPT 周额度已重置",
                    f"官方周额度已从 {prev_used}% 重置为 {used}%。",
                )
        if balance is None:
            log(f"official credits missing: {json.dumps(data.get('credits'), ensure_ascii=False)}")
            return

        high = state.get("official_credits_high_water")
        last_alerted = state.get("official_credits_last_alerted")
        if high is None or balance > float(high) + CREDIT_EPSILON:
            state["official_credits_high_water"] = balance
            state["official_credits_last_alerted"] = balance
            log(f"official credits reference set/raised: {balance}")
        else:
            if last_alerted is None:
                last_alerted = high
                state["official_credits_last_alerted"] = high
            if balance < float(last_alerted) - CREDIT_EPSILON:
                decrease = float(last_alerted) - balance
                log(
                    f"official credits DECREASED by {decrease:.6f}: "
                    f"{last_alerted} -> {balance}"
                )
                notify(
                    "官方 ChatGPT 额度被消耗",
                    f"credits 余额 {last_alerted} → {balance}（减少 {decrease:.4f}）。当前模型请求应经 15799 中继走本地 sub2API；请检查是否切到了官方直连或启用了消耗官方额度的功能。",
                )
                state["official_credits_last_alerted"] = balance
        state.get("alerts", {}).pop("official_check", None)
    except Exception as exc:
        failures = int(state.get("official_failure_count") or 0) + 1
        state["official_failure_count"] = failures
        log(f"official quota check failed ({failures}): {exc!r}")
        if failures >= OFFICIAL_FAILURE_ALERT_THRESHOLD:
            alert(
                state,
                "official_check",
                "官方额度监控失败",
                f"连续 {failures} 次无法读取官方额度：{exc!r}",
                cooldown=1800,
            )


def run_once() -> int:
    RUN.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        state = load_state()
        check_codex_config(state)
        check_account_login(state)
        check_local_sub2api(state)
        check_official_credits(state)
        state["last_run"] = now_iso()
        save_state(state)
    return 0


def print_status() -> int:
    state = load_state()
    try:
        config, _ = read_config()
        route = route_info(config)
    except Exception as exc:
        route = {"error": repr(exc)}
    print(json.dumps({"route": route, "state": state}, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] in {"--status", "status"}:
        return print_status()
    return run_once()


if __name__ == "__main__":
    raise SystemExit(main())
