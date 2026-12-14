"""A tool call through the MCP dispatcher leaves two audit records, and neither holds what it must not (#764)."""
from __future__ import annotations

import datetime
import json
import secrets
from pathlib import Path

import pytest

from arena.mcp import tools as mcp_tools
from arena.mcp.call_audit import tool_call_outcome
from arena.mcp.tools import McpToolContext, make_mcp_tool_runtime
from arena.observability import webhooks
from arena.observability.audit import sanitize_audit_event, write_audit_event
from arena.observability.audit_enhanced import digest
from arena.observability.redact import register_literal_secret


def _ctx(tmp_path: Path, audit_sink: list[dict]):
    def _any(*_a, **_k):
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


def _text(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}]}


def _runtime(tmp_path: Path) -> tuple:
    events: list[dict] = []
    return make_mcp_tool_runtime(_ctx(tmp_path, events)), events


def _done(events: list[dict]) -> list[dict]:
    return [event for event in events if event["type"] == "mcp_tool_call"]


def _started(events: list[dict]) -> list[dict]:
    return [event for event in events if event["type"] == "mcp_tool_call_start"]


def test_a_call_leaves_a_start_record_and_a_completion_record(tmp_path):
    runtime, events = _runtime(tmp_path)

    runtime.call_tool("exec.echo", {"text": "hello"}, transport="mcp", request_id=42)

    assert [event["type"] for event in events] == ["mcp_tool_call_start", "mcp_tool_call"]
    start, done = events
    assert start["call_id"] == done["call_id"]
    assert len(start["call_id"]) == 16
    for event in events:
        assert event["tool"] == "exec.echo"
        assert event["transport"] == "mcp"
        assert event["request_id"] == 42
        assert event["arg_keys"] == ["text"]
    assert done["ok"] is True
    assert isinstance(done["duration_ms"], int)
    assert "ok" not in start


def test_two_calls_have_two_call_ids(tmp_path):
    runtime, events = _runtime(tmp_path)

    runtime.call_tool("exec.echo", {"text": "a"})
    runtime.call_tool("exec.echo", {"text": "a"})

    assert len({event["call_id"] for event in events}) == 2


def test_the_start_record_is_written_before_the_handler_runs(tmp_path, monkeypatch):
    runtime, events = _runtime(tmp_path)
    seen_by_the_handler: list[list[dict]] = []

    def handler(name, _args, *, ctx):
        del ctx
        if name == "slow.audit-test":
            seen_by_the_handler.append(list(events))
            return _text("done")
        return None

    monkeypatch.setattr(mcp_tools, "handle_custom_tool", handler)
    runtime.call_tool("slow.audit-test", {"path": "/srv/x"})

    assert [event["type"] for event in seen_by_the_handler[0]] == ["mcp_tool_call_start"]
    assert seen_by_the_handler[0][0]["path"] == "/srv/x"


def test_a_call_that_never_returns_is_still_in_the_log(tmp_path, monkeypatch):
    runtime, events = _runtime(tmp_path)

    def handler(name, _args, *, ctx):
        del ctx
        if name == "dying.audit-test":
            raise SystemExit(3)

    monkeypatch.setattr(mcp_tools, "handle_custom_tool", handler)
    with pytest.raises(SystemExit):
        runtime.call_tool("dying.audit-test", {"cmd": "shutdown now"}, transport="mcp", request_id=5)

    assert [event["type"] for event in events] == ["mcp_tool_call_start"]
    assert events[0]["cmd"] == "shutdown now"
    assert events[0]["request_id"] == 5


def test_fs_write_is_audited_without_the_content(tmp_path):
    runtime, events = _runtime(tmp_path)
    target = tmp_path / "w.txt"

    runtime.call_tool("fs.write", {"path": str(target), "content": "mcp-marker-2"}, transport="mcp", request_id="r1")

    start, done = events
    assert done["ok"] is True
    assert done["request_id"] == "r1"
    assert done["path"] == str(target)
    assert start["path"] == str(target)
    assert start["arguments"]["content"] == "<omitted:12 chars>"
    assert "mcp-marker-2" not in repr(events)
    # The argument tree is in the start record only: the completion record does not repeat it.
    assert "arguments" not in done


