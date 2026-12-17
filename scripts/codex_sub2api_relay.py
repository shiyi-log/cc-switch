#!/usr/bin/env python3
"""Local relay: keep the Codex/ChatGPT account login while routing through sub2api.

Codex's built-in ``openai`` provider is the only one that shows the signed-in
ChatGPT account (bottom-left avatar/email).  It cannot carry a third-party API
key, and ``model_providers.openai`` may not be overridden.  So we keep Codex on
the official provider (OAuth token, account UI) and point ``openai_base_url`` at
this relay; the relay drops the ChatGPT credentials and forwards every request
to the local sub2api gateway with its ``sk-`` key.

Traffic path::

    ChatGPT.app / codex  --(ChatGPT OAuth)-->  127.0.0.1:15799  --(sk- key)-->  sub2api 127.0.0.1:18088

Configuration (environment variables, all optional):

====================  ==========================================  ==========================
``CODEX_RELAY_LISTEN`` listen address                             ``127.0.0.1:15799``
``CODEX_RELAY_UPSTREAM`` sub2api base URL                         ``http://127.0.0.1:18088``
``CODEX_RELAY_KEY``   sub2api API key (overrides file)            –
``CODEX_RELAY_KEY_FILE`` file mirroring the key                  ``~/.codex/sub2api_relay_key``
``CODEX_RELAY_LOG``   request log (one JSON line per request)     ``~/.codex/sub2api_relay.log``
``CODEX_RELAY_TIMEOUT`` upstream read timeout in seconds          ``900``
====================  ==========================================  ==========================

Only GET/POST/PUT/PATCH/DELETE are forwarded; ``GET /health`` answers locally.
The listener is meant for loopback use and must not be exposed publicly.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

# Headers that must not be copied from the Codex request to sub2api: the ChatGPT
# credentials are replaced by the gateway key, and hop-by-hop headers are dropped.
DROP_REQUEST_HEADERS = {
    "host",
    "authorization",
    "x-api-key",
    "chatgpt-account-id",
    "content-length",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "accept-encoding",
}
DROP_RESPONSE_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
CHUNK_SIZE = 64 * 1024


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def load_key() -> str:
    key = os.environ.get("CODEX_RELAY_KEY", "").strip()
    if key:
        return key
    path = Path(_env("CODEX_RELAY_KEY_FILE", "~/.codex/sub2api_relay_key")).expanduser()
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


class RelayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "codex-sub2api-relay/1.0"

    # -- helpers -----------------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # keep BaseHTTPRequestHandler quiet
        pass

    def _log(self, entry: dict) -> None:
        log_path: Path = self.server.log_path  # type: ignore[attr-defined]
        if log_path is None:
            return
        entry["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        try:
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length")
        if length:
            try:
                remaining = int(length)
            except ValueError:
                remaining = 0
            chunks = []
            while remaining > 0:
                chunk = self.rfile.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            return b"".join(chunks)
        if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            chunks = []
            while True:
                line = self.rfile.readline()
                if not line:
                    break
                try:
                    size = int(line.split(b";")[0].strip(), 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)  # trailing CRLF
            return b"".join(chunks)
        return b""

    # -- request dispatch --------------------------------------------------
    def do_GET(self) -> None:
        if urlsplit(self.path).path == "/health":
            self._send_json(200, {"status": "ok"})
            return
        self._proxy()

    def do_POST(self) -> None:
        self._proxy()

    def do_PUT(self) -> None:
        self._proxy()

    def do_PATCH(self) -> None:
        self._proxy()

    def do_DELETE(self) -> None:
        self._proxy()

    def _proxy(self) -> None:
        started = time.monotonic()
        key: str = self.server.api_key  # type: ignore[attr-defined]
        upstream = urlsplit(self.server.upstream)  # type: ignore[attr-defined]
        if not key:
            self._send_json(
                503,
                {"error": {"message": "relay has no sub2api key", "type": "relay_error"}},
            )
            self._log({"method": self.command, "path": self.path, "status": 503, "error": "no key"})
            return

        try:
            body = self._read_body()
        except (OSError, HTTPException) as exc:
            self._send_json(
                400, {"error": {"message": f"failed to read body: {exc}", "type": "relay_error"}}
            )
            return

        query = urlsplit(self.path)
        path = query.path
        if not path.startswith("/"):
            path = "/" + path
        upstream_base = f"{upstream.scheme}://{upstream.netloc}{upstream.path.rstrip('/')}"
        target = upstream_base + path
        if query.query:
            target += "?" + query.query

        headers = {
            name: value
            for name, value in self.headers.items()
            if name.lower() not in DROP_REQUEST_HEADERS
        }
        headers["Authorization"] = f"Bearer {key}"
        headers["Accept-Encoding"] = "identity"

        connection: HTTPConnection | None = None
        bytes_sent = 0
        try:
            connection = HTTPConnection(
                upstream.hostname or "127.0.0.1",
                upstream.port or 80,
                timeout=self.server.timeout_seconds,  # type: ignore[attr-defined]
            )
            connection.request(self.command, target, body=body or None, headers=headers)
            response = connection.getresponse()

            self.send_response(response.status, response.reason)
            for name, value in response.getheaders():
                if name.lower() not in DROP_RESPONSE_HEADERS:
                    self.send_header(name, value)
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            while True:
                chunk = response.read(CHUNK_SIZE)
                if not chunk:
                    break
                bytes_sent += len(chunk)
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (OSError, HTTPException) as exc:
            if not self.wfile.closed:
                try:
                    self._send_json(
                        502,
                        {
                            "error": {
                                "message": f"sub2api relay upstream error: {exc}",
                                "type": "upstream_error",
                            }
                        },
                    )
                except (BrokenPipeError, ConnectionResetError):
                    pass
            self._log(
                {
                    "method": self.command,
                    "path": self.path,
                    "target": target,
                    "status": 502,
                    "error": str(exc),
                }
            )
            return
        finally:
            if connection is not None:
                connection.close()

        status = response.status  # type: ignore[possibly-undefined]
        self._log(
            {
                "method": self.command,
                "path": self.path,
                "target": target,
                "status": status,
                "duration_ms": round((time.monotonic() - started) * 1000, 1),
                "bytes": bytes_sent,
            }
        )


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        upstream: str,
        api_key: str,
        log_path: Path | None,
        timeout_seconds: float,
    ) -> None:
        super().__init__(address, RelayHandler)
        self.upstream = upstream
        self.api_key = api_key
        self.log_path = log_path
        self.timeout_seconds = timeout_seconds


def main() -> int:
    listen = _env("CODEX_RELAY_LISTEN", "127.0.0.1:15799")
    host, _, port_text = listen.rpartition(":")
    host = host or "127.0.0.1"
    try:
        port = int(port_text)
    except ValueError:
        print(f"invalid CODEX_RELAY_LISTEN={listen!r}", file=sys.stderr)
        return 2

    upstream = _env("CODEX_RELAY_UPSTREAM", "http://127.0.0.1:18088").rstrip("/")
    key = load_key()
    log_path_text = _env("CODEX_RELAY_LOG", "~/.codex/sub2api_relay.log")
    log_path = Path(log_path_text).expanduser() if log_path_text else None
    timeout_seconds = float(_env("CODEX_RELAY_TIMEOUT", "900"))

    server = RelayServer((host, port), upstream, key, log_path, timeout_seconds)
    server.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    print(
        f"codex-sub2api-relay listening on http://{host}:{port} -> {upstream} "
        f"(key={'set' if key else 'MISSING'})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
