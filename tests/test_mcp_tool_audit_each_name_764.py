"""Every name, limit and text of the audit copy of a tool call, one by one (#764)."""
# `mutmut` on `arena/mcp/call_audit.py` left 51 changes of the file that no test noticed: a name taken out of
# the list of content keys, the duration computed with the wrong sign, a limit moved by one. Each test here
# fails for at least one of them.
from __future__ import annotations

import dataclasses
import logging

import pytest

from arena.mcp import call_audit
from arena.mcp.call_audit import (
    ToolCallAudit,
    ToolCallAuditContext,
    bounded_argument_keys,
    sanitize_tool_arguments,
    tool_call_outcome,
)

_TEXT_RESULT = {"content": [{"type": "text", "text": "done"}]}


def _records_of(name, args, result=None):
    events: list[dict] = []
    call = ToolCallAudit(ToolCallAuditContext(events.append, "test", 7), name, args)
    call.finish(_TEXT_RESULT if result is None else result)
    return events


# The names are written out here and not read from the module: a name that leaves its list must fail a test.
@pytest.mark.parametrize("key", [
    "content", "data", "base64", "image", "stdin", "body", "bytes",
    "filedata", "attachment", "script", "source", "patch", "text", "code",
    "newcontent", "oldcontent", "newtext", "oldtext", "json", "yaml", "stdout", "stderr", "result",
])
def test_every_name_of_content_has_its_value_left_out(key):
    assert sanitize_tool_arguments({key: "PRIVATE"}) == {key: "<omitted:7 chars>"}


@pytest.mark.parametrize("marker", [
    "cookie", "auth", "token", "secret", "password", "apikey", "credential",
    "passwd", "pwd", "jwt", "accesskey", "sshkey", "signingkey", "encryptionkey", "passcode", "bearer",
])
def test_every_marker_of_a_credential_redacts_without_the_shared_list(marker, monkeypatch):
    # The shared list of `redact.py` has some of these names too. This list must not depend on it.
    monkeypatch.setattr(call_audit, "is_sensitive_key", lambda key: False)

    assert sanitize_tool_arguments({f"my_{marker}_2": "PRIVATE"}) == {f"my_{marker}_2": "<redacted>"}


def test_a_token_under_the_name_bearer_is_not_recorded():
    assert sanitize_tool_arguments({"bearer": "PRIVATE", "Bearer": "PRIVATE"}) == {
        "bearer": "<redacted>", "Bearer": "<redacted>",
    }


def test_bytes_and_values_json_cannot_hold_are_named_and_not_copied():
    sanitized = sanitize_tool_arguments({"content": b"abc", "blob": bytearray(b"abcd"), "when": {1, 2}})

    assert sanitized == {"content": "<omitted:3 bytes>", "blob": "<omitted:4 bytes>", "when": "<omitted:set>"}


def test_a_string_of_exactly_the_limit_is_kept_whole():
    limit = 2000
    assert sanitize_tool_arguments({"note": "a" * limit}) == {"note": "a" * limit}
    assert sanitize_tool_arguments({"note": "a" * (limit + 1)}) == {"note": "a" * limit + "...<truncated 1>"}


def test_a_flag_is_judged_by_its_whole_name():
    # `--Xpass` is not `--pass`: only the dashes in front of a flag are not part of its name.
    assert sanitize_tool_arguments({"argv": ["--Xpass", "kept", "--pass", "PRIVATE"]}) == {
        "argv": ["--Xpass", "kept", "--pass", "<redacted>"],
    }


def test_lists_inside_lists_are_cut_at_the_same_depth_as_objects():
    value: list = ["bottom"]
    for _ in range(12):
        value = [value]

    sanitized = sanitize_tool_arguments({"rows": value})

    depth = 0
    inner = sanitized["rows"]
    while isinstance(inner, list):
        depth += 1
        inner = inner[0]
    # `rows` is at depth 1; seven lists are copied below it and the eighth is not.
    assert (depth, inner) == (7, "<omitted:depth limit>")


@pytest.mark.parametrize("extra", [1, 3])
def test_the_list_of_argument_names_ends_with_one_mark_at_the_limit(extra):
    limit = 256
    names = bounded_argument_keys({f"k{index:04d}": index for index in range(limit + extra)})

    assert len(names) == limit + 1
    assert names.count("<omitted:node limit>") == 1
    assert bounded_argument_keys({f"k{index:04d}": index for index in range(limit)}).count("<omitted:node limit>") == 0


@pytest.mark.parametrize("value", [5, "", ["ls"], None])
def test_a_command_that_is_not_a_text_is_not_lifted_next_to_the_event(value):
    start, completion = _records_of("exec.exec", {"cmd": value, "cwd": "/srv/project"})

    assert "cmd" not in start
    assert (start["type"], start["cwd"], start["arg_keys"]) == ("mcp_tool_call_start", "/srv/project", ["cmd", "cwd"])
    assert completion["type"] == "mcp_tool_call"


def test_an_answer_with_no_content_has_the_outcome_of_an_answer_without_text():
    assert tool_call_outcome("code.run", {"content": []}) == tool_call_outcome("code.run", {"content": None})
    assert tool_call_outcome("code.run", {"content": []}) == tool_call_outcome("code.run", {})


def test_the_duration_is_the_time_between_the_two_records_in_milliseconds(monkeypatch):
    clock = iter([100.0, 101.5])
    monkeypatch.setattr(call_audit.time, "monotonic", lambda: next(clock))

    _start, completion = _records_of("exec.echo", {"text": "hello"})

    assert completion["duration_ms"] == 1500


def test_the_context_of_a_call_cannot_be_changed_and_has_no_enclosing_call_by_default():
    context = ToolCallAuditContext([].append, "test", 7)

    assert context.parent is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        context.transport = "other"  # type: ignore[misc]


def test_a_sink_that_fails_costs_the_record_and_is_said_once_per_record(caplog):
    def broken_sink(event):
        raise RuntimeError("disk full")

    # Both records inside the capture: with `--log-level=DEBUG` the message of the start record is captured
    # wherever the call is made.
    with caplog.at_level(logging.DEBUG, logger=call_audit.logger.name):
        ToolCallAudit(ToolCallAuditContext(broken_sink, "test", 7), "exec.echo", {"text": "hello"}).finish(_TEXT_RESULT)

    assert [record.getMessage() for record in caplog.records] == ["MCP tool audit failed (RuntimeError)"] * 2


def test_a_call_whose_records_could_not_be_started_says_so_once_and_nothing_else(monkeypatch, caplog):
    def no_random_source(_size):
        raise OSError("the system has no random source")

    monkeypatch.setattr(call_audit.secrets, "token_hex", no_random_source)
    events: list[dict] = []
    with caplog.at_level(logging.DEBUG, logger=call_audit.logger.name):
        ToolCallAudit(ToolCallAuditContext(events.append, "test", 7), "exec.echo", {}).finish(_TEXT_RESULT)

    assert events == []
    assert [record.levelname for record in caplog.records] == ["WARNING"]
