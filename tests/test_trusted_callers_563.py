"""Paths whose conversions were settled for pyrefly 1.5 (#563): what each still does at its edge."""
# Four functions were touched where no test looked: the dispatch of the custom-tool management calls, the nesting
# count around a stored tool, the argv `run_mission` builds, and the id `resume_claimed` is asked for.
# `run_mission` is run for real against a stand-in `mission_manager.py` that reports its own argv.
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from arena.mcp import custom_tools as ct
from arena.relay import lifecycle, store
from arena.resources import missions_manage

REPORTER = "import json, sys, time\ntime.sleep({nap})\nprint(json.dumps(sys.argv[1:]))\n"


@pytest.fixture(name="home")
def _home(tmp_path, monkeypatch):
    """A profile with no custom tools."""
    monkeypatch.setenv("ARENA_AGENT_HOME", str(tmp_path))
    ct._reset_cache()
    yield tmp_path
    ct._reset_cache()


def _answer(response) -> dict:
    return json.loads(response["content"][0]["text"])


def _reader() -> dict:
    return {"name": "reader", "description": "reads", "input_schema": {"properties": {"path": {"type": "string"}}, "required": ["path"]},
            "call": {"tool": "fs.read", "args": {"path": "{path}"}}}


def _ctx(call_tool=None):
    return SimpleNamespace(call_tool=call_tool or (lambda name, args: {"ok": True, "name": name, "args": args}))


def test_create_list_and_remove_go_through_the_dispatcher(home):
    created = _answer(ct.handle_custom_tool("custom.create", _reader(), ctx=_ctx()))
    assert created["ok"] is True, created
    listed = _answer(ct.handle_custom_tool("custom.list", {}, ctx=_ctx()))
    assert (listed["count"], listed["tools"][0]["name"]) == (1, "custom.reader"), listed
    removed = _answer(ct.handle_custom_tool("custom.remove", {"name": "reader"}, ctx=_ctx()))
    assert removed["ok"] is True, removed
    assert _answer(ct.handle_custom_tool("custom.list", {}, ctx=_ctx()))["count"] == 0


def test_a_management_name_is_not_looked_up_as_a_stored_tool(home):
    """`custom.remove` of a tool that does not exist is an answer, not a fall through to the next handler."""
    response = ct.handle_custom_tool("custom.remove", {"name": "nobody"}, ctx=_ctx())
    assert response is not None
    assert _answer(response)["ok"] is False


def test_only_the_three_names_are_management(home):
    with pytest.raises(ValueError, match="not a management tool"):
        ct._manage("custom.reader", {})


@pytest.mark.parametrize("name", [5, None, ["custom.list"], {"a": 1}, 0.5])
def test_a_name_that_is_not_text_is_left_to_the_next_handler(home, name):
    """The tool name comes from the JSON-RPC body as it is; this is why the conversion stays."""
    assert ct.handle_custom_tool(name, {}, ctx=_ctx()) is None


def test_the_nesting_count_is_back_after_a_call(home):
    ct.handle_custom_tool("custom.create", _reader(), ctx=_ctx())
    seen = []
    ct.handle_custom_tool("custom.reader", {"path": "a"}, ctx=_ctx(lambda name, args: seen.append(ct._custom_depth.get())))
    assert (seen, ct._custom_depth.get()) == ([1], 0)


def test_the_nesting_count_is_back_after_a_call_that_raised(home):
    ct.handle_custom_tool("custom.create", _reader(), ctx=_ctx())

    def boom(name, args):
        raise RuntimeError("the wrapped tool failed")

    failing = _ctx(boom)
    with pytest.raises(RuntimeError):
        ct.handle_custom_tool("custom.reader", {"path": "a"}, ctx=failing)
    assert ct._custom_depth.get() == 0


@pytest.fixture(name="agent_root")
def _agent_root(tmp_path):
    """An agent home whose `mission_manager.py` prints the arguments it was started with."""
    def make(nap: float = 0.0) -> Path:
        (tmp_path / "scripts").mkdir(exist_ok=True)
        (tmp_path / "scripts" / "mission_manager.py").write_text(REPORTER.format(nap=nap), encoding="utf-8")
        return tmp_path
    return make


def _run(root: Path, **given) -> dict:
    return missions_manage.run_mission(root_agent=root, subprocess_kwargs=dict, **given)


def _argv(result: dict) -> list[str]:
    assert result["ok"] is True, result
    return json.loads(result["stdout"].strip().splitlines()[-1])


def test_run_mission_passes_the_step_and_the_timeout_it_was_given(agent_root):
    result = _run(agent_root(), mission_id="m1", step=3, timeout=45)
    assert _argv(result) == ["run", "m1", "--timeout", "45", "--step", "3"]
    assert (result["step"], result["mission_id"]) == (3, "m1")


def test_run_mission_without_a_step_names_none_and_zero_means_the_default_timeout(agent_root):
    assert _argv(_run(agent_root(), mission_id="m1", timeout=0)) == ["run", "m1", "--timeout", "180"]


def test_run_mission_waits_longer_than_the_timeout_it_hands_to_the_manager(agent_root):
    """The manager enforces the mission's own limit; the bridge gives it a minute more before giving up on it."""
    result = _run(agent_root(nap=2.5), mission_id="m1", timeout=1)
    assert _argv(result) == ["run", "m1", "--timeout", "1"]


def test_run_mission_reports_a_manager_that_failed_instead_of_raising(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "mission_manager.py").write_text("import sys\nprint('half done')\nsys.exit(3)\n", encoding="utf-8")
    result = _run(tmp_path, mission_id="m1")
    assert (result["ok"], result["exit_code"], "half done" in result["stdout"]) == (False, 3, True), result


@pytest.mark.parametrize("mission_id", ["", "   ", "\t\n"])
def test_run_mission_refuses_a_blank_id_before_starting_anything(tmp_path, mission_id):
    """No `scripts/mission_manager.py` exists here: a start would fail with exit code 2, not with this answer."""
    assert _run(tmp_path, mission_id=mission_id) == {"ok": False, "error": "missing mission_id", "status": 400}


def test_resume_takes_the_id_with_spaces_around_it(tmp_path):
    sent = store.send_message(tmp_path, "work")
    assert store.claim_next(tmp_path) is not None
    resumed = lifecycle.resume_claimed(tmp_path, f"  {sent.id}\n")
    assert resumed is not None
    assert resumed.id == sent.id


def test_resume_with_an_empty_id_takes_the_oldest_claimed_message(tmp_path):
    sent = store.send_message(tmp_path, "work")
    assert store.claim_next(tmp_path) is not None
    for blank in ("", "   "):
        resumed = lifecycle.resume_claimed(tmp_path, blank)
        assert resumed is not None
        assert resumed.id == sent.id
