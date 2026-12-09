"""The two MCP handlers the SDK does not serve keep their behaviour: `/ws` and `/v1/mcp/servers` (#790)."""
from __future__ import annotations

import asyncio
import json
import threading
import types
from typing import Any
from unittest import mock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from arena.handler_context import McpHandlerContext
from arena.mcp import custom_tools, handlers
from arena.mcp.handlers import make_mcp_handlers

UNAUTHORIZED = {"jsonrpc": "2.0", "error": {"code": -32001, "message": "unauthorized"}}


class _Socket:
    """Stands for aiohttp's WebSocketResponse: yields the queued messages and records what the handler sends."""

    incoming: list[Any] = []
    opened: list["_Socket"] = []

    def __init__(self) -> None:
        """Remember every socket the handler opens."""
        self.sent: list[Any] = []
        self.closed = False
        self.opened.append(self)

    async def prepare(self, request: web.Request) -> None:
        """Accept the upgrade."""

    async def send_json(self, payload: Any) -> None:
        """Record one outgoing message."""
        self.sent.append(payload)

    async def close(self) -> None:
        """Record that the handler closed the socket."""
        self.closed = True

    @staticmethod
    def exception() -> Exception:
        """The error aiohttp would report for a broken connection."""
        return ConnectionResetError("peer went away")

    async def __aiter__(self):
        """Deliver the queued messages in order."""
        for message in self.incoming:
            yield message


def _text(payload: Any) -> types.SimpleNamespace:
    data = payload if isinstance(payload, str) else json.dumps(payload)
    return types.SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=data)


def _ctx(handle_rpc: Any = None, *, refused: Any = None) -> McpHandlerContext:
    return McpHandlerContext(
        require_auth=lambda request: refused, record_request=mock.Mock(),
        cors_json_response=lambda body, status=200: web.json_response(body, status=status),
        handle_rpc=handle_rpc or (lambda message: {"jsonrpc": "2.0", "id": message.get("id"), "result": "inline"}),
        log_error=mock.Mock(), executor=None,
    )


@pytest.fixture(name="talk")
def _talk(monkeypatch: pytest.MonkeyPatch):
    """Run the `/ws` handler over the given incoming messages; return what it sent."""
    monkeypatch.setattr(_Socket, "opened", [])
    monkeypatch.setattr(handlers.web, "WebSocketResponse", _Socket)

    def run(ctx: McpHandlerContext, *incoming: Any) -> _Socket:
        monkeypatch.setattr(_Socket, "incoming", list(incoming))
        socket = asyncio.run(make_mcp_handlers(ctx).ws(make_mocked_request("GET", "/ws")))
        assert _Socket.opened == [socket]
        return socket

    return run


