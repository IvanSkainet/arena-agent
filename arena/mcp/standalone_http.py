"""Standalone MCP HTTP handler."""
from __future__ import annotations

from typing import Any

from arena.mcp.sse_transport import forget_session, refusal, said, sse_refusal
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
from arena.mcp.standalone_sse import ThreadStream, pump, run_apart, undelivered

# Explicit: TOOLS is NOT provided by the star import above -- it lives in
# arena.mcp.standalone_tools. Until v4.155.0 this module referenced it unbound, so the code path
# below raised AttributeError at runtime. Found while replacing star imports.
from arena.mcp.standalone_tools import TOOLS


def _log(text: str) -> None:
    """One line on stderr, where this server logs."""
    sys.stderr.write(text + "\n")


ALLOWED_ORIGINS = {"http://localhost", "http://127.0.0.1", os.getenv("ARENA_BRIDGE_URL", ""), "null", ""}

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
        # An id that is half a surrogate pair comes back in the answer and is not UTF-8.
        # Written as its JSON escape it is the same value, and the answer is sent.
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8", "backslashreplace")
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
            return self._open_stream()
        self.send_response(404)
        self.end_headers()

    def _stream_write(self, data: bytes) -> None:
        """One piece of the event stream, sent now."""
        self.wfile.write(data)
        self.wfile.flush()

    def _open_stream(self) -> None:
        """`GET /sse`: name the path to post to, then write the answers to what is posted there (#753)."""
        session = sid()
        stream = ThreadStream()
        with SLOCK:
            SESSIONS[session] = {"created": now_ms(), "sse": stream}
        # From here on the session is taken away again whatever fails, the headers included:
        # a session left behind without a reader accepts requests nobody is answered for.
        try:
            self.send_response(200)
            self._cors()
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self._stream_write(f"event: endpoint\ndata: /messages?session_id={session}\n\n".encode())
            pump(stream, self._stream_write)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            stream.close()
            with SLOCK:
                SESSIONS.pop(session, None)
            lost = undelivered(stream)
            if lost:
                _log(f"MCP SSE: the stream closed with {len(lost)} answers unsent, request ids {said(lost)}")

    def _post_message(self, msg: Any) -> None:
        """`POST /messages`: 202 at once; the request runs in its own thread and is answered on the stream (#753)."""
        from urllib.parse import parse_qs, urlparse
        session = (parse_qs(urlparse(self.path).query).get("session_id") or [""])[0]
        with SLOCK:
            stream = (SESSIONS.get(session) or {}).get("sse")
        status, refused = sse_refusal(msg, stream)
        if refused or stream is None:
            # Before anything runs: a tool run whose answer has nowhere to go is run for nothing.
            self._json(refused, status)
            return
        if run_apart(stream, handle_rpc, msg, _log) is None:
            self._json(refusal(msg, -32000, "the server could not start a thread for this request: send it again"), 503)
            return
        self.send_response(202)
        self._cors()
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
            return self._post_message(msg)

        self.send_response(404)
        self.end_headers()

    def do_DELETE(self):
        if self.path.startswith("/mcp"):
            sess = self.headers.get("Mcp-Session-Id", "")
            with SLOCK:
                forget_session(SESSIONS, sess)
            self.send_response(204)
            self._cors()
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()
