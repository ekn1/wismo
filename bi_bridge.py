#!/usr/bin/env python3
"""WISMO dashboard bridge — static shell + proxied backend data on 8091.

Binds to loopback by default. To expose it on another interface set
WISMO_BRIDGE_HOST and WISMO_BRIDGE_TOKEN; every request must then carry the
token (``Authorization: Bearer``, ``X-WISMO-Bridge-Token``, or the cookie set
by opening a dashboard page once with ``?bridge_token=<token>``).
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import os
import socket
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
HOST = os.environ.get("WISMO_BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("WISMO_BRIDGE_PORT", "8091"))
BACKEND = "http://127.0.0.1:8081"
TOKEN = os.environ.get("WISMO_BRIDGE_TOKEN", "")
TOKEN_COOKIE = "wismo_bridge_token"
TOKEN_PARAM = "bridge_token"
ALLOWED_ORIGINS = frozenset(
    o.strip().rstrip("/")
    for o in os.environ.get(
        "WISMO_BRIDGE_ORIGINS", f"http://127.0.0.1:{PORT},http://localhost:{PORT}"
    ).split(",")
    if o.strip()
)
MAX_BODY = 1024 * 1024
REQUEST_TIMEOUT = 15

PAGES = {
    "/": "index.html",
    "/dashboard": "index.html",
    "/index.html": "index.html",
    "/bi": "bi.html",
    "/bi.html": "bi.html",
}
PROXY_GET_PATHS = frozenset({
    "/track",
    "/queue/status",
    "/queue/depth",
    "/healthz",
    "/api/status",
    "/api/track",
})
PROXY_POST_PATHS: frozenset[str] = frozenset()


def log(msg: str) -> None:
    print(f"[{datetime.utcnow().isoformat()}Z] {msg}", flush=True)


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def backend_proxy(method: str, path: str, query: str = "", body: bytes = b"") -> tuple[int, bytes]:
    url = f"{BACKEND}{path}"
    if query:
        url += "?" + query
    headers = {"Accept": "application/json"}
    if body:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=body if body else None, headers=headers, method=method.upper())
    with urlopen(req, timeout=10) as res:
        out = res.read()
    return res.status, out


class Handler(BaseHTTPRequestHandler):
    timeout = REQUEST_TIMEOUT

    def log_message(self, fmt, *args):
        log(fmt % args)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        origin = self._origin()
        if origin and origin in ALLOWED_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "content-type, authorization, x-wismo-bridge-token")
        self.send_header("Vary", "Origin")
        super().end_headers()

    def _origin(self) -> str:
        return (self.headers.get("Origin") or "").rstrip("/")

    def _cookie_token(self) -> str:
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == TOKEN_COOKIE:
                return value
        return ""

    def _presented_token(self, query_token: str) -> str:
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return self.headers.get("X-WISMO-Bridge-Token") or self._cookie_token() or query_token

    def _check_access(self, query_token: str = "") -> bool:
        origin = self._origin()
        if origin and origin not in ALLOWED_ORIGINS:
            self._json(403, {"error": "origin not allowed"})
            return False
        if TOKEN and not hmac.compare_digest(
            self._presented_token(query_token).encode(), TOKEN.encode()
        ):
            self._json(401, {"error": "unauthorized"})
            return False
        return True

    def _split_query(self, query: str) -> tuple[str, str]:
        pairs = parse_qsl(query, keep_blank_values=True)
        token = next((v for k, v in pairs if k == TOKEN_PARAM), "")
        rest = urlencode([(k, v) for k, v in pairs if k != TOKEN_PARAM])
        return token, rest

    def do_OPTIONS(self):
        if self._origin() not in ALLOWED_ORIGINS:
            self._json(403, {"error": "origin not allowed"})
            return
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _serve_file(self, name: str, set_token_cookie: bool = False):
        target = ROOT / name
        if not target.is_file():
            self._json(404, {"error": "not found"})
            return
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if set_token_cookie:
            self.send_header(
                "Set-Cookie", f"{TOKEN_COOKIE}={TOKEN}; Path=/; HttpOnly; SameSite=Strict"
            )
        self.end_headers()
        self.wfile.write(data)

    def _map_path(self, path: str) -> str:
        if path.startswith("/bi/"):
            return path[len("/bi"):]
        return path

    def _proxy(self, method: str, path: str, query: str, body: bytes = b""):
        allowed = PROXY_GET_PATHS if method == "GET" else PROXY_POST_PATHS
        mapped = self._map_path(path)
        if mapped not in allowed:
            self._json(404, {"error": "not found"})
            return
        try:
            status, out = backend_proxy(method, mapped, query, body)
        except Exception as e:
            log(f"backend error for {method} {mapped}: {e}")
            self._json(502, {"error": "backend unavailable"})
            return
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query_token, query = self._split_query(parsed.query)
        if not self._check_access(query_token):
            return
        if path in PAGES:
            self._serve_file(PAGES[path], set_token_cookie=bool(TOKEN and query_token))
            return
        if path.startswith("/bi/") or path.startswith("/api/"):
            self._proxy("GET", path, query)
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if not self._check_access():
            return
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self._json(411, {"error": "Content-Length required"})
            return
        try:
            length = int(raw_length)
        except ValueError:
            length = -1
        if length < 0:
            self._json(400, {"error": "invalid Content-Length"})
            return
        if length > MAX_BODY:
            self._json(413, {"error": "request body too large"})
            return
        body = self.rfile.read(length) if length else b""
        if path.startswith("/bi/") or path.startswith("/api/"):
            _, query = self._split_query(parsed.query)
            self._proxy("POST", path, query, body)
            return
        self._json(404, {"error": "not found"})

    def _json(self, status: int, obj):
        data = json.dumps({"ok": status < 400, "data": obj}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(data)


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        super().server_bind()


def main() -> None:
    if not is_loopback(HOST) and not TOKEN:
        raise SystemExit(
            f"Refusing to bind {HOST}: set WISMO_BRIDGE_TOKEN to expose the bridge beyond loopback"
        )
    server = _HTTPServer((HOST, PORT), Handler)
    log(f"WISMO dashboard bridge listening on {HOST}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("Shutting down")
        server.server_close()


if __name__ == "__main__":
    main()