def test_the_command_of_exec_is_in_both_records(tmp_path):
    runtime, events = _runtime(tmp_path)

    # exec.exec may be refused in this minimal context; the attempt is recorded either way.
    runtime.call_tool("exec.exec", {"cmd": "echo mcp-marker-2"}, transport="mcp", request_id=7)

    assert [event["cmd"] for event in events] == ["echo mcp-marker-2", "echo mcp-marker-2"]
    assert _done(events)[0]["request_id"] == 7


def test_handle_rpc_passes_the_transport_and_the_request_id(tmp_path):
    runtime, events = _runtime(tmp_path)

    runtime.handle_rpc({
        "jsonrpc": "2.0",
        "id": 99,
        "method": "tools/call",
        "params": {"name": "exec.echo", "arguments": {"text": "hi"}},
    })

    done = _done(events)[0]
    assert done["tool"] == "exec.echo"
    assert done["transport"] == "mcp"
    assert done["request_id"] == 99


def test_an_ingress_that_is_not_mcp_keeps_its_transport_and_its_own_request_id(tmp_path):
    runtime, events = _runtime(tmp_path)

    runtime.handle_rpc({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "unknown.audit-test", "arguments": {}},
    }, transport="gateway", audit_request_id="gateway-request-9")

    assert [event["type"] for event in events] == ["mcp_tool_call_start", "mcp_tool_call"]
    for event in events:
        assert event["transport"] == "gateway"
        assert event["request_id"] == "gateway-request-9"


def test_an_audit_sink_that_raises_does_not_break_the_call(tmp_path):
    def boom(_event):
        raise RuntimeError("disk full")

    ctx = _ctx(tmp_path, [])
    runtime = make_mcp_tool_runtime(McpToolContext(**{**ctx.__dict__, "audit": boom}))

    result = runtime.call_tool("exec.echo", {"text": "hello"})

    assert result == _text("hello")


def test_arguments_that_cannot_be_copied_do_not_break_the_call(tmp_path, monkeypatch):
    runtime, events = _runtime(tmp_path)

    def boom(_args):
        raise RecursionError("too deep")

    monkeypatch.setattr("arena.mcp.call_audit.sanitize_tool_arguments", boom)
    result = runtime.call_tool("exec.echo", {"text": "hello"})

    assert result == _text("hello")
    assert [event["type"] for event in events] == ["mcp_tool_call"]


@pytest.mark.parametrize(("arguments", "recorded"), [
    (None, {}),
    (["PRIVATE"], "<omitted:list>"),
    ("PRIVATE", "<omitted:str>"),
    (7, "<omitted:int>"),
])
def test_arguments_that_are_not_an_object_are_named_and_not_copied(tmp_path, arguments, recorded):
    runtime, events = _runtime(tmp_path)

    runtime.call_tool("unknown.audit-test", arguments)

    assert _started(events)[0]["arguments"] == recorded
    assert "PRIVATE" not in repr(events)


def test_the_start_record_carries_the_bounded_copy_of_the_arguments(tmp_path):
    runtime, events = _runtime(tmp_path)
    sensitive = "literal-token-for-audit-test"

    runtime.call_tool("unknown.audit-test", {
        "auth": {"value": sensitive},
        "headers": {"X-Api-Key": sensitive, "Cookie": sensitive},
        "files": [{"content": "large private file"}],
    })

    start = _started(events)[0]
    assert start["transport"] == "internal"
    assert sensitive not in repr(events)
    assert start["arguments"]["files"][0]["content"].startswith("<omitted:")
    assert start["arguments"]["headers"]["Cookie"] == "<redacted>"


def test_nested_calls_inherit_the_transport_and_the_request_id(tmp_path, monkeypatch):
    runtime, events = _runtime(tmp_path)

    def nested_dispatch(name, _args, *, ctx):
        if name == "outer.audit-test":
            return ctx.call_tool("inner.audit-test", {})
        if name == "inner.audit-test":
            return _text("ok")
        return None

    monkeypatch.setattr(mcp_tools, "handle_custom_tool", nested_dispatch)
    runtime.call_tool("outer.audit-test", {}, transport="extension", request_id="extension-call-1")

    assert [(event["type"], event["tool"]) for event in events] == [
        ("mcp_tool_call_start", "outer.audit-test"),
        ("mcp_tool_call_start", "inner.audit-test"),
        ("mcp_tool_call", "inner.audit-test"),
        ("mcp_tool_call", "outer.audit-test"),
    ]
    for event in events:
        assert event["transport"] == "extension"
        assert event["request_id"] == "extension-call-1"


