"""`/mcp` and `/sse` served by the official SDK behind the bridge's own auth (#732)."""
from __future__ import annotations

import asyncio
import json
import secrets
from typing import Any
from unittest import mock

import pytest
from aiohttp import ClientSession, web

from arena.handler_context import McpHandlerContext
from arena.mcp.handlers import make_mcp_handlers

TOKEN = secrets.token_urlsafe(16)
META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
AUTH = {"Authorization": "Bearer " + TOKEN, "Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _fake_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    method, rid = msg.get("method"), msg.get("id")
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rid, "result": {"tools": [
            {"name": "echo", "description": "Echo a word", "inputSchema": {"type": "object", "properties": {}}}]}}
    if method == "tools/call":
        name = msg["params"]["name"]
        if name == "missing":
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": "no such tool: missing"}}
        return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "ran " + name}], "isError": False}}
    return None


def _app() -> web.Application:
    def require_auth(request: web.Request) -> web.Response | None:
        if request.headers.get("Authorization") == "Bearer " + TOKEN:
            return None
        return web.json_response({"ok": False}, status=401)

    ctx = McpHandlerContext(
        require_auth=require_auth, record_request=mock.Mock(),
        cors_json_response=lambda body, status=200: web.json_response(body, status=status),
        handle_rpc=_fake_rpc, log_error=mock.Mock(), executor=None,
    )
    handlers = make_mcp_handlers(ctx)
    app = web.Application()
    app.router.add_post("/mcp", handlers.mcp_post)
    app.router.add_delete("/mcp", handlers.mcp_delete)
    app.router.add_get("/sse", handlers.sse)
    app.router.add_post("/messages", handlers.sse_messages)
    return app


def _run(scenario: Any) -> None:
    async def main() -> None:
        runner = web.AppRunner(_app(), handler_cancellation=False)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        try:
            async with ClientSession(base_url=base) as client:
                await scenario(client)
        finally:
            await runner.cleanup()

    asyncio.run(main())


def _body(response_text: str) -> dict[str, Any]:
    return json.loads(response_text)


def test_a_request_without_the_token_is_refused_before_the_sdk_runs() -> None:
    async def scenario(client: ClientSession) -> None:
        async with client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) as r:
            assert r.status == 401

    _run(scenario)


def test_legacy_initialize_negotiates_the_version() -> None:
    async def scenario(client: ClientSession) -> None:
        body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
        async with client.post("/mcp", json=body, headers=AUTH) as r:
            assert r.status == 200
            assert _body(await r.text())["result"]["protocolVersion"] == "2025-06-18"

    _run(scenario)


def test_2026_tools_list_is_the_handler_catalogue() -> None:
    async def scenario(client: ClientSession) -> None:
        headers = {**AUTH, "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list"}
        body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": META}}
        async with client.post("/mcp", json=body, headers=headers) as r:
            assert r.status == 200
            tools = _body(await r.text())["result"]["tools"]
            assert [t["name"] for t in tools] == ["echo"]

    _run(scenario)


def test_2026_tools_call_runs_through_the_dispatcher_and_its_errors_reach_the_caller() -> None:
    async def scenario(client: ClientSession) -> None:
        headers = {**AUTH, "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": "echo"}
        body = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "echo", "arguments": {}, "_meta": META}}
        async with client.post("/mcp", json=body, headers=headers) as r:
            assert _body(await r.text())["result"]["content"][0]["text"] == "ran echo"
        headers["Mcp-Name"] = "missing"
        body = {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "missing", "arguments": {}, "_meta": META}}
        async with client.post("/mcp", json=body, headers=headers) as r:
            assert _body(await r.text())["error"]["message"] == "no such tool: missing"

    _run(scenario)


def test_on_2026_only_a_method_the_server_lacks_moves_to_404_and_the_refusals_keep_400() -> None:
    """What the README says of `MCP-Protocol-Version: 2026-07-28`, asked of the SDK rather than assumed."""
    async def scenario(client: ClientSession) -> None:
        headers = {**AUTH, "MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "nope/nope", "Content-Type": "application/json"}
        body = {"jsonrpc": "2.0", "id": 5, "method": "nope/nope", "params": {"_meta": META}}
        async with client.post("/mcp", json=body, headers=headers) as r:
            assert r.status == 404
            assert _body(await r.text())["error"]["code"] == -32601
        headers["Mcp-Method"] = "tools/list"
        refused = {'{"jsonrpc": "2.0", "id": null, "method": "tools/list"}': -32600, "{not json": -32700, "[]": -32600}
        for text, code in refused.items():
            async with client.post("/mcp", data=text, headers=headers) as r:
                assert r.status == 400, text
                assert _body(await r.text())["error"]["code"] == code, text

    _run(scenario)


@pytest.mark.parametrize("bad_id", ["{}", "1.5", "NaN", "true", "null", '"' + "x" * 257 + '"'])
def test_an_id_the_sdk_cannot_answer_is_refused_on_both_endpoints(bad_id: str) -> None:
    refused = f'{{"jsonrpc": "2.0", "id": {bad_id}, "method": "tools/list"}}'
    usable = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}

    async def scenario(client: ClientSession) -> None:
        for path in ("/mcp", "/messages"):
            async with client.post(path, data=refused, headers=AUTH) as r:
                assert r.status == 400
                assert _body(await r.text())["error"]["code"] == -32600
        async with client.post("/mcp", json=usable, headers=AUTH) as r:
            assert r.status == 200
            assert _body(await r.text())["id"] == 7

    _run(scenario)


