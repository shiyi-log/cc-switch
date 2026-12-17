#!/usr/bin/env python3
"""Keep the CC Switch codex route healthy: circuit breaker + wedged bridge.

Two failure modes are handled, both of which used to leave the user stuck on
``exceeded retry limit, last status: 429`` until they intervened by hand:

1. **CC Switch circuit breaker** — after a few failures CC Switch opens it
   (``所有供应商已熔断``) and rejects everything for at least
   ``circuit_timeout_seconds`` (60s), even after the network recovered.  The
   watchdog sees ``FO-004``/``CB-001``/``CB-003`` in the CC Switch log and sends
   a tiny ``reasoning.effort=low`` probe through the proxy every 10s.  Open or
   half-open probes are forwarded with a 4xx/5xx and do not count; once the
   bridge recovers the first HTTP 2xx counts as one success and a second 2xx a
   few seconds later closes the breaker (``circuit_success_threshold=2``).

2. **A wedged bridge process** — a long-lived uvicorn process can end up with
   stale connector state (typically after a macOS sleep/wake or a network route
   change): every upstream attempt fails with
   ``All connection attempts failed`` while the host network is perfectly fine.
   When probes keep coming back 429 with that message and a fresh check shows
   the bridge's ``/api/health`` and the local sub2api are reachable, the
   watchdog restarts the bridge once (30-minute guard) using
   ``scripts/bridge_launcher.py`` and keeps healing the breaker.

Idle cost: zero (it only tails a log file).  A healed incident normally costs
1-2 low-effort probes (~2s each).

Usage::

    nohup .venv/bin/python scripts/cc_breaker_watchdog.py \\
        >> .run/breaker-watchdog.out 2>&1 &

    .venv/bin/python scripts/cc_breaker_watchdog.py --status
    .venv/bin/python scripts/cc_breaker_watchdog.py --probe      # manual probe
    .venv/bin/python scripts/cc_breaker_watchdog.py --no-restart-bridge  # heal only
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

HOME = Path.home()
ROOT = Path(__file__).resolve().parent.parent
CC_LOG = HOME / ".cc-switch" / "logs" / "cc-switch.log"
CC_DB = HOME / ".cc-switch" / "cc-switch.db"
RUN = ROOT / ".run"
WATCHDOG_LOG = RUN / "breaker-watchdog.log"
PID_FILE = RUN / "breaker-watchdog.pid"
BRIDGE_PID_FILE = RUN / "bridge.pid"
RESTART_STATE = RUN / "breaker-watchdog-restart.json"
BRIDGE_HEALTH = "http://127.0.0.1:8000/api/health"
SUB2API_HEALTH = "http://127.0.0.1:18088/health"
PROXY_URL = "http://127.0.0.1:15721/v1/responses"
LAUNCHER = ROOT / "scripts" / "bridge_launcher.py"
DEFAULT_MODEL = "gpt-6.1-sol"

FUSE_MARKERS = ("FO-004", "CB-001", "CB-003")  # open / half-open / failed trial
CLOSED_MARKER = "CB-002"                       # half-open -> closed
FORWARD_FAIL_MARKER = "FWD-003"
WEDGED_MARKER = "all connection attempts failed"

LOG_POLL_SECONDS = 2.0
FUSE_PROBE_SECONDS = 10.0
SUCCESS_PROBE_SECONDS = 4.0
SLOW_MODE_AFTER_SECONDS = 900.0   # after 15 min keep probing, just slower
SLOW_PROBE_SECONDS = 60.0         # one cheap probe per minute while still fused
SLOW_LOG_EVERY = 10               # log a heartbeat every N slow probes
RESTART_GUARD_SECONDS = 1800.0
PROBE_TIMEOUT_SECONDS = 90.0


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def log(message: str) -> None:
    RUN.mkdir(parents=True, exist_ok=True)
    with WATCHDOG_LOG.open("a", encoding="utf-8") as handle:
        handle.write(f"{_now()} {message}\n")


def _provider_health_ok() -> bool | None:
    """Best-effort read of CC Switch's persisted provider health.

    The in-memory circuit breaker is authoritative, but if the log tail was
    rotated/truncated before we started, this tells us a breaker was left open
    and healing should begin immediately.
    """
    try:
        con = sqlite3.connect(f"file:{CC_DB}?mode=ro", uri=True, timeout=3)
        try:
            row = con.execute(
                "SELECT is_healthy FROM provider_health WHERE app_type='codex' LIMIT 1"
            ).fetchone()
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - best effort only
        return None
    if row is None:
        return None
    return bool(row[0])


def _read_tail_lines(path: Path, count: int = 400) -> list[str]:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 262144))
            data = handle.read()
    except OSError:
        return []
    return data.decode("utf-8", "replace").splitlines()[-count:]


def _breaker_open_from_lines(lines: list[str]) -> bool:
    for line in reversed(lines):
        if CLOSED_MARKER in line:
            return False
        if any(marker in line for marker in FUSE_MARKERS):
            return True
        if FORWARD_FAIL_MARKER in line and WEDGED_MARKER in line.lower():
            return True
    return False


def _http_ok(url: str, timeout: float = 5.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return 200 <= response.status < 300
    except Exception:  # noqa: BLE001 - any failure means "not reachable"
        return False


def probe(model: str) -> tuple[int | None, str, float]:
    """Send one tiny non-streaming request through the CC Switch proxy."""
    body = json.dumps(
        {
            "model": model,
            "instructions": "You are a circuit-breaker probe.",
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Reply with exactly: ok"}],
                }
            ],
            "stream": False,
            "store": False,
            "reasoning": {"effort": "low"},
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        PROXY_URL,
        data=body,
        method="POST",
        headers={
            "content-type": "application/json",
            "authorization": "Bearer PROXY_MANAGED",
            "originator": "codex_cli_rs",
            "user-agent": "codex-breaker-watchdog/1.1",
            "session_id": "cc-breaker-watchdog",
        },
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT_SECONDS) as response:
            payload = response.read(4096).decode("utf-8", "replace")
            return response.status, payload, time.monotonic() - started
    except urllib.error.HTTPError as exc:
        try:
            payload = exc.read(4096).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - best effort body
            payload = ""
        return exc.code, payload, time.monotonic() - started
    except Exception as exc:  # noqa: BLE001 - network failures are retried
        return None, str(exc), time.monotonic() - started


def _read_bridge_pid() -> int:
    try:
        return int(BRIDGE_PID_FILE.read_text().strip())
    except (OSError, ValueError):
        return 0


def _restart_guard_ok() -> bool:
    try:
        data = json.loads(RESTART_STATE.read_text())
        last = float(data.get("ts", 0))
    except (OSError, ValueError, json.JSONDecodeError):
        last = 0.0
    return time.time() - last >= RESTART_GUARD_SECONDS


def _mark_restart() -> None:
    try:
        RESTART_STATE.write_text(json.dumps({"ts": time.time(), "at": _now()}))
    except OSError:
        pass


def restart_bridge() -> bool:
    """Restart the wedged bridge process; returns True when healthy again."""
    if not _restart_guard_ok():
        log("bridge restart skipped: 30-minute guard still active")
        return False
    if not LAUNCHER.exists():
        log(f"bridge restart skipped: launcher not found at {LAUNCHER}")
        return False
    old_pid = _read_bridge_pid()
    if not _http_ok(BRIDGE_HEALTH):
        log("bridge restart skipped: bridge health endpoint is not answering")
        return False
    if not _http_ok(SUB2API_HEALTH):
        log("bridge restart skipped: local sub2api is not reachable, likely a host network issue")
        return False
    log(f"restarting bridge (old pid {old_pid})")
    _mark_restart()
    try:
        with (RUN / "bridge.log").open("ab") as log_handle:
            proc = subprocess.Popen(
                [sys.executable, str(LAUNCHER)],
                cwd=str(ROOT),
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError as exc:
        log(f"bridge restart failed to spawn launcher: {exc}")
        return False
    time.sleep(0.8)  # let the launcher start retrying the bind before we release it
    if old_pid:
        try:
            os.kill(old_pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 60.0
    while time.time() < deadline:
        if proc.poll() is not None:
            log(f"bridge restart aborted: launcher exited with {proc.returncode}")
            return False
        if _http_ok(BRIDGE_HEALTH):
            BRIDGE_PID_FILE.write_text(str(proc.pid))
            log(f"bridge restarted, new pid {proc.pid}")
            return True
        time.sleep(0.4)
    log("bridge restart timed out; check .run/bridge.log")
    return False


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _acquire_pid_file() -> bool:
    PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    if PID_FILE.exists():
        try:
            other = int(PID_FILE.read_text().strip())
        except (OSError, ValueError):
            other = 0
        if other and other != os.getpid() and _pid_alive(other):
            return False
    PID_FILE.write_text(str(os.getpid()))
    return True


def _release_pid_file() -> None:
    try:
        if PID_FILE.read_text().strip() == str(os.getpid()):
            PID_FILE.unlink()
    except OSError:
        pass


def show_status(model: str) -> int:
    lines = _read_tail_lines(CC_LOG)
    open_now = _breaker_open_from_lines(lines)
    last = ""
    for line in reversed(lines):
        if any(marker in line for marker in (*FUSE_MARKERS, CLOSED_MARKER)):
            last = line.strip()
            break
    try:
        pid = int(PID_FILE.read_text().strip())
        running = f"running (pid {pid})" if _pid_alive(pid) else "not running"
    except (OSError, ValueError):
        running = "not running"
    print(f"watchdog:     {running}")
    print(f"breaker:      {'OPEN / half-open' if open_now else 'closed'}")
    print(f"last event:   {last or '(none in tail)'}")
    print(f"probe model:  {model}")
    print(f"bridge health:{' OK' if _http_ok(BRIDGE_HEALTH) else ' DOWN'}")
    print(f"sub2api:      {'OK' if _http_ok(SUB2API_HEALTH) else 'DOWN'}")
    try:
        data = json.loads(RESTART_STATE.read_text())
        print(f"last restart: {data.get('at', '?')}")
    except (OSError, ValueError, json.JSONDecodeError):
        print("last restart: none")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default=os.environ.get("CC_BREAKER_WATCHDOG_MODEL", DEFAULT_MODEL))
    parser.add_argument("--no-restart-bridge", action="store_true", help="never restart the bridge")
    parser.add_argument("--status", action="store_true", help="print state and exit")
    parser.add_argument("--probe", action="store_true", help="send one manual probe and exit")
    args = parser.parse_args(argv)

    if args.status:
        return show_status(args.model)

    if args.probe:
        status, payload, elapsed = probe(args.model)
        print(f"probe HTTP={status} elapsed={elapsed:.1f}s payload={payload[:200]!r}")
        return 0 if status is not None and 200 <= status < 300 else 1

    if not _acquire_pid_file():
        print("another cc_breaker_watchdog instance is already running", file=sys.stderr)
        return 1

    def _stop(signum, _frame):  # noqa: ANN001 - signal handler
        log(f"stopping (signal {signum})")
        _release_pid_file()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    try:
        offset = CC_LOG.stat().st_size if CC_LOG.exists() else 0
        initial_lines = _read_tail_lines(CC_LOG)
        healing = _breaker_open_from_lines(initial_lines)
        if not healing and _provider_health_ok() is False:
            healing = True
            log("provider_health is unhealthy at startup, healing from the start")
        heal_started = time.monotonic()
        next_probe = heal_started
        successes = 0
        wedged_count = 0
        slow_mode_logged = False
        slow_probes = 0
        log(
            f"started (pid {os.getpid()}, model={args.model}, "
            f"breaker={'open' if healing else 'closed'}, "
            f"auto_restart={'off' if args.no_restart_bridge else 'on'})"
        )

        while True:
            time.sleep(LOG_POLL_SECONDS)
            if not CC_LOG.exists():
                continue
            size = CC_LOG.stat().st_size
            if size < offset:  # log rotated / truncated
                offset = 0
            if size > offset:
                with CC_LOG.open("rb") as handle:
                    handle.seek(offset)
                    chunk = handle.read(size - offset)
                offset = size
                for line in chunk.decode("utf-8", "replace").splitlines():
                    if any(marker in line for marker in FUSE_MARKERS):
                        if not healing:
                            healing = True
                            heal_started = time.monotonic()
                            next_probe = heal_started
                            successes = 0
                            wedged_count = 0
                            log("breaker open detected, start healing")
                    elif FORWARD_FAIL_MARKER in line and WEDGED_MARKER in line.lower():
                        if not healing:
                            healing = True
                            heal_started = time.monotonic()
                            next_probe = heal_started
                            successes = 0
                            wedged_count = 0
                            log("wedged-bridge 429 detected, start healing")
                    elif CLOSED_MARKER in line and healing:
                        healing = False
                        log(f"breaker closed (CB-002) after {successes} successful probe(s)")

            if not healing:
                continue
            now = time.monotonic()
            in_slow_mode = now - heal_started > SLOW_MODE_AFTER_SECONDS
            if in_slow_mode and not slow_mode_logged:
                slow_mode_logged = True
                log(
                    "still fused after 15 min; switching to slow probes every "
                    f"{SLOW_PROBE_SECONDS:.0f}s until the breaker closes"
                )
            if now < next_probe:
                continue

            status, payload, elapsed = probe(args.model)
            lowered = payload.lower()
            base_interval = SLOW_PROBE_SECONDS if in_slow_mode else FUSE_PROBE_SECONDS
            if in_slow_mode:
                slow_probes += 1
                if slow_probes % SLOW_LOG_EVERY == 0:
                    log(
                        f"still healing after {int(now - heal_started)}s "
                        f"(last probe HTTP {status})"
                    )
            if status is None:
                log(f"probe failed at transport level: {payload[:160]}")
                next_probe = time.monotonic() + base_interval
            elif 200 <= status < 300:
                successes += 1
                wedged_count = 0
                slow_probes = 0
                log(
                    f"probe forwarded (HTTP {status}, {elapsed:.1f}s), "
                    f"success {successes}/2"
                )
                if successes >= 2:
                    healing = False
                    slow_mode_logged = False
                    log("breaker healed by watchdog")
                else:
                    next_probe = time.monotonic() + SUCCESS_PROBE_SECONDS
            else:
                successes = 0
                if status == 503 and "熔断" in payload:
                    # Breaker still open: free rejection, just wait for half-open.
                    next_probe = time.monotonic() + base_interval
                elif WEDGED_MARKER in lowered:
                    wedged_count += 1
                    log(
                        f"probe got HTTP {status}: bridge cannot open any upstream "
                        f"connection ({wedged_count}/2)"
                    )
                    if wedged_count >= 2 and not args.no_restart_bridge:
                        restarted = restart_bridge()
                        wedged_count = 0
                        if restarted:
                            next_probe = time.monotonic() + 2.0
                        else:
                            next_probe = time.monotonic() + base_interval
                    else:
                        next_probe = time.monotonic() + base_interval
                else:
                    log(f"probe got HTTP {status} ({payload[:120]!r})")
                    next_probe = time.monotonic() + base_interval
    finally:
        _release_pid_file()


if __name__ == "__main__":
    sys.exit(main())
