"""MCP tool calls must leave an audit record (#764).

Measured bug: a command run through MCP (exec.exec / fs.write) produced no
audit.jsonl record, while the same action over REST did. The MCP dispatcher is
the single gate (arena.mcp.tools.call_tool) so the audit belongs there.
"""
from __future__ import annotations

import json
from pathlib import Path

from arena.mcp.tools import McpToolContext, make_mcp_tool_runtime


def _ctx(tmp_path: Path, audit_sink: list[dict]):
    def _any(*a, **k):
        return {}

    return McpToolContext(
        version="test",
        bin_dir=tmp_path,
        bridge_dir=tmp_path,
        reports_dir=tmp_path,
        subprocess_kwargs=lambda: {},
        blocked_reason=lambda _cmd: None,
        first_word=lambda c, *_a, **_k: (str(c).split() or [""])[0],
        cautious_allow=set(),
        under_root=lambda _p, _r: True,
        write_fact=lambda *_a, **_k: None,
        load_facts=lambda *_a, **_k: [],
        recall_sync=_any,
        recall_digest_sync=_any,
        audit=audit_sink.append,
        app_config=_any,
        common_status=_any,
        build_plan=_any,
        file_watch_list_sync=_any,
        file_watch_add_sync=_any,
        file_watch_remove_sync=_any,
        react_sync=_any,
        reflect_sync=_any,
        utc_now=lambda: "2026-01-01T00:00:00+00:00",
        skills_list_sync_with_cache=_any,
        skills_run_sync=_any,
        play_beep_sync=_any,
        send_notification_sync=_any,
    )


def test_exec_tool_call_is_audited(tmp_path):
    events: list[dict] = []
    rt = make_mcp_tool_runtime(_ctx(tmp_path, events))

    rt.call_tool("exec.echo", {"text": "hello"}, transport="mcp", request_id=42)

    tool_events = [e for e in events if e.get("type") == "mcp_tool_call"]
    assert tool_events, f"no mcp_tool_call audit event recorded: {events!r}"
    ev = tool_events[-1]
    assert ev["tool"] == "exec.echo"
    assert ev["transport"] == "mcp"
    assert ev["request_id"] == 42
    assert ev["ok"] is True
    assert "arg_keys" in ev


def test_fs_write_tool_call_is_audited(tmp_path):
    events: list[dict] = []
    rt = make_mcp_tool_runtime(_ctx(tmp_path, events))
    target = tmp_path / "w.txt"

    rt.call_tool("fs.write", {"path": str(target), "content": "mcp-marker-2"}, transport="mcp", request_id="r1")

    tool_events = [e for e in events if e.get("type") == "mcp_tool_call" and e.get("tool") == "fs.write"]
    assert tool_events, f"no fs.write audit event recorded: {events!r}"
    ev = tool_events[-1]
    assert ev["ok"] is True
    assert ev["request_id"] == "r1"
    # path is greppable at top level; content is not dumped raw as a top-level blob
    assert ev.get("path") == str(target)
    assert ev.get("arguments", {}).get("content", "").startswith("<omitted:")


def test_exec_command_is_recorded_in_audit_event(tmp_path):
    events: list[dict] = []
    rt = make_mcp_tool_runtime(_ctx(tmp_path, events))

    # exec.exec may be blocked or unavailable in this minimal test context, but
    # the dispatcher must still emit an audit record for the attempt.
    rt.call_tool("exec.exec", {"cmd": "echo mcp-marker-2"}, transport="mcp", request_id=7)

    tool_events = [e for e in events if e.get("type") == "mcp_tool_call" and e.get("tool") == "exec.exec"]
    assert tool_events, f"no exec.exec audit event recorded: {events!r}"
    ev = tool_events[-1]
    assert ev["request_id"] == 7
    # cmd is lifted to top level so audit sanitizer applies cmd handling and
    # operators can grep for the command.
    assert ev.get("cmd") == "echo mcp-marker-2"


def test_handle_rpc_tools_call_passes_transport_and_request_id(tmp_path):
    events: list[dict] = []
    rt = make_mcp_tool_runtime(_ctx(tmp_path, events))

    rt.handle_rpc({
        "jsonrpc": "2.0",
        "id": 99,
        "method": "tools/call",
        "params": {"name": "exec.echo", "arguments": {"text": "hi"}},
    })

    tool_events = [e for e in events if e.get("type") == "mcp_tool_call"]
    assert tool_events, f"no mcp_tool_call audit event recorded: {events!r}"
    ev = tool_events[-1]
    assert ev["tool"] == "exec.echo"
    assert ev["transport"] == "mcp"
    assert ev["request_id"] == 99


def test_audit_failure_does_not_break_tool_call(tmp_path):
    def boom(_event):
        raise RuntimeError("disk full")

    rt = make_mcp_tool_runtime(_ctx(tmp_path, []))
    # Replace audit with a failing one by rebuilding context manually.
    ctx = _ctx(tmp_path, [])
    ctx = McpToolContext(**{**ctx.__dict__, "audit": boom})
    rt = make_mcp_tool_runtime(ctx)

    result = rt.call_tool("exec.echo", {"text": "hello"})
    # Tool still returns a result; audit failure must not surface.
    assert isinstance(result, dict)
    assert not result.get("isError")
