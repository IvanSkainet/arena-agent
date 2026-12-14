"""Which events of the audit file `audit.digest` takes for recent ones (#764)."""
from __future__ import annotations

import datetime
import json
import sys

import pytest

from arena.mcp.tool_audit import handle_audit_tool
from arena.mcp.tools import MCP_TOOLS
from arena.observability.audit_enhanced import digest, export_audit
from arena.observability.audit_window import last_lines, window

_UTC = datetime.timezone.utc


def _digest_of(tmp_path, stamps):
    path = tmp_path / "audit.jsonl"
    events = [{"ts": stamp, "type": "exec_start", "cmd": "true"} for stamp in stamps]
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    return digest(path, minutes=60)


@pytest.mark.parametrize("stamp", ["not-a-time", "yesterday", "2026-13-45T00:00:00+00:00", "zz", "\ud83d"])
def test_a_timestamp_that_is_not_a_time_is_passed_over(tmp_path, stamp):
    # As text, `not-a-time` sorts after every ISO cutoff: compared as text, the event was a recent one.
    result = _digest_of(tmp_path, [stamp])

    assert (result["total"], result["skipped_lines"]) == (0, 1)


def _spellings(moment):
    """One moment written five ways: with three offsets, with `Z`, and with no offset (read as UTC)."""
    east = datetime.timezone(datetime.timedelta(hours=5))
    west = datetime.timezone(datetime.timedelta(hours=-5))
    return [
        moment.isoformat(),
        moment.astimezone(east).isoformat(),
        moment.astimezone(west).isoformat(),
        moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        moment.strftime("%Y-%m-%dT%H:%M:%S"),
    ]


def test_a_recent_time_is_recent_whatever_its_offset(tmp_path):
    # Written five hours west, the clock of ten minutes ago reads hours before the cutoff.
    ten_minutes_ago = datetime.datetime.now(_UTC) - datetime.timedelta(minutes=10)

    result = _digest_of(tmp_path, _spellings(ten_minutes_ago))

    assert (result["total"], result["skipped_lines"]) == (5, 0)


def test_an_old_time_is_old_whatever_its_offset(tmp_path):
    # Written five hours east, the clock of two hours ago reads hours after the cutoff.
    two_hours_ago = datetime.datetime.now(_UTC) - datetime.timedelta(hours=2)

    result = _digest_of(tmp_path, _spellings(two_hours_ago))

    assert (result["total"], result["skipped_lines"]) == (0, 0)


def test_the_window_begins_at_its_first_moment_and_a_call_that_began_before_it_is_counted():
    since = datetime.datetime(2026, 12, 12, 12, 0, tzinfo=datetime.timezone.utc)
    before = (since - datetime.timedelta(seconds=1)).isoformat()
    lines = [json.dumps(event) for event in (
        {"ts": before, "type": "mcp_tool_call_start", "call_id": "aaaaaaaaaaaaaaaa"},
        {"ts": since.isoformat(), "type": "exec_start"},
        {"ts": since.isoformat(), "type": "mcp_tool_call", "call_id": "aaaaaaaaaaaaaaaa"},
    )]

    events, passed_over = window([*lines, "", "torn {"], since)

    # The start record is older than the window, so it is not counted, and it does not hide the completion.
    assert [event["type"] for event in events] == ["exec_start", "mcp_tool_call"]
    assert passed_over == 1


def test_the_last_lines_are_read_from_the_end_and_a_file_that_is_not_there_has_none(tmp_path):
    path = tmp_path / "audit.jsonl"
    assert last_lines(path, 2) == []
    assert (digest(path, minutes=60)["total"], digest(path, minutes=60)["skipped_lines"]) == (0, 0)
    assert export_audit(path, lines=2)["events"] == []
    path.write_text("one\ntwo\nthree\n", encoding="utf-8")
    assert last_lines(path, 2) == ["two\n", "three\n"]


def _answer_of(tool, arguments):
    return json.loads(handle_audit_tool(tool, arguments)["content"][0]["text"])


@pytest.mark.parametrize("tool", ["audit.digest", "audit.export"])
def test_a_log_that_is_there_and_cannot_be_read_is_a_failure_and_not_an_empty_log(tmp_path, monkeypatch, tool):
    # A directory under the name of the log: it exists, and opening it fails on every system.
    monkeypatch.setenv("ARENA_AGENT_HOME", str(tmp_path))
    (tmp_path / "audit.jsonl").mkdir()

    with pytest.raises(OSError):
        last_lines(tmp_path / "audit.jsonl", 2)
    answer = _answer_of(tool, {})

    # Linux and macOS say IsADirectoryError, Windows says PermissionError.
    assert answer in (
        {"ok": False, "error": "the audit log cannot be read (IsADirectoryError)"},
        {"ok": False, "error": "the audit log cannot be read (PermissionError)"},
    )


def _can_be_read(path):
    try:
        path.read_bytes()
    except PermissionError:
        return False
    return True


