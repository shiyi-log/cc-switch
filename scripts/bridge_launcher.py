#!/usr/bin/env python
"""Launch the bridge on 127.0.0.1:8000 with a pre-bound listening socket.

The bridge is restarted by another process that together serves CC Switch's
local proxy.  Binding the socket *before* importing Django closes the
connection-refused window almost completely: this script retries ``bind`` every
5 ms, so as soon as the old process releases the port (uvicorn closes listening
sockets at the start of its graceful shutdown) the new listener is up and
incoming connections queue in the accept backlog while the app imports.
"""

import os
import socket
import sys
import time

sys.path.insert(0, os.getcwd())

sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
deadline = time.monotonic() + 120.0
while True:
    try:
        sock.bind(("127.0.0.1", 8000))
        break
    except OSError:
        if time.monotonic() > deadline:
            raise
        time.sleep(0.005)
sock.listen(2048)

import uvicorn  # noqa: E402 - imported only after the port is listening

# The in-flight counters live in SQLite and are decremented by each request's
# finalizer.  A killed/restarted process loses its finalizers, leaving the
# counters permanently above zero; enough stale entries silently mark healthy
# accounts as "inflight full" and route every request to slower fallbacks.
# This process is the only worker, so reset them once before serving.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "cc_switch.settings")
try:
    import django

    django.setup()
    from bridge.models import Account

    stale = Account.objects.filter(inflight__gt=0).update(inflight=0)
    if stale:
        print(f"reset stale inflight counters on {stale} account(s)", flush=True)
except Exception as exc:  # noqa: BLE001 - startup must not depend on this
    print(f"warning: could not reset stale inflight counters: {exc}", flush=True)

config = uvicorn.Config(
    "cc_switch.asgi:application",
    host="127.0.0.1",
    port=8000,
    log_level="info",
    # Restarts happen while long SSE requests are running; do not let a graceful
    # shutdown wait for one of them to finish (that used to take minutes).
    timeout_graceful_shutdown=10,
)
server = uvicorn.Server(config)
server.run(sockets=[sock])
