"""One SSE session: a bounded reply queue and a delete that stops the work (#748)."""
from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

from aiohttp.test_utils import TestClient, TestServer

from arena.app_keys import APP_MCP_SESSIONS
from arena.handler_context import McpHandlerContext
from arena.mcp import sse_sessions
from arena.mcp.handlers import make_mcp_handlers
from arena.mcp.standalone_http import REPLY_BACKLOG as STANDALONE_BACKLOG


def test_one_session_queue_is_bounded_and_says_so() -> None:
    """A reader that stops reading cannot grow the queue without end."""

    async def scenario() -> None:
        state = sse_sessions.new_state(0)
        assert sse_sessions.queue_of(state).maxsize == sse_sessions.REPLY_BACKLOG
        for number in range(sse_sessions.REPLY_BACKLOG):
            assert sse_sessions.publish(state, {"id": number}) is True
        assert sse_sessions.publish(state, {"id": "one too many"}) is False
        # The end of the stream still arrives: the oldest unsent reply makes room.
        sse_sessions.push_closed(state)
        queue = sse_sessions.queue_of(state)
        assert queue.qsize() == sse_sessions.REPLY_BACKLOG
        last = None
        while not queue.empty():
            last = queue.get_nowait()
        assert sse_sessions.is_closed(last)

    asyncio.run(scenario())


def test_the_standalone_stream_is_bounded_too() -> None:
    """The thread-based server holds the same line, with the same number."""
    import queue as queue_module

    from arena.mcp.standalone_http import _enqueue

    events: queue_module.Queue = queue_module.Queue(maxsize=STANDALONE_BACKLOG)
    for number in range(STANDALONE_BACKLOG):
        assert _enqueue(events, number) is True
    assert _enqueue(events, "one too many") is False


def _context(cancelled: list[str]) -> McpHandlerContext:
    from aiohttp import web

    def handle_rpc(message: dict) -> dict | None:
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": {"ok": True}}

    async def handle_rpc_async(message: dict) -> dict:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(str(message.get("id")))
            raise
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": {}}

    return McpHandlerContext(
        require_auth=lambda _request: None,
        record_request=lambda **_kwargs: None,
        cors_json_response=lambda payload, status=200: web.json_response(payload, status=status),
        executor=ThreadPoolExecutor(max_workers=2),
        handle_rpc=handle_rpc,
        log_error=lambda *_args: None,
        handle_rpc_async=handle_rpc_async,
    )


def test_deleting_the_session_stops_a_script_that_is_still_running() -> None:
    """A deleted session does not keep executing: its `exec.script` is cancelled."""
    cancelled: list[str] = []

    async def scenario() -> None:
        app = web_app(_context(cancelled))
        async with TestClient(TestServer(app)) as client:
            stream = await client.get("/sse")
            assert stream.status == 200
            endpoint = await _endpoint_of(stream)
            session_id = parse_qs(urlsplit(endpoint).query)["session_id"][0]

            posted = await client.post(endpoint, json={
                "jsonrpc": "2.0", "id": "slow-script", "method": "tools/call",
                "params": {"name": "exec.script", "arguments": {"script": "sleep 30"}},
            })
            # Accepted, not finished: the reply belongs to the stream.
            assert posted.status == 202
            await posted.read()
            await asyncio.sleep(0.2)

            closed = await client.delete("/mcp", headers={"Mcp-Session-Id": session_id})
            assert closed.status == 204
            await asyncio.sleep(0.2)
            assert session_id not in app[APP_MCP_SESSIONS]

            stream.close()

    asyncio.run(scenario())
    assert cancelled == ["slow-script"]


async def _endpoint_of(stream) -> str:
    while True:
        line = await asyncio.wait_for(stream.content.readline(), timeout=5)
        text = line.decode("utf-8").rstrip("\r\n")
        if text.startswith("data:"):
            return text.partition(":")[2].strip()


def web_app(ctx: McpHandlerContext):
    """A minimal app with the MCP routes this test talks to."""
    from aiohttp import web

    handlers = make_mcp_handlers(ctx)
    app = web.Application()
    app[APP_MCP_SESSIONS] = {}
    app.router.add_get("/sse", handlers.sse)
    app.router.add_post("/messages", handlers.sse_messages)
    app.router.add_delete("/mcp", handlers.mcp_delete)
    return app


def test_a_post_answers_before_the_script_ends() -> None:
    """The POST is accepted at once; closing it cannot cancel the script."""
    cancelled: list[str] = []

    async def scenario() -> None:
        app = web_app(_context(cancelled))
        async with TestClient(TestServer(app)) as client:
            stream = await client.get("/sse")
            endpoint = await _endpoint_of(stream)
            started = asyncio.get_running_loop().time()
            posted = await client.post(endpoint, json={
                "jsonrpc": "2.0", "id": "slow-script", "method": "tools/call",
                "params": {"name": "exec.script", "arguments": {"script": "sleep 30"}},
            })
            assert posted.status == 202
            await posted.read()
            assert asyncio.get_running_loop().time() - started < 5
            # The script outlives the request that asked for it: only the
            # session's own delete, or the server going away, stops it.
            await asyncio.sleep(0.2)
            assert cancelled == [], "the POST closing cancelled the script"
            stream.close()

    asyncio.run(scenario())


__all__ = [
    "STANDALONE_BACKLOG",
    "json",
    "test_a_post_answers_before_the_script_ends",
    "test_deleting_the_session_stops_a_script_that_is_still_running",
    "test_one_session_queue_is_bounded_and_says_so",
    "test_the_standalone_stream_is_bounded_too",
]