@pytest.mark.parametrize("tool", ["audit.digest", "audit.export"])
def test_a_log_in_a_directory_that_may_not_be_entered_is_a_failure(tmp_path, monkeypatch, tool):
    # Python 3.14 answers "does it exist" with False here, where 3.13 raised: asking first made an empty log of it.
    closed = tmp_path / "closed"
    closed.mkdir()
    (closed / "audit.jsonl").write_text('{"ts": "2026-12-13T09:00:00+00:00", "type": "exec_start"}\n', encoding="utf-8")
    monkeypatch.setenv("ARENA_AGENT_HOME", str(closed))
    closed.chmod(0)
    try:
        open_to_this_account = _can_be_read(closed / "audit.jsonl")
        answer = _answer_of(tool, {})
    finally:
        closed.chmod(0o700)

    if open_to_this_account:
        pytest.skip("this account reads a file in a directory without permissions (root, Windows)")
    assert answer == {"ok": False, "error": "the audit log cannot be read (PermissionError)"}


def test_the_two_tools_say_the_same_of_a_log_whose_directory_is_a_file(tmp_path, monkeypatch):
    # Linux and macOS refuse to open it (NotADirectoryError); Windows says that it is not there.
    (tmp_path / "home").write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("ARENA_AGENT_HOME", str(tmp_path / "home"))

    summary, export = _answer_of("audit.digest", {}), _answer_of("audit.export", {})

    assert (summary["ok"], summary.get("error")) == (export["ok"], export.get("error"))
    assert summary.get("error") in {None, "the audit log cannot be read (NotADirectoryError)"}


@pytest.mark.parametrize("tool", ["audit.digest", "audit.export"])
def test_a_log_that_is_not_there_is_an_empty_log(tmp_path, monkeypatch, tool):
    monkeypatch.setenv("ARENA_AGENT_HOME", str(tmp_path))

    assert _answer_of(tool, {})["ok"] is True


def test_a_count_no_file_can_reach_reads_the_whole_file(tmp_path, monkeypatch):
    # `deque(maxlen=10**30)` raises OverflowError; before #764 that was caught together with everything else
    # and the answer was an empty log.
    monkeypatch.setenv("ARENA_AGENT_HOME", str(tmp_path))
    now = datetime.datetime.now(_UTC).isoformat()
    events = [{"ts": now, "type": "exec_start", "cmd": f"command {n}"} for n in range(3)]
    (tmp_path / "audit.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")

    assert len(last_lines(tmp_path / "audit.jsonl", 10**30)) == 3
    assert len(last_lines(tmp_path / "audit.jsonl", sys.maxsize + 1)) == 3
    assert _answer_of("audit.digest", {"limit": 10**30})["total"] == 3
    assert _answer_of("audit.export", {"lines": 10**30})["event_count"] == 3


def test_a_shell_command_run_through_mcp_is_a_high_risk_action_of_the_digest(tmp_path):
    # The four `exec.` tools of the catalogue: one of them runs a command, three do not.
    tools = sorted(tool["name"] for tool in MCP_TOOLS if tool["name"].startswith("exec."))
    assert tools == ["exec.echo", "exec.exec", "exec.ping", "exec.snapshot"]
    now = datetime.datetime.now(_UTC).isoformat()
    path = tmp_path / "audit.jsonl"
    records = [
        {"ts": now, "type": "mcp_tool_call", "call_id": f"{n:016x}", "tool": tool} for n, tool in enumerate(tools)
    ]
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    result = digest(path, minutes=60)

    assert [(entry["tool"], entry["risk"]) for entry in result["recent_high_risk"]] == [("exec.exec", "high")]
    assert result["by_risk"] == {"high": 1, "low": 3}


def test_the_export_holds_as_many_of_the_last_events_as_were_asked_for(tmp_path):
    now = datetime.datetime.now(_UTC).isoformat()
    path = tmp_path / "audit.jsonl"
    events = [{"ts": now, "type": "exec_start", "cmd": f"command {n}"} for n in range(5)]
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")

    assert [event["cmd"] for event in export_audit(path, lines=2)["events"]] == ["command 3", "command 4"]
    # Fewer than one line cannot be asked for: the export then holds the last event.
    assert [event["cmd"] for event in export_audit(path, lines=0)["events"]] == ["command 4"]
    assert export_audit(path, lines=9)["event_count"] == 5


def test_bytes_that_are_not_utf8_do_not_cost_the_lines_around_them(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_bytes(b'{"note": "\xff"}\n{"note": "after"}\n')

    assert last_lines(path, 5) == ['{"note": "\ufffd"}\n', '{"note": "after"}\n']


def test_a_call_is_one_event_and_every_line_that_holds_no_event_is_counted():
    since = datetime.datetime(2026, 12, 13, tzinfo=_UTC)
    stamp = "2026-12-13T00:00:01+00:00"
    lines = [
        json.dumps({"ts": stamp, "type": "mcp_tool_call_start", "call_id": "a1"}),
        "not json",
        json.dumps({"ts": stamp, "type": "mcp_tool_call", "call_id": "a1"}),
        json.dumps({"ts": stamp, "type": "mcp_tool_call_start", "call_id": "b2"}),
        "[1, 2]",
        "   ",
        json.dumps({"type": "exec_start"}),
    ]

    events, passed_over = window(lines, since)

    assert [(event["type"], event["call_id"]) for event in events] == [
        ("mcp_tool_call_start", "a1"), ("mcp_tool_call_start", "b2"),
    ]
    # Three lines hold text that is not an event with a time; the blank one is not counted.
    assert passed_over == 3
