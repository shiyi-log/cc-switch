#!/bin/bash
# Start the Codex/CC Switch chain after login/reboot, idempotently.
#
#   OrbStack (docker) -> local sub2api (127.0.0.1:8080)
#   -> CC Switch bridge (127.0.0.1:8000) -> cc_breaker_watchdog
#
# CC Switch itself starts at login on its own; the three pieces below do not,
# which is why a reboot used to leave CC Switch fused with
# "所有供应商均已熔断" (bridge connection refused).
#
# Only starts what is down; never kills/restarts a healthy process.  Safe to
# run manually at any time:  bash scripts/boot_chain.sh
# Installed as a LaunchAgent by ../.run notes (label com.shiyi.cc-switch-chain).

set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RUN="$ROOT/.run"
LOG="$RUN/boot-chain.log"
SUB2API_DIR="/Users/shiyi/Documents/ChatGPT/sub2api-local"
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

mkdir -p "$RUN"
cd "$ROOT" || exit 1

log() { echo "$(date '+%Y-%m-%dT%H:%M:%S') $*" >> "$LOG"; }
http_ok() { curl -fsS -m 3 -o /dev/null "$1" >/dev/null 2>&1; }
docker_ok() { docker info >/dev/null 2>&1; }

log "boot_chain start (pid $$)"

# 1. Bridge first: it is the critical path for Codex and needs no Docker.
if http_ok http://127.0.0.1:8000/api/health; then
  log "bridge already healthy"
else
  log "starting bridge"
  nohup "$ROOT/.venv/bin/python" "$ROOT/scripts/bridge_launcher.py" \
    >> "$RUN/bridge.log" 2>&1 &
  echo $! > "$RUN/bridge.pid"
  for _ in $(seq 1 60); do
    http_ok http://127.0.0.1:8000/api/health && break
    sleep 1
  done
  if http_ok http://127.0.0.1:8000/api/health; then
    log "bridge healthy (pid $(cat "$RUN/bridge.pid" 2>/dev/null))"
  else
    log "bridge did NOT become healthy; see .run/bridge.log"
  fi
fi

# 2. OrbStack + local sub2api (one of the bridge's preferred upstreams).
if http_ok http://127.0.0.1:8080/health; then
  log "sub2api already healthy"
else
  if ! docker_ok; then
    log "starting OrbStack"
    open -a OrbStack >/dev/null 2>&1
    for _ in $(seq 1 120); do
      docker_ok && break
      sleep 1
    done
  fi
  if docker_ok; then
    log "docker up; ensuring sub2api containers"
    (cd "$SUB2API_DIR" && docker compose up -d >> "$LOG" 2>&1)
    for _ in $(seq 1 120); do
      http_ok http://127.0.0.1:8080/health && break
      sleep 1
    done
    if http_ok http://127.0.0.1:8080/health; then
      log "sub2api healthy"
    else
      log "sub2api did NOT become healthy; bridge will fail over to other upstreams"
    fi
  else
    log "docker unavailable after 120s; sub2api left down (bridge failover still works)"
  fi
fi

# 3. Breaker watchdog: heals a fused CC Switch breaker and restarts a wedged bridge.
watchdog_pid="$(cat "$RUN/breaker-watchdog.pid" 2>/dev/null || true)"
if [ -n "$watchdog_pid" ] && kill -0 "$watchdog_pid" 2>/dev/null; then
  log "breaker watchdog already running (pid $watchdog_pid)"
else
  log "starting breaker watchdog"
  nohup "$ROOT/.venv/bin/python" "$ROOT/scripts/cc_breaker_watchdog.py" \
    >> "$RUN/breaker-watchdog.out" 2>&1 &
  sleep 1
  log "breaker watchdog pid $(cat "$RUN/breaker-watchdog.pid" 2>/dev/null)"
fi

bridge_state=down; http_ok http://127.0.0.1:8000/api/health && bridge_state=ok
sub2api_state=down; http_ok http://127.0.0.1:8080/health && sub2api_state=ok
watchdog_state=down
watchdog_pid="$(cat "$RUN/breaker-watchdog.pid" 2>/dev/null || true)"
if [ -n "$watchdog_pid" ] && kill -0 "$watchdog_pid" 2>/dev/null; then
  watchdog_state=running
fi
log "boot_chain done: bridge=$bridge_state sub2api=$sub2api_state watchdog=$watchdog_state"
