"""What an MCP client is told when the bridge behind the SDK fails, is slow, or cannot start (#790)."""
from __future__ import annotations

import asyncio
import threading
import types
from typing import Any
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from arena.handler_context import McpHandlerContext

# An interpreter whose `mcp` belongs to another tool fails this import with an ImportError that is not
# "module not found" (seen on Windows next to serena-agent); the gate tests cover that interpreter.
sdk_server = pytest.importorskip("arena.mcp.sdk_server", reason="needs the pinned MCP SDK", exc_type=ImportError)


class _ManagerThatCannotStart:
    """Stands for the SDK session manager's `run()`: entering it fails."""

    async def __aenter__(self) -> None:
        """Fail the way a task group that cannot start would."""
        raise RuntimeError("the session manager did not start")

    async def __aexit__(self, *failure: object) -> bool:
        """Never reached; a context manager needs it."""
        return False


def _sdk(handle_rpc: Any) -> Any:
    return sdk_server.SdkMcp(McpHandlerContext(
        require_auth=lambda request: None, record_request=mock.Mock(),
        cors_json_response=lambda body, status=200: web.json_response(body, status=status),
        handle_rpc=handle_rpc, log_error=mock.Mock(), executor=None,
    ))


def _refusal(handle_rpc: Any, method: str, *arguments: Any) -> Any:
    """Call one of the two callbacks the SDK is given; return the MCP error it raises."""
    async def main() -> Any:
        callback = getattr(_sdk(handle_rpc), method)
        with pytest.raises(sdk_server.MCPError) as caught:
            await callback(None, *arguments)
        return caught.value

    return asyncio.run(main())


def _call(name: str = "echo", arguments: dict[str, Any] | None = None) -> Any:
    return sdk_server.CallToolRequestParams(name=name, arguments=arguments)


@pytest.mark.parametrize("answer", [None, {"jsonrpc": "2.0", "id": 0, "error": {"code": -32000, "message": "busy"}}], ids=["nothing", "an error"])
def test_tools_list_without_a_catalogue_is_an_internal_error(answer: Any) -> None:
    """The client gets a JSON-RPC error, not an empty list that looks like a bridge without tools."""
    error = _refusal(lambda message: answer, "_list_tools", None)
    assert error.code == -32603
    assert "no catalogue" in error.message


def test_a_tool_call_the_dispatcher_does_not_answer_is_an_invalid_request() -> None:
    """None is what the dispatcher returns for a notification: master's settle says so as -32600, not as a fault."""
    error = _refusal(lambda message: None, "_call_tool", _call())
    assert error.code == -32600
    assert "is a notification" in error.message


def test_a_tool_call_reaches_the_dispatcher_with_its_name_and_an_object_of_arguments() -> None:
    """A client may omit `arguments`; the dispatcher always gets an object."""
    seen: list[dict[str, Any]] = []

    def handle_rpc(message: dict[str, Any]) -> dict[str, Any]:
        seen.append(message)
        return {"jsonrpc": "2.0", "id": 0, "result": {"content": [], "isError": False}}

    async def main() -> None:
        sdk = _sdk(handle_rpc)
        await sdk._call_tool(types.SimpleNamespace(request_id="sdk-call-1"), _call("fs.read"))
        await sdk._call_tool(types.SimpleNamespace(request_id="sdk-call-2"), _call("fs.read", {"path": "a"}))

    asyncio.run(main())
    assert [message["id"] for message in seen] == ["sdk-call-1", "sdk-call-2"]
    assert [message["method"] for message in seen] == ["tools/call", "tools/call"]
    assert [message["params"] for message in seen] == [{"name": "fs.read", "arguments": {}}, {"name": "fs.read", "arguments": {"path": "a"}}]


def test_a_tool_call_over_the_limit_is_answered_while_the_tool_is_still_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """The limit ends the wait, not the tool: the error says so, and the tool finishes on its own later."""
    release, finished = threading.Event(), threading.Event()
    still_running: list[bool] = []

    def slow(message: dict[str, Any]) -> dict[str, Any]:
        release.wait(10)
        finished.set()
        return {"jsonrpc": "2.0", "id": 0, "result": {"content": [], "isError": False}}

    async def main() -> Any:
        sdk, params = _sdk(slow), _call()
        try:
            with pytest.raises(sdk_server.MCPError) as caught:
                await sdk._call_tool(None, params)
            still_running.append(not finished.is_set())
        finally:
            release.set()
        return caught.value

    monkeypatch.setattr(sdk_server, "TOOL_CALL_S", 0.05)
    error = asyncio.run(main())
    assert error.code == -32000
    assert "timed out" in error.message
    assert "may still be running" in error.message
    assert still_running == [True]
    assert finished.wait(5)


def test_a_session_manager_that_cannot_start_fails_every_request_instead_of_hanging() -> None:
    """The request waits for the manager to be ready; a manager that died must end that wait with its error."""
    async def main() -> list[str]:
        sdk = _sdk(lambda message: None)
        sdk._manager = types.SimpleNamespace(run=_ManagerThatCannotStart)
        errors = []
        for _ in range(2):
            answer = asyncio.wait_for(sdk.streamable(make_mocked_request("POST", "/mcp")), 2)
            with pytest.raises(RuntimeError) as caught:
                await answer
            errors.append(str(caught.value))
        return errors

    assert asyncio.run(main()) == ["the session manager did not start"] * 2
