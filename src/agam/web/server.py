"""Loopback-only, read-only HTTP server for the Agam UI."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import sqlite3
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

from agam.web import auth, data, service

STATIC = Path(__file__).parent / "static"
PAGES = {"/", "/memory", "/graph", "/sessions", "/vaults", "/health"}
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}
HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
        "img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def static_files() -> dict[str, Path]:
    return {
        "/static/" + path.relative_to(STATIC).as_posix(): path
        for path in STATIC.rglob("*")
        if path.suffix in TYPES
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "agam"
    sys_version = ""
    timeout = 15

    def log_message(self, *_args) -> None:
        """Requests can hold search text, so they are never logged."""

    def _send(self, status: int, body: bytes, kind: str, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        for name, value in HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, value: object) -> None:
        self._send(status, json.dumps(value).encode(), "application/json")

    def _host_allowed(self) -> bool:
        # A rebinding attack reaches this port under the attacker's host name.
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def do_GET(self) -> None:
        if not self._host_allowed():
            self._json(403, {"error": "host_not_allowed"})
            return
        url = urlsplit(self.path)
        if url.path.startswith("/api/"):
            self._api(url.path[5:], url.query)
            return
        path = STATIC / "index.html" if url.path in PAGES else static_files().get(url.path)
        if path is None:
            self._json(404, {"error": "not_found"})
            return
        cache = "max-age=604800" if path.suffix == ".woff2" else "no-store"
        self._send(200, path.read_bytes(), TYPES[path.suffix], cache)

    do_HEAD = do_GET

    def _api(self, name: str, query: str) -> None:
        if name == "ping":
            self._json(200, {"app": "agam", "instance": self.server.instance})
            return
        key = auth.load_key()
        if name == "session":
            ticket = self.headers.get("X-Agam-Ticket", "")
            if key and self.server.redeem(key, ticket):
                self._json(200, {"token": auth.session_token(key)})
            else:
                self._json(401, {"error": "ticket_expired"})
            return
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        if not (key and scheme == "Bearer" and auth.check_token(key, token)):
            self._json(401, {"error": "locked"})
            return
        reader = data.READERS.get(name)
        if reader is None:
            self._json(404, {"error": "not_found"})
            return
        params = {name: values[0] for name, values in parse_qs(query).items()}
        try:
            result = reader(params)
        except data.Unavailable as exc:
            self._json(503, {"error": str(exc)})
        except sqlite3.Error:
            self._json(503, {"error": "graph_unreadable"})
        except Exception as exc:  # noqa: BLE001 -- one bad file must not stop the UI
            print(f"agam ui: {name} failed: {type(exc).__name__}", file=sys.stderr, flush=True)
            self._json(500, {"error": "read_failed"})
        else:
            self._json(200 if result is not None else 404, result)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args) -> None:
        super().__init__(*args)
        # A fresh challenge invalidates *all* previous codes on restart.
        self.instance = secrets.token_hex(16)
        self._redeemed: dict[str, int] = {}
        self._redeem_lock = threading.Lock()

    def redeem(self, key: bytes, ticket: str) -> bool:
        """Accept each ticket once, so a copied one is useless."""
        with self._redeem_lock:
            now = time.time()
            if not auth.check_ticket(key, self.instance, ticket, now):
                return False
            self._redeemed = {code: end for code, end in self._redeemed.items() if end >= now}
            if ticket in self._redeemed:
                return False
            self._redeemed[ticket] = int(ticket.partition(".")[0]) + auth.TICKET_SECONDS
            return True


def main() -> int:
    port = service.port()
    try:
        server = Server(("127.0.0.1", port), Handler)
    except OSError as exc:
        print(f"agam ui: cannot use port {port}: {exc}", file=sys.stderr)
        return 1
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
