"""#623: `mcp_server.install` gives the test tool the arguments the caller gave, and none when none were given."""
from __future__ import annotations

import json
import sys

import pytest

from arena import mcp_server_foundry as F
from arena.mcp.tool_mcp_server_foundry import handle_mcp_server_foundry_tool

# A server that checks its input the way its schema says: `state` takes no
# arguments, `say` takes `word`. Anything else is answered as an error.
STRICT_SERVER = r'''
import json, sys
NO_ARGUMENTS = {"type": "object", "properties": {}, "additionalProperties": False}
ONE_WORD = {"type": "object", "properties": {"word": {"type": "string"}}, "required": ["word"], "additionalProperties": False}
TOOLS = [
    {"name": "state", "description": "Report the state.", "inputSchema": NO_ARGUMENTS},
    {"name": "say", "description": "Say a word.", "inputSchema": ONE_WORD},
]
ALLOWED = {"state": set(), "say": {"word"}}

def reply(rid, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\n")
    sys.stdout.flush()

def text(value, is_error=False):
    return {"isError": is_error, "content": [{"type": "text", "text": json.dumps(value)}]}

for line in sys.stdin:
    req = json.loads(line)
    rid, method, params = req.get("id"), req.get("method"), req.get("params") or {}
    if method == "initialize":
        reply(rid, {"protocolVersion": "2025-03-26", "serverInfo": {"name": "strict", "version": "1"}, "capabilities": {"tools": {}}})
    elif method == "tools/list":
        reply(rid, {"tools": TOOLS})
    elif method == "tools/call":
        name, args = params.get("name"), params.get("arguments")
        unknown = sorted(set(args) - ALLOWED[name])
        reply(rid, text({"unexpected": unknown}, is_error=True) if unknown else text({"got": args}))
    elif rid is not None:
        reply(rid, {})
'''


@pytest.fixture(name="strict")
def _strict(tmp_path, monkeypatch) -> str:
    """An authored server named `strict` in a home of its own."""
    monkeypatch.setenv("ARENA_AGENT_HOME", str(tmp_path))
    made = F.create("strict", files=[{"path": "server.py", "content": STRICT_SERVER}], command=sys.executable)
    assert made["ok"] is True, made
    return "strict"


def _got(installed: dict) -> dict:
    """The arguments the server says it was called with."""
    return json.loads(installed["test"]["call"]["content"][0]["text"])["got"]


def _installed_servers(home) -> dict:
    """The servers in mcp.json; the file is only written by the first install."""
    config = home / "mcp" / "mcp.json"
    return json.loads(config.read_text(encoding="utf-8"))["mcpServers"] if config.exists() else {}


def test_a_tool_that_takes_no_arguments_is_called_with_none(strict, tmp_path):
    out = F.install(strict, test_tool="state")
    assert out["ok"] is True, out
    assert _got(out) == {}
    assert strict in _installed_servers(tmp_path)


def test_an_empty_object_is_passed_as_an_empty_object(strict):
    out = F.install(strict, test_tool="state", test_arguments={})
    assert out["ok"] is True, out
    assert _got(out) == {}


def test_the_arguments_given_reach_the_tool_unchanged(strict):
    out = F.install(strict, test_tool="say", test_arguments={"word": "hello"})
    assert out["ok"] is True, out
    assert _got(out) == {"word": "hello"}


def test_a_test_call_the_server_refuses_still_stops_the_install(strict, tmp_path):
    out = F.install(strict, test_tool="state", test_arguments={"text": "install-proof"})
    assert out["ok"] is False
    assert out["error"] == "server test failed; not installed"
    assert json.loads(out["test"]["call"]["content"][0]["text"]) == {"unexpected": ["text"]}
    assert strict not in _installed_servers(tmp_path)


def test_the_sample_echo_server_still_installs_when_only_the_tool_is_named(tmp_path, monkeypatch):
    monkeypatch.setenv("ARENA_AGENT_HOME", str(tmp_path))
    F.create("demo", command=sys.executable)
    out = F.install("demo", test_tool="echo")
    assert out["ok"] is True, out
    answered = json.loads(out["test"]["call"]["content"][0]["text"])
    assert answered == {"ok": True, "marker": "MCP_SERVER_FOUNDRY_PROOF", "text": ""}


@pytest.mark.parametrize(
    ("given", "passed_on"),
    [({}, None), ({"test_arguments": {}}, {}), ({"test_arguments": {"word": "hi"}}, {"word": "hi"}), ({"test_arguments": "not an object"}, None)],
)
def test_the_mcp_tool_hands_the_arguments_to_install_as_they_came(monkeypatch, given, passed_on):
    seen = {}

    def install(name, **kwargs):
        seen.update(kwargs, name=name)
        return {"ok": True}

    monkeypatch.setattr(F, "install", install)
    handle_mcp_server_foundry_tool("mcp_server.install", {"name": "strict", "test_tool": "state", **given}, ctx=object())
    assert seen == {"name": "strict", "force": False, "test_tool": "state", "test_arguments": passed_on}
