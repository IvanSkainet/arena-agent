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

# How many unsent replies one open stream may hold. A client that stops reading
# used to grow an unbounded queue (CodeRabbit, #748); past this many the reply is
# dropped and the log says so, instead of the server growing until it is killed.
REPLY_BACKLOG = 256


def _enqueue(events: queue.Queue, message: Any) -> bool:
    """Queue one server message; False when the reader is too far behind."""
    try:
        events.put_nowait(message)
    except queue.Full:
        return False
    return True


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

    def _accepted(self) -> None:
        """Answer 202 for a message the stream will carry, with no body."""
        self.send_response(202)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _not_found(self) -> None:
        self.send_response(404)
        self.end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    # --- GET: health and the event stream ------------------------------------
    def do_GET(self):
        if self.path == "/health":
            with SLOCK:
                nsess = len(SESSIONS)
            return self._json({"ok": True, "service": "arena-mcp-stream", "version": VERSION,
                               "sessions": nsess, "endpoint": "/mcp", "tools": len(TOOLS)})
        if self.path.startswith("/sse"):
            return self._sse_stream()
        return self._not_found()

    def _sse_stream(self):
        """Keep the stream open for server replies to POST /messages."""
        session = sid()
        state = {"created": now_ms(), "queue": queue.Queue(maxsize=REPLY_BACKLOG)}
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
            self._pump(state, session)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with SLOCK:
                if SESSIONS.get(session) is state:
                    SESSIONS.pop(session, None)

    def _pump(self, state: dict, session: str) -> None:
        """Write queued messages and a keepalive every 15 s until the session ends."""
        events = state["queue"]
        while True:
            try:
                message = events.get(timeout=15)
            except queue.Empty:
                with SLOCK:
                    if SESSIONS.get(session) is not state:
                        return
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                continue
            if message is _SSE_CLOSED:
                return
            payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
            self.wfile.write(f"event: message\ndata: {payload}\n\n".encode("utf-8"))
            self.wfile.flush()

    # --- POST: streamable MCP and the SSE peer endpoint ----------------------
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
            return self._post_mcp(msg)
        if self.path.startswith("/messages"):
            return self._post_messages(msg)
        return self._not_found()

    def _post_mcp(self, msg: dict):
        """Streamable HTTP — the main endpoint; `initialize` starts a session."""
        if msg.get("method") == "initialize":
            session = sid()
            with SLOCK:
                SESSIONS[session] = {"created": now_ms(), "queue": queue.Queue(maxsize=REPLY_BACKLOG)}
            return self._json(handle_rpc(msg), extra={"Mcp-Session-Id": session})
        resp = handle_rpc(msg)
        if resp is None:
            return self._json({}, 204)
        return self._json(resp)

    def _post_messages(self, msg: dict):
        """SSE peer endpoint: the result travels on the matching open stream."""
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
                queued = _enqueue(events, resp) if active else False
            if not active:
                return self._json(
                    rpc_error(msg.get("id"), -32001, "SSE session closed before response"),
                    410,
                )
            if not queued:
                self.log_message("SSE reply dropped: the reader is %s replies behind", REPLY_BACKLOG)
                return self._json(
                    rpc_error(msg.get("id"), -32002, "SSE backlog full"),
                    503,
                )
        return self._accepted()

    def do_DELETE(self):
        if not self.path.startswith("/mcp"):
            return self._not_found()
        sess = self.headers.get("Mcp-Session-Id", "")
        with SLOCK:
            state = SESSIONS.pop(sess, None)
        events = state.get("queue") if isinstance(state, dict) else None
        if isinstance(events, queue.Queue):
            # Make room even when the reader stopped: the end must reach the stream.
            while not _enqueue(events, _SSE_CLOSED):
                try:
                    events.get_nowait()
                except queue.Empty:
                    break
        self.send_response(204)
        self._cors()
        self.end_headers()