def test_a_body_nested_too_deeply_is_refused_with_a_json_rpc_error_on_both_endpoints() -> None:
    deep = "[" * 100_000 + "]" * 100_000

    # Some interpreters parse this depth; the envelope check then refuses it as a non-request (-32600).
    async def scenario(client: ClientSession) -> None:
        for path in ("/mcp", "/messages"):
            async with client.post(path, data=deep, headers=AUTH) as r:
                assert r.status == 400
                assert _body(await r.text())["error"]["code"] in (-32700, -32600)

    _run(scenario)


def test_recursion_while_parsing_is_a_parse_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from arena.mcp import sdk_server

    def too_deep(_text: Any) -> Any:
        raise RecursionError

    monkeypatch.setattr(sdk_server.json, "loads", too_deep)
    assert sdk_server._refused(b"[]", require_method=True)["error"]["code"] == -32700


@pytest.mark.parametrize("value", ["\u20ac", "caf\u00e9"])
def test_a_header_that_is_not_ascii_does_not_break_the_request(value: str) -> None:
    usable = {"jsonrpc": "2.0", "id": 9, "method": "tools/list"}

    # aiohttp gives header values decoded as UTF-8; the adapter must hand the SDK the bytes that came.
    async def scenario(client: ClientSession) -> None:
        async with client.post("/mcp", json=usable, headers={**AUTH, "X-Note": value}) as r:
            assert r.status == 200
            assert _body(await r.text())["id"] == 9

    _run(scenario)


def test_a_body_that_is_not_json_is_left_to_the_sdk_which_answers_a_parse_error() -> None:
    usable = {"jsonrpc": "2.0", "id": 8, "method": "tools/list"}

    async def scenario(client: ClientSession) -> None:
        async with client.post("/mcp", data="{not json", headers={**AUTH, "Content-Type": "application/json"}) as r:
            assert r.status == 400
            assert _body(await r.text())["error"]["code"] == -32700
        async with client.post("/mcp", json=usable, headers=AUTH) as r:
            assert r.status == 200
            assert _body(await r.text())["id"] == 8

    _run(scenario)


@pytest.mark.parametrize("body", ["{}", "[]", '{"jsonrpc": "2.0", "id": 1, "result": {}}'])
def test_messages_refuses_a_body_that_is_not_a_request_or_notification(body: str) -> None:
    async def scenario(client: ClientSession) -> None:
        async with client.post("/messages", data=body, headers=AUTH) as r:
            assert r.status == 400
            assert _body(await r.text())["error"]["code"] == -32600

    _run(scenario)


def test_delete_is_405_whatever_the_body_says() -> None:
    async def scenario(client: ClientSession) -> None:
        for data in (None, '{"jsonrpc": "2.0", "id": null, "method": "tools/list"}'):
            async with client.delete("/mcp", data=data, headers=AUTH) as r:
                assert r.status == 405

    _run(scenario)


def test_a_body_over_the_limit_is_413_before_anything_is_parsed() -> None:
    with mock.patch("arena.mcp.sdk_server.MAX_BODY_BYTES", 64):
        async def scenario(client: ClientSession) -> None:
            async with client.post("/mcp", data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                                                            "params": {"pad": "x" * 200}}), headers=AUTH) as r:
                assert r.status == 413
                assert _body(await r.text())["error"]["code"] == -32600

        _run(scenario)


def test_a_non_ascii_query_string_reaches_the_sdk_without_a_server_error() -> None:
    async def scenario(client: ClientSession) -> None:
        body = {"jsonrpc": "2.0", "id": 9, "method": "tools/list"}
        async with client.post("/mcp?note=%E2%82%AC", json=body, headers=AUTH) as r:
            assert r.status == 200
            assert _body(await r.text())["id"] == 9

    _run(scenario)


def test_legacy_sse_client_lists_and_calls_through_the_sdk() -> None:
    # Codacy's analyzer does not install project dependencies, so it cannot resolve the mcp package.
    from mcp.client.sse import sse_client  # pylint: disable=no-name-in-module

    from mcp import ClientSession as McpSession  # pylint: disable=no-name-in-module

    async def main() -> None:
        runner = web.AppRunner(_app(), handler_cancellation=False)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        try:
            async with sse_client(base + "/sse", headers={"Authorization": "Bearer " + TOKEN}, timeout=10, sse_read_timeout=30) as (read, write):
                async with McpSession(read, write, read_timeout_seconds=30) as session:
                    await session.initialize()
                    assert [t.name for t in (await session.list_tools()).tools] == ["echo"]
                    result = await session.call_tool("echo", {})
                    assert result.content[0].text == "ran echo"
        finally:
            await runner.cleanup()

    asyncio.run(main())