def test_the_exit_code_of_exec_decides_and_its_output_is_not_recorded():
    failed = tool_call_outcome("exec.exec", _text('{"exit": 7, "stdout": "PRIVATE-OUT", "stderr": "PRIVATE-ERR"}'))
    timed_out = tool_call_outcome("exec.exec", _text('{"exit": null, "stdout": "", "stderr": "", "timed_out": true}'))
    clean = tool_call_outcome("exec.exec", _text('{"exit": 0, "stdout": "hi", "stderr": ""}'))

    assert failed == {"ok": False, "exit_code": 7}
    assert timed_out == {"ok": False, "exit_code": None, "timed_out": True}
    assert clean == {"ok": True, "exit_code": 0}


def test_a_command_without_an_exit_code_has_not_succeeded():
    # Elsewhere a missing exit code says nothing; a process that reports none did not end by itself.
    killed = _text('{"exit": null, "stdout": "", "stderr": ""}')
    assert tool_call_outcome("exec.exec", killed) == {"ok": False, "exit_code": None}
    assert tool_call_outcome("exec.exec", _text('{"stdout": "", "stderr": ""}')) == {"ok": False, "exit_code": None}


def test_a_failed_command_leaves_its_exit_code_and_none_of_its_output(tmp_path, monkeypatch):
    runtime, events = _runtime(tmp_path)
    answer = json.dumps({"exit": 1, "stdout": "PRIVATE_DIARY_LINE my pin is 4471\n", "stderr": "PRIVATE-ERR"})

    def handler(name, _args, **_kw):
        return _text(answer) if name == "exec.exec" else None

    monkeypatch.setattr(mcp_tools, "handle_exec_tool", handler)

    result = runtime.call_tool("exec.exec", {"cmd": "cat diary.txt; exit 1"})

    done = _done(events)[0]
    assert result == _text(answer)
    assert done["ok"] is False
    assert done["exit_code"] == 1
    assert "error" not in done
    assert "PRIVATE" not in repr(events)


FOREIGN_TEXT_TOOLS = [
    "fs.read", "fs.diff", "exec.echo", "git.status", "git.diff", "git.log",
    "browser.read", "browser.search", "subagent.spawn", "subagent.list",
]


@pytest.mark.parametrize("tool", FOREIGN_TEXT_TOOLS)
@pytest.mark.parametrize("text", [
    '{"ok": false, "error": "this is a document, not an answer"}',
    '{"exit": 1, "stdout": "", "stderr": ""}',
    '{"exit": null, "stdout": "", "stderr": "", "timed_out": true}',
])
def test_text_that_a_tool_did_not_write_is_data_and_not_a_verdict(tool, text):
    assert tool_call_outcome(tool, _text(text)) == {"ok": True}


def test_the_tools_that_hand_back_foreign_text_are_tools_of_the_catalogue():
    # A name that is misspelt here protects nothing, and nothing else would say so.
    assert set(FOREIGN_TEXT_TOOLS) <= {tool["name"] for tool in mcp_tools.MCP_TOOLS}


@pytest.mark.parametrize(("text", "outcome"), [
    ('{"ok": false, "exit_code": 1, "stdout": "PRIVATE-OUT", "stderr": "PRIVATE-ERR", "error": "PRIVATE"}',
        {"ok": False, "exit_code": 1}),
    ('{"ok": false, "error": "PRIVATE no such server"}', {"ok": False}),
    # net.http answers a refused URL like this: its error result, serialised as the text of a plain result.
    ('{"isError": true, "content": [{"type": "text", "text": "ERROR: URL rejected: PRIVATE"}]}', {"ok": False}),
    ('{"isError": "true"}', {"ok": True}),
    ('{"ok": true, "exit_code": 0, "stdout": "PRIVATE-OUT"}', {"ok": True, "exit_code": 0}),
    ('{"ok": true, "status": 200}', {"ok": True}),
    ('{"exit": 4, "stdout": ""}', {"ok": False, "exit_code": 4}),
    ('{"ok": true, "timed_out": true}', {"ok": False, "timed_out": True}),
    # Only the JSON `false` is a refusal, and only an integer is an exit code.
    ('{"ok": "false", "exit": true, "timed_out": "yes"}', {"ok": True}),
    ('{"ok": null}', {"ok": True}),
    ('[{"ok": false}]', {"ok": True}),
    ('ok: false', {"ok": True}),
    ('', {"ok": True}),
])
def test_the_answer_a_tool_wrote_itself_says_how_the_call_went(text, outcome):
    assert tool_call_outcome("code.run", _text(text)) == outcome


