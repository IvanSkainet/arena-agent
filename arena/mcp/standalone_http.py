"""Standalone MCP HTTP handler."""
from __future__ import annotations

import queue
from typing import Any

from arena.mcp.standalone_common import (
    SESSIONS,
    SLOCK,
    VERSION,
    BaseHTTPRequestHandler,
    json,
    now_ms,
    os,
    rpc_error,
    sid,
    sys,
)
from arena.mcp.standalone_rpc import handle_rpc

# Explicit: TOOLS is NOT provided by the star import above -- it lives in
# arena.mcp.standalone_tools. Until v4.155.0 this module referenced it unbound, so the code path
# below raised AttributeError at runtime. Found while replacing star imports.
from arena.mcp.standalone_tools import TOOLS

ALLOWED_ORIGINS = {"http://localhost", "http://127.0.0.1", os.getenv("ARENA_BRIDGE_URL", ""), "null", ""}
_SSE_CLOSED = object()


class H(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), format % args))

    def _origin_ok(self):
        o = self.headers.get("Origin", "")
        if not o:
            return True
        for base in ALLOWED_ORIGINS:
            if o == base or o.startswith(base + ":") or o.startswith(base):
                return True
        return False

    def _cors(self):
        origin = self.headers.get("Origin") or "*"
        # Validate Origin: must be a proper URL or "*", reject anything with CR/LF/control chars.
        if origin != "*":
            import re
            if not re.match(r'^https?://[a-zA-Z0-9._:/-]+$', origin):
                origin = "*"  # reject malformed/malicious Origin
        self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Mcp-Session-Id, Last-Event-ID, Authorization")
        self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")

    def _json(self, obj, code=200, extra=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        if self.path == "/health":
            with SLOCK:
                nsess = len(SESSIONS)
            return self._json({"ok": True, "service": "arena-mcp-stream", "version": VERSION,
                               "sessions": nsess, "endpoint": "/mcp", "tools": len(TOOLS)})
        if self.path.startswith("/sse"):
            # Keep the stream open for server replies to POST /messages.
            session = sid()
            state = {"created": now_ms(), "queue": queue.Queue()}
            with SLOCK:
                SESSIONS[session] = state
            try:
                # The base server responds as HTTP/1.0 but accepts HTTP/1.1
                # requests; explicitly close only after the SSE loop ends.
                self.close_connection = True
                self.send_response(200)
                self._cors()
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(
                    f"event: endpoint\ndata: /messages?session_id={session}\n\n".encode("utf-8"))
                self.wfile.flush()
                events = state["queue"]
                while True:
                    try:
                        message = events.get(timeout=15)
                    except queue.Empty:
                        with SLOCK:
                            active = SESSIONS.get(session) is state
                        if not active:
                            break
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    if message is _SSE_CLOSED:
                        break
                    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
                    self.wfile.write(
                        f"event: message\ndata: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with SLOCK:
                    if SESSIONS.get(session) is state:
                        SESSIONS.pop(session, None)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if not self._origin_ok():
            return self._json({"error": "origin not allowed"}, 403)
        n = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(n) if n else b""
        try:
            msg = json.loads(body.decode("utf-8"))
        except Exception:
            return self._json(rpc_error(None, -32700, "Parse error"), 400)
        if not isinstance(msg, dict):
            return self._json(rpc_error(None, -32600, "Invalid Request"), 400)

        if self.path.startswith("/mcp"):
            # Streamable HTTP — основной endpoint
            if msg.get("method") == "initialize":
                session = sid()
                with SLOCK:
                    SESSIONS[session] = {"created": now_ms(), "queue": []}
                resp = handle_rpc(msg)
                return self._json(resp, extra={"Mcp-Session-Id": session})
            resp = handle_rpc(msg)
            if resp is None:
                return self._json({}, 204)
            return self._json(resp)

        if self.path.startswith("/messages"):
            # SSE peer endpoint: accept the POST and deliver request results on
            # the matching open stream, never in the POST response body.
            from urllib.parse import parse_qs, urlparse

            parsed = urlparse(self.path)
            q = parse_qs(parsed.query)
            session = (q.get("session_id") or [self.headers.get("Mcp-Session-Id", "")])[0]
            with SLOCK:
                state = SESSIONS.get(session)
            events = state.get("queue") if isinstance(state, dict) else None
            if not isinstance(events, queue.Queue):
                return self._json(
                    rpc_error(msg.get("id"), -32001, "Unknown or inactive SSE session"),
                    404,
                )

            try:
                resp = handle_rpc(msg)
            except Exception as exc:  # noqa: BLE001 -- return transport errors as JSON-RPC
                self.log_message("SSE RPC dispatch failed: %s", exc)
                resp = rpc_error(msg.get("id"), -32603, "Internal error")

            if resp is not None and "id" in msg:
                with SLOCK:
                    active = SESSIONS.get(session) is state
                    if active:
                        events.put(resp)
                if not active:
                    return self._json(
                        rpc_error(msg.get("id"), -32001,
                                  "SSE session closed before response"),
                        410,
                    )

            self.send_response(202)
            self._cors()
            self.end_headers()
            return

        self.send_response(404)
        self.end_headers()

    def do_DELETE(self):
        if self.path.startswith("/mcp"):
            sess = self.headers.get("Mcp-Session-Id", "")
            with SLOCK:
                state = SESSIONS.pop(sess, None)
            events = state.get("queue") if isinstance(state, dict) else None
            if isinstance(events, queue.Queue):
                events.put(_SSE_CLOSED)
            self.send_response(204)
            self._cors()
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()
