"""Legacy MCP SSE must deliver each JSON-RPC response over its open stream."""
from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from arena.app_keys import APP_MCP_SESSIONS
from arena.handler_context import McpHandlerContext
from arena.mcp.handlers import make_mcp_handlers


async def _read_event(response) -> tuple[str | None, str] | None:
    event: str | None = None
    data: list[str] = []
    while True:
        line = await asyncio.wait_for(response.content.readline(), timeout=5)
        if not line:
            return None
        text = line.decode("utf-8").rstrip("\r\n")
        if not text:
            if event is not None or data:
                return event, "\n".join(data)
            continue
        if text.startswith(":"):
            continue
        if text.startswith("event:"):
            event = text.partition(":")[2].strip()
        elif text.startswith("data:"):
            data.append(text.partition(":")[2].lstrip())


def test_sse_delivers_initialize_list_sync_and_async_tool_results() -> None:
    def handle_rpc(message: dict) -> dict | None:
        method = message.get("method")
        request_id = message.get("id")
        if method == "initialize":
            return {"jsonrpc": "2.0", "id": request_id,
                    "result": {"protocolVersion": "2025-03-26"}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": request_id,
                    "result": {"tools": [{"name": "exec.echo"}]}}
        if method == "tools/call":
            params = message.get("params") or {}
            return {"jsonrpc": "2.0", "id": request_id,
                    "result": {"content": [{"type": "text", "text": params["name"]}]}}
        if method == "notifications/initialized":
            return None
        return {"jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32601, "message": "Method not found"}}

    async def handle_rpc_async(message: dict) -> dict:
        request_id = message.get("id")
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "isError": False,
                "structuredContent": {
                    "exit": 0,
                    "stdout": "script over SSE",
                    "stderr": "",
                    "timed_out": False,
                    "truncated": False,
                },
                "content": [{
                    "type": "text",
                    "text": json.dumps({"exit": 0, "stdout": "script over SSE"}),
                }],
            },
        }

    async def scenario() -> None:
        sessions: dict[str, dict] = {}
        with ThreadPoolExecutor(max_workers=2) as executor:
            handlers = make_mcp_handlers(McpHandlerContext(
                require_auth=lambda _request: None,
                record_request=lambda **_kwargs: None,
                cors_json_response=lambda payload, status=200: web.json_response(payload, status=status),
                handle_rpc=handle_rpc,
                log_error=lambda *_args, **_kwargs: None,
                executor=executor,
                handle_rpc_async=handle_rpc_async,
            ))
            app = web.Application()
            app[APP_MCP_SESSIONS] = sessions
            app.router.add_get("/sse", handlers.sse)
            app.router.add_post("/messages", handlers.sse_messages)
            app.router.add_delete("/mcp", handlers.mcp_delete)

            async with TestClient(TestServer(app)) as client:
                stream = await client.get("/sse")
                assert stream.status == 200
                endpoint_event = await _read_event(stream)
                assert endpoint_event is not None
                assert endpoint_event[0] == "endpoint"
                endpoint = endpoint_event[1]
                session_id = parse_qs(urlsplit(endpoint).query)["session_id"][0]

                requests = [
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                     "params": {"name": "exec.echo", "arguments": {}}},
                    {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                     "params": {"name": "exec.script", "arguments": {"script": "pass"}}},
                ]
                for request in requests:
                    posted = await client.post(endpoint, json=request)
                    assert posted.status == 202
                    await posted.read()
                    message_event = await _read_event(stream)
                    assert message_event is not None
                    assert message_event[0] == "message"
                    response = json.loads(message_event[1])
                    assert response["id"] == request["id"]
                    assert response["jsonrpc"] == "2.0"
                    if request["id"] == 4:
                        assert response["result"]["structuredContent"]["stdout"] == "script over SSE"

                notification = await client.post(endpoint, json={
                    "jsonrpc": "2.0", "method": "notifications/initialized",
                })
                assert notification.status == 202
                await notification.read()

                next_request = await client.post(endpoint, json={
                    "jsonrpc": "2.0", "id": 5, "method": "tools/list",
                })
                assert next_request.status == 202
                await next_request.read()
                next_event = await _read_event(stream)
                assert next_event is not None
                assert json.loads(next_event[1])["id"] == 5

                closed = await client.delete(
                    "/mcp", headers={"Mcp-Session-Id": session_id})
                assert closed.status == 204
                await asyncio.wait_for(stream.content.readline(), timeout=2)
                stream.close()
                assert session_id not in sessions

    asyncio.run(scenario())