def test_an_answer_nested_deeper_than_the_parser_goes_is_not_read():
    assert tool_call_outcome("code.run", _text("[" * 200_000)) == {"ok": True}


def test_a_tool_that_reports_its_own_failure_is_audited_as_failed_without_its_output(tmp_path, monkeypatch):
    runtime, events = _runtime(tmp_path)
    answer = json.dumps({"ok": False, "exit_code": 2, "stdout": "PRIVATE-OUT", "stderr": "PRIVATE-ERR"})
    monkeypatch.setattr(
        mcp_tools, "handle_code_tool", lambda name, _args, **_kw: _text(answer) if name == "code.run" else None
    )

    runtime.call_tool("code.run", {"code": "raise SystemExit(2)"})

    done = _done(events)[0]
    assert (done["ok"], done["exit_code"]) == (False, 2)
    assert "error" not in done
    assert "PRIVATE" not in repr(events)


def _wrapping_dispatch(inner_tool: str, inner_text: str, hand_back):
    def dispatch(name, _args, *, ctx):
        if name == "custom.wrapper":
            return hand_back(ctx.call_tool(inner_tool, {}))
        return None

    def inner(name, _args, **_kw):
        return _text(inner_text) if name == inner_tool else None

    return dispatch, inner


def test_a_tool_that_hands_back_the_result_of_a_nested_call_has_the_outcome_of_that_call(tmp_path, monkeypatch):
    # A custom tool that wraps `fs.read` returns the file under its own name: still a file, still a successful read.
    runtime, events = _runtime(tmp_path)
    dispatch, inner = _wrapping_dispatch("fs.read", '{"ok": false, "error": "a document"}', lambda result: result)
    monkeypatch.setattr(mcp_tools, "handle_custom_tool", dispatch)
    monkeypatch.setattr(mcp_tools, "handle_fs_tool", inner)

    runtime.call_tool("custom.wrapper", {})

    assert [(event["tool"], event["ok"]) for event in _done(events)] == [("fs.read", True), ("custom.wrapper", True)]


def test_a_failure_of_the_nested_call_is_the_failure_of_the_tool_that_hands_it_back(tmp_path, monkeypatch):
    runtime, events = _runtime(tmp_path)
    dispatch, inner = _wrapping_dispatch("exec.exec", '{"exit": 3, "stdout": "", "stderr": ""}', lambda result: result)
    monkeypatch.setattr(mcp_tools, "handle_custom_tool", dispatch)
    monkeypatch.setattr(mcp_tools, "handle_exec_tool", inner)

    runtime.call_tool("custom.wrapper", {})

    assert [(event["tool"], event["ok"], event["exit_code"]) for event in _done(events)] == [
        ("exec.exec", False, 3), ("custom.wrapper", False, 3),
    ]


def test_a_tool_that_answers_with_its_own_text_is_judged_by_that_text(tmp_path, monkeypatch):
    # Equal text is not enough: the outcome of the nested call belongs to the object it returned, not to a copy.
    runtime, events = _runtime(tmp_path)

    def copy(result):
        return {"content": list(result["content"])}

    dispatch, inner = _wrapping_dispatch("fs.read", '{"ok": false}', copy)
    monkeypatch.setattr(mcp_tools, "handle_custom_tool", dispatch)
    monkeypatch.setattr(mcp_tools, "handle_fs_tool", inner)

    runtime.call_tool("custom.wrapper", {})

    assert [(event["tool"], event["ok"]) for event in _done(events)] == [("fs.read", True), ("custom.wrapper", False)]


