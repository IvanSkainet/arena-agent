"""#737: the standalone MCP server ran `exec.exec` through `bash -lc` on every system, Windows too."""
from __future__ import annotations

import json
import sys
import types
from typing import Any

import pytest

from arena.exec import request_shape
from arena.mcp import standalone_tools, tool_exec, tool_utils

ONE_LINE = "cmd.exe would run the first line only, and this server has no script tool: send one command line per call"


def _on(monkeypatch: pytest.MonkeyPatch, system: str) -> None:
    """Make the two modules that choose a shell see `system`."""
    monkeypatch.setattr(tool_exec, "platform", types.SimpleNamespace(system=lambda: system))
    monkeypatch.setattr(tool_utils, "platform", types.SimpleNamespace(system=lambda: system))


def _never(*_a: Any, **_k: Any) -> Any:
    pytest.fail("the command reached a runner")


def _text(answer: dict[str, Any]) -> str:
    return answer["content"][0]["text"]


@pytest.fixture(name="jobs")
def _jobs(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[tuple[Any, ...]]]:
    """The two ways a Windows command is started, each noting what it was given; nothing is started."""
    seen: dict[str, list[tuple[Any, ...]]] = {"line": [], "argv": []}
    monkeypatch.setattr(tool_utils, "run_cmd_in_job", lambda *a: seen["line"].append(a) or (0, "from cmd.exe", ""))
    monkeypatch.setattr(tool_utils, "run_in_job", lambda *a: seen["argv"].append(a) or (0, "from an argv", ""))
    return seen


def test_on_windows_the_line_goes_to_cmd_exe_as_one_string_and_not_to_bash(
    monkeypatch: pytest.MonkeyPatch, jobs: dict[str, list[tuple[Any, ...]]],
) -> None:
    """With the server's own runner: the line reaches `cmd /d /s /c` with its quotes, as on the bridge (#700)."""
    _on(monkeypatch, "Windows")
    line = 'if exist "C:\\Program Files" (echo "a b") else (echo no)'

    answer = json.loads(_text(standalone_tools.call_tool("exec.exec", {"cmd": line, "timeout": 17})))

    assert jobs == {"line": [(line, 17, {})], "argv": []}
    assert (answer["exit"], answer["stdout"]) == (0, "from cmd.exe")


def test_on_windows_the_codec_the_caller_named_reaches_cmd_exe(
    monkeypatch: pytest.MonkeyPatch, jobs: dict[str, list[tuple[Any, ...]]],
) -> None:
    _on(monkeypatch, "Windows")

    standalone_tools.call_tool("exec.exec", {"cmd": "dir", "encoding": "cp1251"})

    assert jobs == {"line": [("dir", 60, {"encoding": "cp1251", "errors": "replace"})], "argv": []}


def test_on_windows_a_runner_that_has_no_cmd_exe_twin_is_given_cmd_c(monkeypatch: pytest.MonkeyPatch) -> None:
    """A runner that was not made by `make_run_sd` has no `cmd /d /s /c` twin; it is still not given `bash`."""
    calls: list[tuple[Any, ...]] = []
    _on(monkeypatch, "Windows")
    monkeypatch.setattr(standalone_tools, "run_sd", lambda argv, timeout=60: calls.append((argv, timeout)) or (0, "", ""))

    standalone_tools.call_tool("exec.exec", {"cmd": " dir /b ", "timeout": 5})

    assert calls == [(["cmd", "/c", "dir /b"], 5)]


