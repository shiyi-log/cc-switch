#!/usr/bin/env python3
"""Switch Codex/ChatGPT.app between the two ways of using the local sub2api relay.

Both modes keep ``~/.codex/auth.json`` (the ChatGPT account login) untouched and
route model traffic through ``scripts/codex_sub2api_relay.py`` -> local sub2api
(``127.0.0.1:18088``).

``custom`` (offline fallback, works without access to chatgpt.com)
    Codex uses a custom provider pointed at the relay.  The desktop app does not
    call the ChatGPT backend for workspace settings, so sending works offline.
    Sidebar shows the provider name (``custom``); the ChatGPT login is kept.

``official`` (current; displays the signed-in account and quota)
    Codex keeps the built-in ``openai`` provider (sidebar shows the signed-in
    account, e.g. 399@163.com) and ``openai_base_url`` points at the relay.  The
    desktop app also calls chatgpt.com for workspace settings/policy; while that
    host is unreachable the Composer shows "Couldn't load workspace settings"
    and blocks sending.  Use this mode when a working tunnel to chatgpt.com is
    available.

Usage::

    .venv/bin/python scripts/codex_account_mode.py status
    .venv/bin/python scripts/codex_account_mode.py custom|official

Restart ChatGPT.app (⌘Q, not just the window) after switching.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

CONFIG = Path.home() / ".codex" / "config.toml"
RELAY_BASE = "http://127.0.0.1:15799"

CUSTOM_BLOCK = f"""[model_providers.custom]
name = "custom"
base_url = "{RELAY_BASE}/v1"
wire_api = "responses"
requires_openai_auth = false
experimental_bearer_token = "relay-managed"
"""


def read_config() -> str:
    if not CONFIG.exists():
        raise SystemExit(f"{CONFIG} not found")
    return CONFIG.read_text(encoding="utf-8")


def strip_mode_keys(text: str) -> str:
    text = re.sub(r"^model_provider\s*=.*\n", "", text, flags=re.M)
    text = re.sub(r"^(openai_base_url|chatgpt_base_url)\s*=.*\n", "", text, flags=re.M)
    text = re.sub(r"\n\[model_providers\.custom\]\n(?:.*\n)*?(?=\n\[|\Z)", "\n", text)
    return text


def insert_before_first_table(text: str, block: str) -> str:
    first = re.search(r"^\[", text, flags=re.M)
    at = first.start() if first else len(text)
    prefix = text[:at].rstrip("\n")
    rest = text[at:]
    return (prefix + "\n\n" if prefix else "") + block + "\n" + rest


def set_mode(mode: str) -> None:
    text = strip_mode_keys(read_config())
    if mode == "custom":
        text = insert_before_first_table(text, 'model_provider = "custom"\n\n' + CUSTOM_BLOCK)
    elif mode == "official":
        text = insert_before_first_table(
            text, f'openai_base_url = "{RELAY_BASE}/v1"'
        )
    else:  # pragma: no cover - argparse guards this
        raise SystemExit(f"unknown mode: {mode}")
    CONFIG.write_text(text, encoding="utf-8")
    print(f"config.toml switched to {mode!r} mode (relay {RELAY_BASE})")
    print("restart ChatGPT.app (Cmd+Q) to pick it up")


def current_mode() -> str:
    text = read_config()
    if re.search(r'^model_provider\s*=\s*"custom"', text, flags=re.M):
        return "custom"
    if re.search(rf'^openai_base_url\s*=\s*"{re.escape(RELAY_BASE)}', text, flags=re.M):
        return "official"
    return "unknown"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["status", "custom", "official"])
    args = parser.parse_args(argv)
    if args.mode == "status":
        print(current_mode())
    else:
        set_mode(args.mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
