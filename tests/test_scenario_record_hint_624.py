"""#624: a flight record for a scenario that was never saved says what to call first."""
from __future__ import annotations

import json

import pytest

from arena.mcp.tool_scenarios import SMALLEST_SCENARIO_SOURCE, _text_err, handle_scenario_tool

FLIGHT_RECORD_TOOLS = ("scenario.record", "scenario.records", "scenario.flight_report")
OTHER_TOOLS_THAT_TAKE_A_NAME = ("scenario.get", "scenario.preview")


def _call(tool: str, arguments: dict) -> dict:
    return json.loads(handle_scenario_tool(tool, arguments, ctx=object())["content"][0]["text"])


@pytest.fixture(name="home")
def _home(tmp_path, monkeypatch):
    """A bridge home with no scenario in it."""
    monkeypatch.setenv("ARENA_AGENT_HOME", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize("tool", FLIGHT_RECORD_TOOLS)
def test_a_flight_record_tool_says_what_to_call_first(home, tool):
    out = _call(tool, {"name": "minecraft-session-1"})
    assert out["ok"] is False
    assert out["status"] == 404
    assert out["error"] == "scenario not found: minecraft-session-1"
    assert "scenario.save" in out["hint"]
    assert SMALLEST_SCENARIO_SOURCE in out["hint"]


def test_following_the_hint_makes_the_record(home):
    refused = _call("scenario.record", {"name": "minecraft-session-1", "title": "Session 1"})
    assert refused["ok"] is False

    saved = _call("scenario.save", {"name": "minecraft-session-1", "source": SMALLEST_SCENARIO_SOURCE})
    assert saved["ok"] is True, saved

    made = _call("scenario.record", {"name": "minecraft-session-1", "title": "Session 1", "worked": ["attach"]})
    assert made["ok"] is True, made
    assert made["record"]["title"] == "Session 1"
    assert made["record"]["worked"] == ["attach"]
    assert "hint" not in made

    listed = _call("scenario.records", {"name": "minecraft-session-1"})
    assert listed["count"] == 1


@pytest.mark.parametrize("tool", OTHER_TOOLS_THAT_TAKE_A_NAME)
def test_other_tools_keep_their_answer(home, tool):
    out = _call(tool, {"name": "minecraft-session-1"})
    assert out == {"ok": False, "error": "scenario not found: minecraft-session-1", "status": 404}


def test_the_hint_is_these_words(home):
    """The hint is what an agent acts on, so its wording is pinned and not only its presence."""
    out = _call("scenario.record", {"name": "minecraft-session-1"})

    assert SMALLEST_SCENARIO_SOURCE == '{"steps": [{"return": "ad-hoc session"}]}'
    assert out["hint"] == (
        "A flight record belongs to a saved scenario. Save one under this name first: "
        "scenario.save with `name` and `source`; the smallest source is "
        '{"steps": [{"return": "ad-hoc session"}]}'
        ". scenario.list shows the names that are saved."
    )


@pytest.mark.parametrize("tool", FLIGHT_RECORD_TOOLS)
def test_a_refusal_that_is_not_about_a_missing_scenario_has_no_hint(home, tool):
    """Only "not found" carries the hint; a missing `name` answers as it did."""
    assert _call(tool, {}) == {"ok": False, "error": "`name` is required", "status": 400}


def test_an_error_is_written_as_the_caller_wrote_it(home):
    """A name that is not ASCII comes back readable, not as escapes."""
    text = handle_scenario_tool("scenario.record", {"name": "сессия-1"}, ctx=object())["content"][0]["text"]

    assert "сессия-1" in text
    assert json.loads(text)["status"] == 400


def test_an_error_with_no_status_named_is_a_500_without_a_hint():
    """The defaults of the helper every refusal of these tools goes through."""
    out = json.loads(_text_err("boom")["content"][0]["text"])

    assert out == {"ok": False, "error": "boom", "status": 500}