@pytest.mark.parametrize("line", [
    "echo ok",
    "echo first\necho second",   # `bash` runs both lines: answered with both on master, and still
    "printf '%s' hello\\ ",      # the space at the end is an escaped one: not trimmed
    "  echo padded\n",
])
def test_elsewhere_bash_is_given_the_line_as_it_was_sent(monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    calls: list[tuple[Any, ...]] = []
    _on(monkeypatch, "Linux")
    monkeypatch.setattr(standalone_tools, "run_sd", lambda argv, timeout=60, **more: calls.append((argv, timeout, more)) or (0, "ok", ""))

    answer = json.loads(_text(standalone_tools.call_tool("exec.exec", {"cmd": line, "timeout": 9, "encoding": "utf-8"})))

    assert calls == [(["bash", "-lc", line], 9, {"encoding": "utf-8"})]
    assert answer["stdout"] == "ok"


@pytest.mark.parametrize("system", ["Windows", "Linux"])
@pytest.mark.parametrize(("args", "refusal"), [
    ({}, "ERROR: missing 'cmd' argument"),
    ({"cmd": ""}, "ERROR: missing 'cmd' argument"),
    ({"cmd": " \n "}, "ERROR: missing 'cmd' argument"),
    ({"cmd": None}, "ERROR: missing 'cmd' argument"),
    ({"cmd": "echo a\x00b"}, "ERROR: cmd is not a usable command (embedded NUL)"),
    ({"cmd": "echo \ud800"}, "ERROR: cmd is not a usable command (unpaired surrogate)"),
    ({"cmd": 5}, "ERROR: 'cmd' must be a string, not int"),
    ({"cmd": ["echo", "ok"]}, "ERROR: 'cmd' must be a string, not list"),
    ({"cmd": "echo ok", "encoding": "hex"}, "ERROR: 'encoding' cannot decode command output: hex"),
])
def test_a_line_that_cannot_be_run_is_refused_on_either_system_before_anything_starts(
    monkeypatch: pytest.MonkeyPatch, system: str, args: dict[str, Any], refusal: str,
) -> None:
    """On master these were `KeyError: 'cmd'`, `ValueError: embedded null byte`, `UnicodeEncodeError`, `TypeError`."""
    _on(monkeypatch, system)
    monkeypatch.setattr(standalone_tools, "run_sd", _never)
    monkeypatch.setattr(tool_utils, "run_cmd_in_job", _never)

    assert standalone_tools.call_tool("exec.exec", args) == {"isError": True, "content": [{"type": "text", "text": refusal}]}


@pytest.mark.parametrize("line", ["echo first\necho second", "echo first\r\necho second", "echo first\rdir"])
def test_on_windows_two_lines_are_refused_and_the_refusal_names_no_route_this_server_lacks(
    monkeypatch: pytest.MonkeyPatch, line: str,
) -> None:
    """`cmd.exe /c` runs the first line and drops the rest (#223); the bridge's refusal names `/v1/exec/script`, which is not here."""
    _on(monkeypatch, "Windows")
    monkeypatch.setattr(standalone_tools, "run_sd", _never)
    monkeypatch.setattr(tool_utils, "run_cmd_in_job", _never)

    answer = standalone_tools.call_tool("exec.exec", {"cmd": line})

    assert answer == {"isError": True, "content": [{"type": "text", "text": f"ERROR: cmd contains a newline; {ONE_LINE}"}]}
    assert "/v1/exec" not in _text(answer)


def test_the_bridge_still_names_its_script_route_for_a_newline() -> None:
    """The words of the refusal became a parameter; what the bridge says did not change."""
    said = "cmd contains a newline; use POST /v1/exec/script for multi-line scripts"
    assert request_shape.unusable_command("a\nb") == said
    assert request_shape.unusable_shell_command("a\nb", when_empty="none") == said
    assert request_shape.unusable_shell_command("a\rb", when_empty="none", newline="one line") == "cmd contains a newline; one line"
    assert request_shape.unusable_command("a\nb", newline=None) is None
    assert request_shape.unusable_shell_command("a\x00\nb", when_empty="none", newline=None) == "cmd is not a usable command (embedded NUL)"


@pytest.mark.skipif(sys.platform != "win32", reason="starts the real cmd.exe")
def test_real_cmd_exe_runs_what_bash_cannot() -> None:
    """The line of the issue: `if exist` is `cmd.exe`'s own, and the quotes arrive as they were sent."""
    answer = json.loads(_text(standalone_tools.call_tool("exec.exec", {"cmd": 'if exist "%SystemRoot%\\System32" echo "a b"'})))

    assert (answer["exit"], answer["stdout"].strip()) == (0, '"a b"')
