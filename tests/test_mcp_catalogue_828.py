"""`/mcp?tools=...` answers with a catalogue a non-native client can take (#828)."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import secrets
from typing import Any
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from arena.handler_context import McpHandlerContext
from arena.mcp import catalogue
from arena.mcp.handlers import make_mcp_handlers
from arena.mcp.tool_registry import MCP_TOOLS

TOKEN = secrets.token_urlsafe(16)
META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": "2026-07-28",
    "Mcp-Method": "tools/list",
}
# A small catalogue with the shape of the real one: a core tool, a group tool and a tool nobody asked for.
NAMES = ["exec.exec", "fs.read", "fs.zip", "desktop.screenshot", "browser.search", "mobile.shell"]
LIST_BODY = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"_meta": META}}


def _tools_list(msg: dict[str, Any]) -> dict[str, Any] | None:
    if msg.get("method") != "tools/list":
        return None
    tools = [{"name": n, "description": n, "inputSchema": {"type": "object", "properties": {}}} for n in NAMES]
    return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"tools": tools}}


def _server() -> TestServer:
    def require_auth(request: web.Request) -> web.Response | None:
        if request.headers.get("Authorization") == HEADERS["Authorization"]:
            return None
        return web.json_response({}, status=401)

    ctx = McpHandlerContext(
        require_auth=require_auth, record_request=mock.Mock(),
        cors_json_response=lambda body, status=200: web.json_response(body, status=status),
        handle_rpc=_tools_list, log_error=mock.Mock(), executor=None,
    )
    app = web.Application()
    app.router.add_post("/mcp", make_mcp_handlers(ctx).mcp_post)
    return TestServer(app)


def _list(path: str) -> tuple[int, dict[str, Any]]:
    """POST `tools/list` to `path` on a server of the SDK, and return the status and the decoded answer."""
    async def go() -> tuple[int, dict[str, Any]]:
        async with TestClient(_server()) as client:
            async with client.post(path, json=LIST_BODY, headers=HEADERS) as r:
                return r.status, json.loads(await r.text())

    return asyncio.run(go())


def _names(answer: dict[str, Any]) -> list[str]:
    return [t["name"] for t in answer["result"]["tools"]]


# ---- the selection itself -------------------------------------------------------------------------------

def test_no_parameter_means_the_full_catalogue() -> None:
    assert catalogue.parse(None) is None
    assert catalogue.filter_tools(MCP_TOOLS, None) == MCP_TOOLS


def test_core_names_only_tools_this_bridge_has() -> None:
    assert set(catalogue.CORE_TOOLS) <= {t["name"] for t in MCP_TOOLS}


def test_core_fits_the_limits_clients_enforce_on_the_full_catalogue() -> None:
    chosen = catalogue.filter_tools(MCP_TOOLS, catalogue.parse("core"))
    assert len(chosen) == len(catalogue.CORE_TOOLS)
    assert len(chosen) < 128
    assert len(json.dumps(chosen, ensure_ascii=False)) < 14_000


def test_a_group_and_a_tool_name_select_what_they_name() -> None:
    tools = [{"name": n} for n in NAMES]
    assert [t["name"] for t in catalogue.filter_tools(tools, catalogue.parse("fs,desktop.screenshot"))] == [
        "fs.read", "fs.zip", "desktop.screenshot"]


@pytest.mark.parametrize("value", ["", " ", ",", "fs,,exec", "fs,"])
def test_an_empty_selection_is_refused(value: str) -> None:
    with pytest.raises(ValueError) as refused:
        catalogue.parse(value)
    assert str(refused.value) == (
        "tools must name at least one set, group or tool, separated by commas, with no empty part")


def test_a_selection_cannot_change_once_parsed() -> None:
    selection = catalogue.parse("fs")
    with pytest.raises(dataclasses.FrozenInstanceError):
        selection.asked = frozenset()  # type: ignore[misc]


def test_an_unknown_name_is_reported_not_answered_with_nothing() -> None:
    tools = [{"name": n} for n in NAMES]
    assert catalogue.unknown_names(catalogue.parse("fs,nope.x,desktop"), [t["name"] for t in tools]) == ["nope.x"]


# ---- over HTTP, through the SDK --------------------------------------------------------------------------

def test_tools_list_without_a_parameter_is_the_whole_catalogue() -> None:
    status, answer = _list("/mcp")
    assert status == 200
    assert _names(answer) == NAMES


def test_tools_list_with_core_gives_only_the_core_tools_that_exist() -> None:
    status, answer = _list("/mcp?tools=core")
    assert status == 200
    assert _names(answer) == ["exec.exec", "fs.read", "desktop.screenshot", "browser.search"]


def test_an_unknown_name_is_refused_with_400_and_a_jsonrpc_error() -> None:
    status, answer = _list("/mcp?tools=fs,nope.x")
    assert status == 400
    assert answer["error"]["code"] == -32602
    assert "nope.x" in answer["error"]["message"]


def test_an_empty_selection_is_refused_with_400() -> None:
    status, answer = _list("/mcp?tools=")
    assert status == 400
    assert answer["error"]["code"] == -32602


def test_legacy_client_without_version_header_also_gets_400_for_unknown_name() -> None:
    """A client that sends no MCP-Protocol-Version takes the SDK's legacy branch; it must refuse the same way."""
    legacy = {k: v for k, v in HEADERS.items() if k not in ("MCP-Protocol-Version", "Mcp-Method")}

    async def go() -> tuple[int, dict[str, Any]]:
        async with TestClient(_server()) as client:
            async with client.post("/mcp?tools=fs,nope.x", json=LIST_BODY, headers=legacy) as r:
                return r.status, json.loads(await r.text())

    status, answer = asyncio.run(go())
    assert status == 400
    assert answer["error"]["code"] == -32602
    assert answer["id"] == LIST_BODY["id"]


