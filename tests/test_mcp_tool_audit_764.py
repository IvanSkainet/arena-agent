"""MCP tool-call audit regression and privacy tests."""
from __future__ import annotations

import secrets
from pathlib import Path

from arena.mcp import tools as mcp_tools
from arena.mcp.tool_call_audit import audit_tool_result_ok, sanitize_tool_arguments
from arena.mcp.tools import McpToolContext, make_mcp_tool_runtime
from arena.observability.redact import register_literal_secret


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

    # Replace audit with a failing one by rebuilding context manually.
    ctx = _ctx(tmp_path, [])
    ctx = McpToolContext(**{**ctx.__dict__, "audit": boom})
    rt = make_mcp_tool_runtime(ctx)

    result = rt.call_tool("exec.echo", {"text": "hello"})
    # Tool still returns a result; audit failure must not surface.
    assert isinstance(result, dict)
    assert not result.get("isError")


def test_nested_arguments_redact_credentials_and_omit_payloads():
    args = {
        "auth": {"type": "bearer", "value": "literal-private-token"},
        "headers": {"X-Api-Key": "header-secret", "Cookie": "session-cookie"},
        "files": [{"path": "note.txt", "content": "file contents"}],
        "runs": [{"code": "print('private')"}],
    }

    sanitized = sanitize_tool_arguments(args)

    assert sanitized["auth"] == "<redacted>"
    assert sanitized["headers"] == {"X-Api-Key": "<redacted>", "Cookie": "<redacted>"}
    assert sanitized["files"][0]["content"].startswith("<omitted:")
    assert sanitized["runs"][0]["code"].startswith("<omitted:")


def test_string_is_redacted_before_truncation():
    secret = secrets.token_urlsafe(32)
    register_literal_secret(secret, kind="test-secret")
    sanitized = sanitize_tool_arguments({"description": "x" * 1990 + secret})

    assert secret not in sanitized["description"]
    assert "<redacted" in sanitized["description"]
    assert "<truncated" in sanitized["description"]


def test_dispatch_event_uses_bounded_recursive_arguments(tmp_path):
    events: list[dict] = []
    rt = make_mcp_tool_runtime(_ctx(tmp_path, events))
    sensitive = "literal-token-for-audit-test"

    rt.call_tool("unknown.audit-test", {
        "auth": {"value": sensitive},
        "headers": {"X-Api-Key": sensitive, "Cookie": sensitive},
        "files": [{"content": "large private file"}],
    })

    event = events[-1]
    assert event["transport"] == "internal"
    assert sensitive not in repr(event)
    assert event["arguments"]["files"][0]["content"].startswith("<omitted:")
    assert event["arguments"]["headers"]["Cookie"] == "<redacted>"


def test_nested_calls_inherit_transport_and_request_id(tmp_path, monkeypatch):
    events: list[dict] = []
    rt = make_mcp_tool_runtime(_ctx(tmp_path, events))

    def nested_dispatch(name, _args, *, ctx):
        if name == "outer.audit-test":
            return ctx.call_tool("inner.audit-test", {})
        if name == "inner.audit-test":
            return {"content": [{"type": "text", "text": "ok"}]}
        return None

    monkeypatch.setattr(mcp_tools, "handle_custom_tool", nested_dispatch)
    rt.call_tool("outer.audit-test", {}, transport="extension", request_id="extension-call-1")

    nested_event, outer_event = events
    assert nested_event["transport"] == outer_event["transport"] == "extension"
    assert nested_event["request_id"] == outer_event["request_id"] == "extension-call-1"


def test_non_mcp_json_rpc_ingress_preserves_transport_and_external_request_id(tmp_path):
    events: list[dict] = []
    rt = make_mcp_tool_runtime(_ctx(tmp_path, events))

    rt.handle_rpc({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "unknown.audit-test", "arguments": {}},
    }, transport="gateway", audit_request_id="gateway-request-9")

    event = events[-1]
    assert event["transport"] == "gateway"
    assert event["request_id"] == "gateway-request-9"


def test_exec_nonzero_and_timeout_are_not_audited_as_success():
    # `exec_answer` always emits both streams, empty ones included, so the
    # process-record shape is present on every real exec result.
    assert not audit_tool_result_ok({
        "isError": False,
        "content": [{"type": "text", "text": '{"exit": 7, "stdout": "", "stderr": "boom"}'}],
    })
    assert not audit_tool_result_ok({
        "isError": False,
        "content": [{"type": "text", "text": '{"exit": null, "stdout": "", "stderr": "", "timed_out": true}'}],
    })
    assert audit_tool_result_ok({
        "isError": False,
        "content": [{"type": "text", "text": '{"exit": 0, "stdout": "hi", "stderr": ""}'}],
    })


def test_file_contents_that_look_like_status_are_not_audited_as_failures():
    # A successful read of a JSON file must stay successful: the file's keys
    # are data, not a verdict about the read.
    for text in ('{"ok": false}', '{"exit": 1}', '{"ok": false, "exit": 2}'):
        assert audit_tool_result_ok({
            "isError": False,
            "content": [{"type": "text", "text": text}],
        }), text


def test_error_envelope_without_isError_is_audited_as_failure():
    assert not audit_tool_result_ok({
        "isError": False,
        "content": [{"type": "text", "text": '{"ok": false, "error": "not found"}'}],
    })


def test_lifted_cmd_and_path_fields_are_redacted_and_bounded():
    events: list[dict] = []
    rt = make_mcp_tool_runtime(_ctx(tmp_path=Path("/tmp"), audit_sink=events))
    secret = secrets.token_urlsafe(24)
    register_literal_secret(secret, kind="test-secret")

    rt.call_tool("exec.exec", {"cmd": f"echo {secret}", "cwd": "x" * 2100})

    event = events[-1]
    assert secret not in repr(event)
    assert event["cmd"].startswith("echo ") and "<redacted" in event["cmd"]
    assert "<truncated" in event["cwd"]
    assert len(event["cwd"]) < 2100


def test_audit_context_is_reset_when_a_handler_raises_base_exception(tmp_path, monkeypatch):
    events: list[dict] = []
    rt = make_mcp_tool_runtime(_ctx(tmp_path, events))

    def boom(name, args, *, ctx):
        if name == "outer.ledger-test":
            raise KeyboardInterrupt
        return None

    monkeypatch.setattr(mcp_tools, "handle_custom_tool", boom)
    try:
        rt.call_tool("outer.ledger-test", {}, transport="extension", request_id="ext-7")
    except KeyboardInterrupt:
        pass

    rt.call_tool("unknown.ledger-test", {})

    assert events[-1]["transport"] == "internal"
    assert events[-1]["request_id"] is None
