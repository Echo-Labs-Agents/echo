"""Small HTTP API for the Echo site (stdlib only).

GET /health          -> ok
GET /feed            -> latest 50 fills/stops (JSON)
GET /feed/stream     -> Server-Sent Events, one `data:` line per new fill/stop
GET /leaders         -> scout's top non-slipping leaders
GET /agents          -> agents with status, account, last seen equity, high-water mark
GET /funding-plan    -> each day's pool shares and whether they were sent
POST /admin/settled  -> (X-Admin-Token) CLI reports a profit withdrawal: {"agent_id", "hwm_usd", "withdrawn_usd"}
POST /agents/settings -> deployer-signed agent controls: {"agentId", "payload", "time", "signature"}
GET /x402/*          -> paid endpoints (x402 on Hyperliquid), see x402.py
"""

from __future__ import annotations

import inspect
import json
import logging
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

log = logging.getLogger("feed")


class Feed:
    def __init__(self) -> None:
        self._clients: list[queue.Queue] = []
        self._lock = threading.Lock()
        self._listeners: list = []

    def listen(self, fn) -> None:
        """Call fn(event) for every broadcast (in the broadcaster's thread: keep it quick)."""
        self._listeners.append(fn)

    def broadcast(self, event: dict) -> None:
        for fn in list(self._listeners):
            try:
                fn(event)
            except Exception:  # noqa: BLE001 - a listener must never break the feed
                log.exception("feed listener")
        line = json.dumps(event)
        with self._lock:
            for q in list(self._clients):
                try:
                    q.put_nowait(line)
                except queue.Full:
                    self._clients.remove(q)

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=200)
        with self._lock:
            self._clients.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)


def serve(port: int, feed: Feed, routes: dict[str, Callable[[], object]],
          post_routes: dict[str, Callable[[dict], object]] | None = None, admin_token: str = "",
          public_post_routes: dict[str, Callable[[dict], object]] | None = None, x402=None, mcp=None) -> None:
    class Handler(BaseHTTPRequestHandler):
        def _head(self, code: int, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if path == "/health":
                self._head(200, "text/plain")
                self.wfile.write(b"ok")
                return
            if path == "/feed/stream":
                self._stream()
                return
            if path == "/mcp" and mcp is not None:   # Streamable HTTP without server-sent streams: POST only
                self.send_response(405)
                self.send_header("Allow", "POST")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                return
            if x402 is not None and path.startswith("/x402/"):
                try:
                    res = x402.handle(path, dict(self.headers.items()))
                except Exception as e:  # noqa: BLE001
                    log.exception("x402 %s", path)
                    res = (500, {}, json.dumps({"error": str(e)}).encode())
                if res is not None:
                    code, extra, body = res
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Access-Control-Expose-Headers", "PAYMENT-REQUIRED, PAYMENT-RESPONSE")
                    self.send_header("Cache-Control", "no-cache")
                    for k, v in extra.items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(body)
                    return
            fn = routes.get(path)
            if not fn:
                self._head(404, "application/json")
                self.wfile.write(b'{"error":"not found"}')
                return
            try:
                if len(inspect.signature(fn).parameters) == 1:   # routes that read ?key=value
                    from urllib.parse import parse_qs, urlparse
                    q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
                    body = json.dumps(fn(q)).encode()
                else:
                    body = json.dumps(fn()).encode()
                self._head(200, "application/json")
                self.wfile.write(body)
            except Exception as e:  # noqa: BLE001
                log.exception("route %s", path)
                self._head(500, "application/json")
                self.wfile.write(json.dumps({"error": str(e)}).encode())

        def do_OPTIONS(self) -> None:  # noqa: N802 - CORS preflight for the site's JSON POSTs
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, PAYMENT-SIGNATURE, X-PAYMENT, X-Echo-Holder, "
                                                             "Mcp-Session-Id, Mcp-Protocol-Version, Authorization, Accept")
            self.send_header("Access-Control-Max-Age", "86400")
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?")[0]
            if path == "/mcp" and mcp is not None:
                self._mcp()
                return
            fn = (public_post_routes or {}).get(path)
            if not fn:
                fn = (post_routes or {}).get(path)
                if not fn or not admin_token or self.headers.get("X-Admin-Token") != admin_token:
                    self._head(404, "application/json")
                    self.wfile.write(b'{"error":"not found"}')
                    return
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if n > 16384:
                    raise ValueError("body too large")
                body = json.loads(self.rfile.read(n) or b"{}")
                out = json.dumps(fn(body)).encode()
                self._head(200, "application/json")
                self.wfile.write(out)
            except Exception as e:  # noqa: BLE001
                log.exception("post %s", path)
                self._head(400, "application/json")
                self.wfile.write(json.dumps({"error": str(e)}).encode())

        def _mcp(self) -> None:
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if n > 65536:
                    raise ValueError("body too large")
                body = json.loads(self.rfile.read(n) or b"null")
            except Exception:  # noqa: BLE001
                self._head(400, "application/json")
                self.wfile.write(b'{"jsonrpc":"2.0","id":null,"error":{"code":-32700,"message":"parse error"}}')
                return
            code, out = mcp.handle(body)
            if out is None:
                self.send_response(code)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            data = json.dumps(out, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _stream(self) -> None:
            self._head(200, "text/event-stream")
            q = feed.subscribe()
            try:
                while True:
                    try:
                        line = q.get(timeout=15)
                        self.wfile.write(f"data: {line}\n\n".encode())
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                feed.unsubscribe(q)

        def log_message(self, fmt: str, *args) -> None:  # quiet
            pass

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    log.info("http on :%d", port)
    server.serve_forever()
