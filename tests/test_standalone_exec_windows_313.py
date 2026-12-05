"""Standalone MCP `exec.exec` must share command validation and OS routing (#313)."""
from __future__ import annotations

import json
import types
from typing import Any

import pytest

from arena.mcp import standalone_tools, tool_exec, tool_utils


def _answer(result: dict[str, Any]) -> dict[str, Any]:
    """Decode the JSON answer carried by the MCP text content."""
    return json.loads(result["content"][0]["text"])


def test_standalone_exec_uses_the_quote_preserving_windows_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows standalone calls must reach the shared `cmd /d /s /c` runner, not bash."""
    calls: list[tuple[str, int, dict[str, Any]]] = []

    def run_cmd(cmd: str, timeout: int, kwargs: dict[str, Any]) -> tuple[int, str, str]:
        calls.append((cmd, timeout, kwargs))
        return 0, "native Windows output", ""

    monkeypatch.setattr(tool_exec, "platform", types.SimpleNamespace(system=lambda: "Windows"))
    monkeypatch.setattr(tool_utils, "platform", types.SimpleNamespace(system=lambda: "Windows"))
    monkeypatch.setattr(tool_utils, "run_cmd_in_job", run_cmd)
    monkeypatch.setattr(
        tool_utils,
        "run_in_job",
        lambda *_args, **_kwargs: pytest.fail("standalone sent a shell argv instead of using the Windows command runner"),
    )

    cmd = 'powershell -NoProfile -Command "Write-Output (1 + 1)"'
    result = standalone_tools.call_tool("exec.exec", {"cmd": cmd, "timeout": 17})

    assert calls == [(cmd, 17, {})]
    assert _answer(result) == {
        "exit": 0,
        "stdout": "native Windows output",
        "stdout_truncated": False,
        "stdout_chars": len("native Windows output"),
        "stderr": "",
        "stderr_truncated": False,
        "stderr_chars": 0,
    }


def test_standalone_exec_keeps_the_posix_bash_route_and_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POSIX calls retain `bash -lc` and the caller's optional decoding codec."""
    calls: list[tuple[list[str], int, dict[str, Any]]] = []

    def run_sd(argv: list[str], timeout: int = 60, **kwargs: Any) -> tuple[int, str, str]:
        calls.append((argv, timeout, kwargs))
        return 0, "posix output", ""

    monkeypatch.setattr(tool_exec, "platform", types.SimpleNamespace(system=lambda: "Linux"))
    monkeypatch.setattr(standalone_tools, "run_sd", run_sd)

    cmd = 'printf "%s" "hello world"'
    result = standalone_tools.call_tool(
        "exec.exec", {"cmd": cmd, "timeout": 9, "encoding": "utf-8"}
    )

    assert calls == [(["bash", "-lc", cmd], 9, {"encoding": "utf-8"})]
    assert _answer(result)["stdout"] == "posix output"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({}, "missing 'cmd' argument"),
        ({"cmd": "echo first\necho second"}, "cmd contains a newline"),
        ({"cmd": "echo\x00bad"}, "embedded NUL"),
        ({"cmd": "echo\ud800"}, "unpaired surrogate"),
    ],
)
def test_standalone_exec_rejects_unusable_commands_before_starting(
    monkeypatch: pytest.MonkeyPatch,
    args: dict[str, Any],
    expected: str,
) -> None:
    """The standalone dispatcher applies the shared single-command guard before execution."""
    monkeypatch.setattr(
        standalone_tools,
        "run_sd",
        lambda *_args, **_kwargs: pytest.fail("an unusable command reached the runner"),
    )

    result = standalone_tools.call_tool("exec.exec", args)

    assert result["isError"] is True
    assert expected in result["content"][0]["text"]
