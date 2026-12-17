#!/bin/bash
# Start the local sub2api dependency after login/reboot, idempotently.
#
#   OrbStack (docker) -> local sub2api (127.0.0.1:18088)
#
# Since 2026-12-16 Codex uses local sub2api directly (CC Switch provider
# "本地中转"). The standalone CC Switch bridge (127.0.0.1:8000) and its
# cc_breaker_watchdog are retired and are no longer started here.
#
# CC Switch starts at login on its own; OrbStack + sub2api do not.
# Only starts what is down; never kills/restarts a healthy process.  Safe to
# run manually at any time:  bash scripts/boot_chain.sh
# Installed as a LaunchAgent (label com.shiyi.cc-switch-chain).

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

# 1. OrbStack + local sub2api (the direct Codex upstream).
if http_ok http://127.0.0.1:18088/health; then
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
      http_ok http://127.0.0.1:18088/health && break
      sleep 1
    done
    if http_ok http://127.0.0.1:18088/health; then
      log "sub2api healthy"
    else
      log "sub2api did NOT become healthy; see .run/boot-chain.log and docker logs"
    fi
  else
    log "docker unavailable after 120s; sub2api left down"
  fi
fi

sub2api_state=down; http_ok http://127.0.0.1:18088/health && sub2api_state=ok
log "boot_chain done: sub2api=$sub2api_state"