def test_a_document_that_looks_like_an_error_is_a_successful_read(tmp_path):
    runtime, events = _runtime(tmp_path)
    document = tmp_path / "doc.json"
    document.write_text('{"ok": false, "error": "PRIVATE this is a document, not an answer"}', encoding="utf-8")

    result = runtime.call_tool("fs.read", {"path": str(document)})

    done = _done(events)[0]
    assert "PRIVATE" in result["content"][0]["text"]
    assert done["ok"] is True
    assert "error" not in done
    assert "PRIVATE" not in repr(events)


def test_a_refusal_is_recorded_with_the_message_of_the_bridge(tmp_path):
    runtime, events = _runtime(tmp_path)
    secret = secrets.token_urlsafe(32)
    register_literal_secret(secret, kind="test-secret")

    runtime.call_tool("no.such-" + secret + "-" + "n" * 2000, {})

    done = _done(events)[0]
    assert done["ok"] is False
    assert done["error"].startswith("Unknown tool: no.such-<redacted")
    # The message is cut at 500 characters, and says so and by how much.
    kept, marker, cut = done["error"].partition("...<truncated ")
    assert (len(kept), marker) == (500, "...<truncated ")
    assert 1500 < int(cut.removesuffix(">")) < 1600
    assert secret not in repr(events)
    # The name of the tool is the caller's text as well, and is cut in the same way.
    kept, marker, cut = done["tool"].partition("...<truncated ")
    assert (len(kept), marker) == (256, "...<truncated ")
    assert 1700 < int(cut.removesuffix(">")) < 1800


def test_a_result_that_is_not_a_result_is_a_failure():
    assert tool_call_outcome("fs.read", None) == {"ok": False}
    assert tool_call_outcome("fs.read", {"isError": True}) == {"ok": False}
    assert tool_call_outcome("exec.exec", _text("not json")) == {"ok": True}
    odd = tool_call_outcome("exec.exec", _text('{"exit": "0", "stdout": "", "stderr": ""}'))
    assert odd == {"ok": False, "exit_code": None}


def test_a_call_refused_by_the_kill_switch_is_audited(tmp_path, monkeypatch):
    runtime, events = _runtime(tmp_path)
    monkeypatch.setattr(mcp_tools, "_agent_halt_block_for_tool", lambda _name: {"ok": False, "error": "agent halted"})

    result = runtime.call_tool("exec.exec", {"cmd": "rm -rf build"}, transport="mcp", request_id=8)

    done = _done(events)[0]
    assert result["isError"] is True
    assert done["ok"] is False
    assert "agent halted" in done["error"]
    assert done["cmd"] == "rm -rf build"


def test_a_handler_that_raises_is_audited(tmp_path, monkeypatch):
    runtime, events = _runtime(tmp_path)

    def handler(_name, _args, *, ctx):
        del ctx
        raise RuntimeError("handler broke PRIVATE")

    monkeypatch.setattr(mcp_tools, "handle_custom_tool", handler)
    result = runtime.call_tool("any.audit-test", {})

    # The caller is told what broke. The record names the exception and leaves its message out: a message
    # can quote an argument or a file.
    assert result["content"][0]["text"] == "ERROR: RuntimeError: handler broke PRIVATE"
    assert _done(events)[0]["ok"] is False
    assert _done(events)[0]["error"] == "ERROR: RuntimeError"
    assert "PRIVATE" not in repr(events)


def test_the_text_of_an_error_that_a_handler_returned_is_not_recorded(tmp_path, monkeypatch):
    # `git.commit` answers a rejected commit like this, with what the hook printed.
    runtime, events = _runtime(tmp_path)
    answer = {"isError": True, "content": [{"type": "text", "text": "ERROR: git commit failed: PRIVATE hook output"}]}
    monkeypatch.setattr(mcp_tools, "handle_custom_tool", lambda _name, _args, **_kw: answer)

    result = runtime.call_tool("any.audit-test", {})

    assert result is answer
    assert _done(events)[0]["ok"] is False
    assert "error" not in _done(events)[0]
    assert "PRIVATE" not in repr(events)