def test_legacy_client_with_core_still_gets_its_tools_with_200() -> None:
    legacy = {k: v for k, v in HEADERS.items() if k not in ("MCP-Protocol-Version", "Mcp-Method")}

    async def go() -> tuple[int, dict[str, Any]]:
        async with TestClient(_server()) as client:
            async with client.post("/mcp?tools=core", json=LIST_BODY, headers=legacy) as r:
                return r.status, json.loads(await r.text())

    status, answer = asyncio.run(go())
    assert status == 200
    assert _names(answer) == ["exec.exec", "fs.read", "desktop.screenshot", "browser.search"]


# ---- the selection refusal on the SDK's legacy branch (sdk_server) -------------------------------------------

def _refusal(message: str = "tools: no such set, group or tool: nope.x") -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": 7, "error": {"code": -32602, "message": message}}).encode()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (_refusal(), True),
        (_refusal("tools: empty selection"), True),
        (_refusal("other: no such set"), False),
        (json.dumps({"jsonrpc": "2.0", "id": 7, "error": {"code": -32601, "message": "tools: x"}}).encode(), False),
        (json.dumps({"jsonrpc": "2.0", "id": 7, "result": {"tools": []}}).encode(), False),
        (json.dumps({"jsonrpc": "2.0", "id": 7, "error": {"code": -32602}}).encode(), False),
        (json.dumps(["not", "an", "object"]).encode(), False),
        (b"not json at all", False),
    ],
)
def test_only_a_selection_refusal_is_recognised(body: bytes, expected: bool) -> None:
    from arena.mcp import sdk_server

    assert sdk_server._is_selection_refusal(body) is expected


class _Sent:
    """Records what the wrapped app sends, and feeds the wrapper messages as an SDK would."""

    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def __call__(self, message: dict) -> None:
        self.messages.append(message)


def _run_wrapped(chunks: list[dict]) -> list[dict]:
    from arena.mcp import sdk_server

    async def fake_app(scope: dict, receive: Any, send: Any) -> None:
        for chunk in chunks:
            await send(chunk)

    sent = _Sent()
    asyncio.run(sdk_server._selection_refusal_as_400(fake_app)({}, None, sent))
    return sent.messages


JSON_HEADERS = [(b"content-type", b"application/json")]


def test_a_legacy_refusal_is_sent_as_400_with_its_body_intact() -> None:
    body = _refusal()
    out = _run_wrapped([
        {"type": "http.response.start", "status": 200, "headers": JSON_HEADERS},
        {"type": "http.response.body", "body": body, "more_body": False},
    ])
    assert out == [
        {"type": "http.response.start", "status": 400, "headers": JSON_HEADERS},
        {"type": "http.response.body", "body": body, "more_body": False},
    ]


def test_a_refusal_split_over_several_chunks_is_still_one_400() -> None:
    body = _refusal()
    out = _run_wrapped([
        {"type": "http.response.start", "status": 200, "headers": JSON_HEADERS},
        {"type": "http.response.body", "body": body[:10], "more_body": True},
        {"type": "http.response.body", "body": body[10:], "more_body": False},
    ])
    assert out[0] == {"type": "http.response.start", "status": 400, "headers": JSON_HEADERS}
    assert out[1] == {"type": "http.response.body", "body": body, "more_body": False}
    assert len(out) == 2


def test_an_ordinary_json_answer_keeps_its_status_and_body() -> None:
    body = b'{"jsonrpc":"2.0","id":7,"result":{"tools":[]}}'
    out = _run_wrapped([
        {"type": "http.response.start", "status": 202, "headers": JSON_HEADERS},
        {"type": "http.response.body", "body": body[:5], "more_body": True},
        {"type": "http.response.body", "body": body[5:], "more_body": False},
    ])
    assert out[0]["status"] == 202
    assert b"".join(m["body"] for m in out[1:]) == body


def test_a_stream_is_forwarded_chunk_by_chunk_and_not_held() -> None:
    sse_headers = [(b"content-type", b"text/event-stream")]
    from arena.mcp import sdk_server

    seen_before_second_chunk: list[str] = []
    sent = _Sent()

    async def fake_app(scope: dict, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": sse_headers})
        await send({"type": "http.response.body", "body": b"data: one\n\n", "more_body": True})
        seen_before_second_chunk.extend(m["type"] for m in sent.messages)
        await send({"type": "http.response.body", "body": b"data: two\n\n", "more_body": False})

    asyncio.run(sdk_server._selection_refusal_as_400(fake_app)({}, None, sent))
    assert seen_before_second_chunk == ["http.response.start", "http.response.body"]
    assert [m.get("status") for m in sent.messages if "status" in m] == [200]


def test_an_empty_closing_body_message_without_a_body_key_changes_nothing() -> None:
    body = _refusal()
    out = _run_wrapped([
        {"type": "http.response.start", "status": 200, "headers": JSON_HEADERS},
        {"type": "http.response.body", "body": body, "more_body": True},
        {"type": "http.response.body", "more_body": False},
    ])
    assert out[0]["status"] == 400
    assert out[1]["body"] == body
