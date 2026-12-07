"""The standalone MCP server offers the tools its dispatcher has (#750)."""
from __future__ import annotations

import io
import json
import re
import types
from typing import Any

import pytest

from arena.mcp import standalone_http, standalone_rpc, standalone_tools, ws_frames, ws_server
from arena.mcp.tool_registry import MCP_TOOLS


def offered() -> list[dict[str, Any]]:
    """What `tools/list` answers."""
    answer = standalone_rpc.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert answer is not None
    return answer["result"]["tools"]


def health() -> dict[str, Any]:
    """The body of `GET /health`, from a handler with no socket under it."""
    out = io.BytesIO()
    handler = standalone_http.H.__new__(standalone_http.H)
    handler.path, handler.wfile, handler.rfile = "/health", out, io.BytesIO()
    handler.headers = {}
    handler.client_address, handler.request_version = ("127.0.0.1", 0), "HTTP/1.1"
    handler.requestline, handler.command = "GET /health HTTP/1.1", "GET"
    handler.do_GET()
    head, _, body = out.getvalue().partition(b"\r\n\r\n")
    assert head.split()[1] == b"200"
    return json.loads(body)


def test_tools_list_names_the_tools_of_the_dispatcher_and_no_other() -> None:
    assert sorted(tool["name"] for tool in offered()) == sorted(standalone_tools._TOOL_HANDLERS)


def test_every_offered_tool_is_an_entry_of_the_catalogue_in_its_order() -> None:
    listed = offered()
    assert listed == [tool for tool in MCP_TOOLS if tool in listed]
    assert len(listed) < len(MCP_TOOLS)


def test_health_counts_the_tools_that_are_offered() -> None:
    assert health()["tools"] == len(offered()) == len(standalone_tools._TOOL_HANDLERS)


class NoSocket:
    """A listening socket that accepts nobody: `accept` ends the server the way Ctrl+C does."""

    def __getattr__(self, name: str) -> Any:
        """Whatever else the server calls on it (`bind`, `listen`, `close`, `start`) does nothing."""
        return lambda *args: None

    def accept(self) -> Any:
        raise KeyboardInterrupt


def test_the_websocket_server_announces_the_count_it_offers(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    listening = NoSocket()
    monkeypatch.setattr(ws_server, "socket", types.SimpleNamespace(
        socket=lambda *args: listening, AF_INET=0, SOCK_STREAM=0, SOL_SOCKET=0, SO_REUSEADDR=0))
    monkeypatch.setattr(ws_server, "threading", types.SimpleNamespace(Thread=lambda **kwargs: NoSocket()))
    monkeypatch.setattr(ws_server, "_prepare_notify_queue", lambda queue: None)
    monkeypatch.setattr("sys.argv", ["ws", "--port", "0"])
    ws_server.main()
    assert f"(tools={len(offered())})" in capsys.readouterr().out
    assert ws_frames.TOOLS is standalone_tools.TOOLS


@pytest.mark.parametrize("name", ["fs.write_base64", "fs.edit", "desktop.windows", "exec.script", "no.such.tool"])
def test_a_tool_the_dispatcher_does_not_have_is_not_offered_and_is_answered_unknown(name: str) -> None:
    assert name not in standalone_tools._TOOL_HANDLERS
    assert name not in [tool["name"] for tool in offered()]
    answer = standalone_tools.call_tool(name, {})
    assert (answer["isError"], answer["content"][0]["text"]) == (True, f"Unknown tool: {name}")


def test_the_catalogue_has_tools_this_server_does_not_offer() -> None:
    in_catalogue = {tool["name"] for tool in MCP_TOOLS}
    assert {"fs.write_base64", "fs.edit", "desktop.windows"} <= in_catalogue
    assert set(standalone_tools._TOOL_HANDLERS) < in_catalogue


def tools_named_in(text: str) -> set[str]:
    """Whole dotted names in a text that are in a namespace of the catalogue: `exec.script` is one, `os.path` is not."""
    namespaces = {tool["name"].split(".")[0] for tool in MCP_TOOLS}
    return {word for word in re.findall(r"[a-z_]+(?:\.[a-z0-9_]+)+", text) if word.split(".")[0] in namespaces}


def test_the_reading_of_a_description_finds_a_whole_name_and_not_a_part_of_one() -> None:
    assert tools_named_in("use `fs.write_base64`, or fs.edit.") == {"fs.write_base64", "fs.edit"}
    assert tools_named_in("multi-line scripts: exec.script") == {"exec.script"}
    assert tools_named_in("no tool here, see docs/MCP.md and os.path") == set()


@pytest.mark.parametrize("tool", standalone_tools.TOOLS, ids=lambda tool: tool["name"])
def test_a_description_sends_the_caller_to_no_tool_this_server_does_not_have(tool: dict[str, Any]) -> None:
    assert tools_named_in(tool["description"]) <= set(standalone_tools._TOOL_HANDLERS)
    assert "/v1/" not in tool["description"]


@pytest.mark.parametrize("tool", MCP_TOOLS, ids=lambda tool: tool["name"])
def test_a_description_calls_a_tool_an_alias_of_a_tool_of_the_catalogue_only(tool: dict[str, Any]) -> None:
    aliased = re.findall(r"alias for `+([^`]+)`+", tool["description"])
    assert set(aliased) <= {entry["name"] for entry in MCP_TOOLS}


def test_the_reading_of_an_alias_finds_the_name() -> None:
    assert re.findall(r"alias for `+([^`]+)`+", "Namespaced alias for ``ping``. Return pong.") == ["ping"]