def test_the_message_of_a_refusal_is_recorded_only_when_the_dispatcher_gives_it():
    refused = {"isError": True, "content": [{"type": "text", "text": "PRIVATE"}]}

    assert tool_call_outcome("git.commit", refused) == {"ok": False}
    assert tool_call_outcome("git.commit", refused, "Unknown tool: x") == {"ok": False, "error": "Unknown tool: x"}
    # A refusal belongs to an error result; it does not turn a result that is not one into a failure.
    assert tool_call_outcome("exec.echo", _text("hello"), "Unknown tool: x") == {"ok": True}


def test_the_lifted_fields_are_redacted_and_bounded(tmp_path):
    runtime, events = _runtime(tmp_path)
    secret = secrets.token_urlsafe(24)
    register_literal_secret(secret, kind="test-secret")

    runtime.call_tool("unknown.ledger-test", {"cmd": f"echo {secret}", "cwd": "d" * 5000})

    assert secret not in repr(events)
    for event in events:
        assert event["cmd"].startswith("echo <redacted")
        assert event["cwd"].endswith("...<truncated 3000>")
        assert len(event["cwd"]) == 2019


def test_long_commands_that_differ_at_the_end_keep_different_fingerprints(tmp_path):
    runtime, events = _runtime(tmp_path)
    head = "echo " + "x" * 5000

    runtime.call_tool("unknown.ledger-test", {"cmd": head + "1"})
    runtime.call_tool("unknown.ledger-test", {"command": head + "2"})

    # What the sink makes of them: the length and the hash are those of the command, the text is cut.
    first, second = (sanitize_audit_event(event) for event in _started(events))
    assert (first["cmd_len"], second["cmd_len"]) == (5006, 5006)
    assert first["cmd_sha256"] != second["cmd_sha256"]
    assert (first["cmd_truncated"], second["cmd_truncated"]) == (True, True)
    assert len(first["cmd"]) < 4200
    assert [event["cmd_sha256"] for event in map(sanitize_audit_event, _done(events))] == [
        first["cmd_sha256"], second["cmd_sha256"],
    ]


def test_text_that_utf8_cannot_encode_does_not_lose_the_record(tmp_path):
    runtime, events = _runtime(tmp_path)
    lone = "\ud83d"

    runtime.call_tool("unknown.ledger-test", {"encoding": lone, lone: "key", "cmd": "echo " + lone})

    log = tmp_path / "audit.jsonl"
    for event in events:
        write_audit_event(event, audit_path=log, app_dir=tmp_path, utc_now_fn=lambda: "2026-01-01T00:00:00+00:00")
    written = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [event["type"] for event in written] == ["mcp_tool_call_start", "mcp_tool_call"]
    assert written[0]["arguments"] == {"encoding": lone, lone: "key", "cmd": "echo " + lone}
    assert written[1]["cmd"] == "echo " + lone


@pytest.mark.parametrize("name", ["custom.diary", " custom.diary "])
def test_the_arguments_of_a_custom_tool_are_recorded_by_name_only(tmp_path, name):
    # A custom tool names its own inputs: `note` may be the `content` of the `fs.write` it wraps.
    runtime, events = _runtime(tmp_path)
    args = {"note": "PRIVATE diary entry", "path": "diary.txt", "cmd": "echo 1", "cookie": "sid=1", "n": 5}

    runtime.call_tool(name, args)

    assert events[0]["arguments"] == {
        "note": "<omitted:19 chars>", "path": "<omitted:9 chars>", "cmd": "<omitted:6 chars>",
        "cookie": "<redacted>", "n": "<omitted:payload>",
    }
    for event in events:
        assert event["arg_keys"] == ["cmd", "cookie", "n", "note", "path"]
        assert "PRIVATE" not in json.dumps(event)
        assert not {"cmd", "path", "cwd"} & set(event)


def test_a_custom_tool_with_more_arguments_than_the_budget_is_cut_with_a_mark(tmp_path):
    runtime, events = _runtime(tmp_path)

    runtime.call_tool("custom.wide", {"<omitted>": "an argument", **{f"k{index}": "v" for index in range(300)}})

    recorded = events[0]["arguments"]
    assert len(recorded) == 257
    assert recorded["<omitted>"] == "<omitted:11 chars>"
    assert recorded["k254"] == "<omitted:1 chars>"
    assert recorded["<omitted>#256"] == "<omitted:node limit>"


