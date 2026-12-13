"""A tool call whose audit records cannot be started still runs; a fingerprint tells two commands apart (#764)."""
from __future__ import annotations

import hashlib

from arena.mcp import call_audit, tools as mcp_tools
from arena.observability.audit import sanitize_audit_event
from tests.test_mcp_tool_audit_764 import _runtime


def _no_random_source(_size: int) -> str:
    raise OSError("the system has no random source")


def test_a_call_runs_when_its_audit_records_cannot_be_started(tmp_path, monkeypatch, caplog):
    runtime, events = _runtime(tmp_path)
    expected = runtime.call_tool("exec.echo", {"text": "hello"})
    del events[:]
    monkeypatch.setattr(call_audit.secrets, "token_hex", _no_random_source)

    with caplog.at_level("WARNING", logger=call_audit.logger.name):
        result = runtime.call_tool("exec.echo", {"text": "hello"}, transport="extension", request_id="ext-9")

    # Without an id the two records could not be told from those of another call: none is written.
    assert result == expected
    assert events == []
    assert [record.getMessage() for record in caplog.records] == [
        "MCP tool call is not audited: its records could not be started (OSError)",
    ]


def test_a_call_made_inside_one_that_has_no_records_keeps_its_own(tmp_path, monkeypatch):
    runtime, events = _runtime(tmp_path)
    token_hex = call_audit.secrets.token_hex

    def nested_dispatch(name, _args, *, ctx):
        del ctx
        if name == "outer.ledger-test":
            monkeypatch.setattr(call_audit.secrets, "token_hex", token_hex)
            return runtime.call_tool("unknown.ledger-test", {})
        return None

    monkeypatch.setattr(mcp_tools, "handle_custom_tool", nested_dispatch)
    monkeypatch.setattr(call_audit.secrets, "token_hex", _no_random_source)

    runtime.call_tool("outer.ledger-test", {}, transport="extension", request_id="ext-9")
    runtime.call_tool("unknown.ledger-test", {})

    # The inner call says where it came from; the call after both inherits nothing.
    assert [(event["type"], event["tool"], event["transport"], event["request_id"]) for event in events] == [
        ("mcp_tool_call_start", "unknown.ledger-test", "extension", "ext-9"),
        ("mcp_tool_call", "unknown.ledger-test", "extension", "ext-9"),
        ("mcp_tool_call_start", "unknown.ledger-test", "internal", None),
        ("mcp_tool_call", "unknown.ledger-test", "internal", None),
    ]


def test_a_call_with_no_records_still_tells_the_call_around_it_how_it_went(monkeypatch):
    # A custom tool that hands back what `fs.read` returned: a file that holds `{"ok": false}`. The read
    # succeeded, and the text is the file's. Only the read has no records (no id could be made for it).
    events: list[dict] = []
    read = {"content": [{"type": "text", "text": '{"ok": false, "error": "PRIVATE"}'}]}
    outer = call_audit.ToolCallAudit(call_audit.ToolCallAuditContext(events.append, "test", 7), "custom.reader", {})
    monkeypatch.setattr(call_audit.secrets, "token_hex", _no_random_source)
    inner_context = call_audit.ToolCallAuditContext(events.append, "test", 7, parent=outer)

    call_audit.ToolCallAudit(inner_context, "fs.read", {"path": "notes.txt"}).finish(read)
    outer.finish(read)

    assert [(event["type"], event["tool"]) for event in events] == [
        ("mcp_tool_call_start", "custom.reader"), ("mcp_tool_call", "custom.reader"),
    ]
    assert events[1]["ok"] is True


def test_a_command_with_half_a_surrogate_pair_has_a_fingerprint_of_its_own():
    lone, mark = sanitize_audit_event({"cmd": "echo \ud83d"}), sanitize_audit_event({"cmd": "echo ?"})

    assert lone["cmd_sha256"] != mark["cmd_sha256"]
    # A command that UTF-8 can encode is hashed as before: the fingerprint of the UTF-8 bytes.
    plain = sanitize_audit_event({"cmd": "echo Иван"})
    assert plain["cmd_sha256"] == hashlib.sha256("echo Иван".encode()).hexdigest()
    assert mark["cmd_sha256"] == hashlib.sha256(b"echo ?").hexdigest()
