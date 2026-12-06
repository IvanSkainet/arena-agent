"""The two HTTP handlers of the legacy SSE transport: `GET /sse` and `POST /messages` (#753)."""
from __future__ import annotations

import asyncio
import functools
from typing import Any

from aiohttp import web

from arena.app_keys import APP_MCP_SESSIONS
from arena.handler_context import McpHandlerContext
from arena.handler_helpers import authed
from arena.mcp.runtime import now_ms, sid
from arena.mcp.sse_transport import SseStream, answer_on_stream, pump, refusal, said, sse_refusal, undelivered

__all__ = ["make_sse_handlers"]

_STREAM_HEADERS = {
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Mcp-Session-Id, Last-Event-ID, Authorization",
    "Access-Control-Expose-Headers": "Mcp-Session-Id",
}
#: How long a tool call may take before its caller is told it timed out. The same as `POST /mcp`.
TOOL_CALL_S = 210.0


async def _open_stream(ctx: McpHandlerContext, request: web.Request) -> web.StreamResponse:
    """`GET /sse`: name the path to post to, then write the answers to what is posted there."""
    # This returns the StreamResponse it prepared, which is not a web.Response subclass. aiohttp accepts any StreamResponse.
    session = sid()
    stream = SseStream()
    sessions = request.app[APP_MCP_SESSIONS]
    resp = web.StreamResponse(status=200, headers={**_STREAM_HEADERS, "Access-Control-Allow-Origin": request.headers.get("Origin", "*")})
    sessions[session] = {"created": now_ms(), "sse": stream}
    # From here on the session is taken away again whatever fails, the headers included:
    # a session left behind without a reader accepts requests nobody is answered for.
    try:
        await resp.prepare(request)
        await resp.write(f"event: endpoint\ndata: /messages?session_id={session}\n\n".encode())
        await pump(stream, resp.write)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        stream.close()
        sessions.pop(session, None)
        lost = undelivered(stream)
        if lost:
            ctx.log_error(f"MCP SSE: the stream closed with {len(lost)} answers unsent, request ids {said(lost)}")
    return resp


async def _rpc(ctx: McpHandlerContext, msg: dict[str, Any]) -> dict[str, Any] | None:
    """One message through the RPC layer; a tool call off the event loop, which a blocking tool would freeze."""
    if msg.get("method") != "tools/call":
        return ctx.handle_rpc(msg)
    try:
        return await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(ctx.executor, ctx.handle_rpc, msg), timeout=TOOL_CALL_S)
    except asyncio.TimeoutError:
        # As `POST /mcp` answers it. The tool is not stopped by this: its thread runs on.
        return refusal(msg, -32000, "MCP tools/call timed out in bridge transport")


async def _post_message(ctx: McpHandlerContext, request: web.Request) -> web.Response:
    """`POST /messages`: 202 at once; the request runs apart from this connection and is answered on the stream."""
    try:
        msg = await request.json()
    except web.HTTPException:
        # A body over the size limit is aiohttp's 413, and "fix the syntax" is the wrong thing to tell its sender.
        raise
    # Whatever else the body could not be read as, the answer is the parse error, as it was before (#753).
    except Exception:  # pylint: disable=broad-exception-caught
        ctx.record_request(is_error=True, count_request=False)
        return ctx.cors_json_response({"jsonrpc": "2.0", "error": {"code": -32700, "message": "Parse error"}}, status=400)
    session = request.app[APP_MCP_SESSIONS].get(request.query.get("session_id", "")) or {}
    stream: SseStream | None = session.get("sse")
    status, refused = sse_refusal(msg, stream)
    if refused or stream is None:
        # Before anything runs: a tool run whose answer has nowhere to go is run for nothing.
        return ctx.cors_json_response(refused, status=status)
    task = asyncio.ensure_future(answer_on_stream(stream, functools.partial(_rpc, ctx), msg, ctx.log_error))
    stream.tasks.add(task)
    task.add_done_callback(stream.tasks.discard)
    return web.Response(status=202, headers={"Access-Control-Allow-Origin": "*"})


def make_sse_handlers(ctx: McpHandlerContext) -> tuple[Any, Any]:
    """The handler of `GET /sse` and, behind the token, the handler of `POST /messages`."""
    # A named function, not a `partial`: when the handler raises, `authed` logs `fn.__name__`, which a `partial` has not.
    async def sse_messages(request: web.Request) -> web.Response:
        return await _post_message(ctx, request)

    return functools.partial(_open_stream, ctx), authed(ctx)(sse_messages)