def test_ws_without_a_valid_token_gets_one_error_and_is_closed(talk) -> None:
    """The refusal is a JSON-RPC error on the socket, and no message is read after it."""
    seen: list[Any] = []
    ctx = _ctx(seen.append, refused=web.Response(status=401))
    socket = talk(ctx, _text({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
    assert socket.sent == [UNAUTHORIZED]
    assert socket.closed
    assert not seen
    ctx.record_request.assert_not_called()


def test_ws_counts_an_authorized_connection_once(talk) -> None:
    """One connection is one request in the metrics, however many messages it carries."""
    ctx = _ctx()
    talk(ctx, _text({"id": 1, "method": "ping"}), _text({"id": 2, "method": "ping"}))
    ctx.record_request.assert_called_once_with()


def test_ws_subscribe_names_the_topic_and_defaults_it(talk) -> None:
    """The subscribe extension answers by itself and never reaches the JSON-RPC handler."""
    seen: list[Any] = []
    socket = talk(
        _ctx(seen.append),
        _text({"id": 1, "method": "subscribe", "params": {"topic": "audit"}}),
        _text({"id": 2, "method": "subscribe"}),
        _text({"id": 3, "method": "subscribe", "params": None}),
    )
    assert socket.sent == [
        {"jsonrpc": "2.0", "id": 1, "result": {"subscribed": "audit"}},
        {"jsonrpc": "2.0", "id": 2, "result": {"subscribed": "default"}},
        {"jsonrpc": "2.0", "id": 3, "result": {"subscribed": "default"}},
    ]
    assert not seen


def test_ws_unsubscribe_answers_true(talk) -> None:
    """The other half of the extension."""
    seen: list[Any] = []
    socket = talk(_ctx(seen.append), _text({"id": 7, "method": "unsubscribe"}))
    assert socket.sent == [{"jsonrpc": "2.0", "id": 7, "result": {"unsubscribed": True}}]
    assert not seen


def test_ws_runs_a_tool_call_off_the_event_loop_and_everything_else_on_it(talk) -> None:
    """A slow tool must not stop the loop; a cheap method does not pay for a thread."""
    threads: dict[str, int] = {}

    def handle_rpc(message: dict[str, Any]) -> dict[str, Any]:
        threads[message["method"]] = threading.get_ident()
        return {"jsonrpc": "2.0", "id": message["id"], "result": message["method"]}

    socket = talk(_ctx(handle_rpc), _text({"id": 1, "method": "tools/call"}), _text({"id": 2, "method": "tools/list"}))
    assert [reply["result"] for reply in socket.sent] == ["tools/call", "tools/list"]
    assert threads["tools/list"] == threading.get_ident()
    assert threads["tools/call"] != threading.get_ident()


def test_ws_sends_nothing_for_a_notification(talk) -> None:
    """The JSON-RPC handler returns None for a notification, and None is not a message."""
    socket = talk(_ctx(lambda message: None), _text({"method": "notifications/initialized"}))
    assert socket.sent == []


@pytest.mark.parametrize("broken", ["{not json", "[1, 2]"], ids=["malformed", "not an object"])
def test_ws_answers_a_bad_message_with_an_error_and_keeps_serving(talk, broken: str) -> None:
    """One bad message costs the client one error, not the connection."""
    socket = talk(_ctx(), _text(broken), _text({"id": 2, "method": "ping"}))
    assert socket.sent[0]["error"]["code"] == -32603
    assert socket.sent[0]["error"]["message"]
    assert socket.sent[1] == {"jsonrpc": "2.0", "id": 2, "result": "inline"}


def test_ws_reports_a_failing_handler_to_the_client(talk) -> None:
    """The text of the exception is the message of the error."""
    def handle_rpc(message: dict[str, Any]) -> None:
        raise RuntimeError("the tool table is gone")

    socket = talk(_ctx(handle_rpc), _text({"id": 1, "method": "tools/list"}))
    assert socket.sent == [{"jsonrpc": "2.0", "error": {"code": -32603, "message": "the tool table is gone"}}]


@pytest.mark.parametrize("ending", [aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE], ids=lambda kind: kind.name)
def test_ws_stops_reading_at_an_error_or_a_close(talk, ending: aiohttp.WSMsgType) -> None:
    """Nothing queued behind the end of the connection is handled; only an error is logged."""
    ctx = _ctx()
    socket = talk(ctx, types.SimpleNamespace(type=ending, data=None), _text({"id": 9, "method": "ping"}))
    assert socket.sent == []
    assert ctx.log_error.call_count == (1 if ending is aiohttp.WSMsgType.ERROR else 0)


def test_ws_ignores_a_message_that_is_neither_text_nor_an_ending(talk) -> None:
    """A binary frame is skipped and the next text message is still answered."""
    socket = talk(_ctx(), types.SimpleNamespace(type=aiohttp.WSMsgType.BINARY, data=b"\x00"), _text({"id": 3, "method": "ping"}))
    assert socket.sent == [{"jsonrpc": "2.0", "id": 3, "result": "inline"}]


class _Manager:
    """Stands for the external MCP server manager: two servers, one of them running."""

    def __init__(self, *, listing_fails: bool = False) -> None:
        """Choose whether asking the running server for its tools raises."""
        self.listing_fails = listing_fails
        self.asked: list[str] = []

    @staticmethod
    def servers() -> dict[str, dict[str, Any]]:
        """Registered servers, deliberately out of alphabetical order."""
        return {"zeta": {"command": "zeta-mcp", "args": ["--stdio"]}, "alpha": {}}

    @staticmethod
    def status(name: str) -> dict[str, bool]:
        """Only `zeta` is running."""
        return {"running": name == "zeta"}

    def list_tools(self, name: str) -> list[dict[str, str]]:
        """Tools of a server; remembers which servers were asked."""
        self.asked.append(name)
        if self.listing_fails:
            raise RuntimeError("the server stopped answering")
        return [{"name": "search"}, {}]


def _servers(monkeypatch: pytest.MonkeyPatch, manager: _Manager, specs: list[dict[str, Any]]) -> dict[str, Any]:
    monkeypatch.setattr("arena.mcp_client.get_manager", lambda: manager)
    monkeypatch.setattr(custom_tools, "list_tools", lambda: specs)
    response = asyncio.run(make_mcp_handlers(_ctx()).mcp_servers(make_mocked_request("GET", "/v1/mcp/servers")))
    assert response.status == 200
    return json.loads(response.body)


def test_servers_are_listed_by_name_with_the_tools_of_the_running_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stopped server is listed with no tools and is not asked for them."""
    manager = _Manager()
    body = _servers(monkeypatch, manager, [])
    assert manager.asked == ["zeta"]
    assert body["ok"] is True
    assert body["count"] == 2
    assert body["servers"] == [
        {"name": "alpha", "command": "", "args": [], "running": False, "tools": []},
        {"name": "zeta", "command": "zeta-mcp", "args": ["--stdio"], "running": True, "tools": ["search", ""]},
    ]
    assert body["custom_tools"] == []


def test_a_running_server_that_cannot_list_its_tools_is_still_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """One broken server does not take the whole page down."""
    body = _servers(monkeypatch, _Manager(listing_fails=True), [])
    assert body["servers"][1] == {"name": "zeta", "command": "zeta-mcp", "args": ["--stdio"], "running": True, "tools": []}


def test_a_custom_tool_that_wraps_one_tool_is_described(monkeypatch: pytest.MonkeyPatch) -> None:
    """Name, risk, the wrapped tool, and the parameters from its schema."""
    spec = {
        "name": "disk", "description": "free space", "risk": "low", "call": {"tool": "exec.exec"},
        "inputSchema": {"properties": {"path": {}, "unit": {}}, "required": ["path"]},
    }
    body = _servers(monkeypatch, _Manager(), [spec])
    assert body["custom_tools"] == [{
        "name": "disk", "description": "free space", "risk": "low", "wraps": "exec.exec",
        "steps": [], "params": ["path", "unit"], "required": ["path"],
    }]


def test_a_composite_custom_tool_lists_its_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """`wraps` names every step in order, and `steps` carries the same pairs."""
    spec = {"name": "both", "steps": [{"id": "a", "tool": "fs.read", "args": {}}, {"id": "b", "tool": "fs.write"}]}
    body = _servers(monkeypatch, _Manager(), [spec])
    assert body["custom_tools"] == [{
        "name": "both", "description": "", "risk": "medium", "wraps": "composite: a->fs.read, b->fs.write",
        "steps": [{"id": "a", "tool": "fs.read"}, {"id": "b", "tool": "fs.write"}], "params": [], "required": [],
    }]


@pytest.mark.parametrize("spec", [{}, {"steps": []}, {"steps": "a"}, {"call": None, "inputSchema": None}], ids=str)
def test_a_custom_tool_with_nothing_filled_in_gets_the_defaults(monkeypatch: pytest.MonkeyPatch, spec: dict[str, Any]) -> None:
    """An empty or odd `steps` is not a composite; missing fields have fixed defaults."""
    body = _servers(monkeypatch, _Manager(), [spec])
    assert body["custom_tools"] == [{
        "name": "", "description": "", "risk": "medium", "wraps": "", "steps": [], "params": [], "required": [],
    }]