def test_the_tools_that_manage_custom_tools_keep_their_arguments(tmp_path):
    runtime, events = _runtime(tmp_path)

    runtime.call_tool("custom.remove", {"name": "diary"})

    assert events[0]["arguments"] == {"name": "diary"}


def test_a_request_id_that_json_cannot_spell_is_named_as_text(tmp_path):
    runtime, events = _runtime(tmp_path)

    runtime.call_tool("unknown.ledger-test", {}, transport="mcp", request_id=json.loads("1e400"))

    assert [event["request_id"] for event in events] == ["<float:inf>", "<float:inf>"]
    json.dumps(events, allow_nan=False)


def test_text_that_utf8_cannot_encode_still_reaches_a_webhook(monkeypatch):
    sent = []
    monkeypatch.setattr(webhooks, "_send_one", lambda url, payload: sent.append(payload))
    said = []

    webhooks.fire_webhooks(
        {"type": "mcp_tool_call_start", "cmd": "echo \ud83d", "name": "Иван"},
        load_fn=lambda: {"urls": ["http://webhook-764.invalid/hook"]},
        log_debug=lambda *message: said.append(message),
    )

    assert not said
    assert [json.loads(payload) for payload in sent] == [
        {"type": "mcp_tool_call_start", "cmd": "echo \ud83d", "name": "Иван"},
    ]
    assert b"\\ud83d" in sent[0]
    assert "Иван".encode() in sent[0]


def test_the_audit_context_is_reset_when_a_handler_raises_a_base_exception(tmp_path, monkeypatch):
    runtime, events = _runtime(tmp_path)

    def boom(name, _args, *, ctx):
        del ctx
        if name == "outer.ledger-test":
            raise KeyboardInterrupt

    monkeypatch.setattr(mcp_tools, "handle_custom_tool", boom)
    with pytest.raises(KeyboardInterrupt):
        runtime.call_tool("outer.ledger-test", {}, transport="extension", request_id="ext-7")

    runtime.call_tool("unknown.ledger-test", {})

    assert events[-1]["transport"] == "internal"
    assert events[-1]["request_id"] is None


def test_the_digest_counts_a_call_once(tmp_path):
    moment = datetime.datetime.now(datetime.timezone.utc)
    now = moment.isoformat()
    lines = [
        {"ts": (moment - datetime.timedelta(hours=2)).isoformat(), "type": "exec_start", "cmd": "true"},
        {"ts": now, "type": "mcp_tool_call_start", "call_id": "aaaaaaaaaaaaaaaa", "tool": "exec.exec"},
        {"ts": now, "type": "mcp_tool_call", "call_id": "aaaaaaaaaaaaaaaa", "tool": "exec.exec", "ok": True},
        {"ts": now, "type": "mcp_tool_call_start", "call_id": "bbbbbbbbbbbbbbbb", "tool": "exec.exec"},
        {"ts": now, "type": "exec_start", "cmd": "true"},
        {"ts": now, "type": "exec_done", "cmd": "true"},
    ]
    path = tmp_path / "audit.jsonl"
    # Lines that are not events (a torn write, a blank line, JSON that is not an object, brackets nested
    # deeper than the parser goes) are passed over.
    not_events = '{"ts": "' + now + '", "type": "exec_st\n\n[]\nnull\n' + "[" * 200_000 + "\n"
    # An event whose timestamp is not text has no place in the window, and does not break the summary.
    not_events += '{"ts": 1765440000, "type": "exec_start"}\n{"ts": null, "type": "exec_start"}\n'
    not_events += '{"ts": "", "type": "exec_start"}\n{"type": "exec_start"}\n'
    text = "".join(json.dumps(line) + "\n" for line in lines) + not_events
    path.write_text(text, encoding="utf-8")

    result = digest(path, minutes=60)

    # Two tool calls (one of them never completed) and the two records REST has always written; the event
    # of two hours ago is outside the window.
    assert result["total"] == 4
    # The torn line, `[]`, `null`, the brackets and the four events without a time (a number, `null`, an empty
    # text, none at all); the blank line is not one.
    assert result["skipped_lines"] == 8
    assert result["by_category"]["execute"] == 2
