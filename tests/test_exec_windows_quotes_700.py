"""Regression tests for #700: Windows MCP exec.exec double-quote preservation."""
from __future__ import annotations

import ast
import json
import ntpath
import pathlib
import subprocess  # nosec B404 -- used only for TimeoutExpired fixtures and live win32 cmd check
import sys
import types
from typing import Any

import pytest

from arena.exec import job_run
from arena.mcp import tool_exec, tool_utils

ROOT = pathlib.Path(__file__).resolve().parents[1]


class _FakeJob:
    """Minimal stand-in CommandJob recording hold/disarm/terminate/close calls."""

    def __init__(self, log: list[str]) -> None:
        self._log = log

    def hold(self, pid: int) -> None:
        """Record process assignment."""
        self._log.append(f"hold:{pid}")

    def disarm(self) -> None:
        """Record disarm after normal exit."""
        self._log.append("disarm")

    def terminate(self) -> None:
        """Record tree termination after timeout."""
        self._log.append("terminate")

    def close(self) -> None:
        """Record handle close."""
        self._log.append("close")


class _FakeCtx:
    """Minimal exec tool context for routing and policy tests."""

    cautious_allow = {"echo"}

    def __init__(self, *, blocked: str | None = None, profile: str = "owner-shell") -> None:
        self._blocked = blocked
        self._profile = profile

    def blocked_reason(self, _cmd: str) -> str | None:
        """Return configured block reason."""
        return self._blocked

    def app_config(self) -> dict[str, str]:
        """Return configured execution profile."""
        return {"profile": self._profile}

    def first_word(self, cmd: str) -> str:
        """Return the first whitespace-delimited token."""
        return cmd.split()[0]


def _install_fake_popen(
    monkeypatch: pytest.MonkeyPatch,
    *,
    outcomes: list[int | BaseException],
    wrote: tuple[bytes, bytes] = (b"", b""),
) -> list[tuple[Any, dict[str, Any]]]:
    """Patch subprocess.Popen in job_run to capture invocations and write temp outputs."""
    captured: list[tuple[Any, dict[str, Any]]] = []
    remaining = list(outcomes)

    class _FakeProc:
        pid = 4242

        def __init__(self, args: Any, **kwargs: Any) -> None:
            captured.append((args, dict(kwargs)))
            kwargs["stdout"].write(wrote[0])
            kwargs["stdout"].flush()
            kwargs["stderr"].write(wrote[1])
            kwargs["stderr"].flush()

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            """Return next configured exit code or raise timeout."""
            del timeout
            nxt = remaining.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        def kill(self) -> None:
            """No-op kill fallback."""

    monkeypatch.setattr(job_run.subprocess, "Popen", _FakeProc)
    return captured


@pytest.mark.parametrize(
    "cmd",
    [
        'echo "a b"',
        'if exist "C:\\Program Files" (echo yes) else (echo no)',
        'dir /b "C:\\Program Files\\Common Files\\System"',
        'powershell -NoProfile -Command "Write-Output (1+1)"',
        'start "" /min notepad',
        'echo "C:\\dir\\\\"',
        'echo "unclosed',
        "echo no quotes here",
    ],
)
def test_windows_cmd_line_preserves_quotes_verbatim(cmd: str) -> None:
    """windows_cmd_line wraps cmd in cmd /d /s /c without escaping quotes."""
    line = job_run.windows_cmd_line(cmd)
    assert line == f'cmd /d /s /c "{cmd}"'
    assert line.count('\\"') == cmd.count('\\"')


@pytest.mark.parametrize("bad_cmd", ["echo a\necho b", "echo a\recho b", "echo a\x00b", 123])
def test_windows_cmd_line_rejects_multiline_nul_or_non_string(bad_cmd: Any) -> None:
    """windows_cmd_line refuses CR, LF, NUL, and non-string commands."""
    with pytest.raises(ValueError):
        job_run.windows_cmd_line(bad_cmd)


def test_run_cmd_in_job_passes_single_string_with_comspec_and_no_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_cmd_in_job passes verbatim string, ComSpec executable, suspended flag, and no shell."""
    monkeypatch.setenv("ComSpec", r"C:\Windows\System32\cmd.exe")
    log: list[str] = []
    calls = _install_fake_popen(monkeypatch, outcomes=[0], wrote=(b'"a b"\n', b""))

    rc, out, err = job_run.run_cmd_in_job(
        'echo "a b"',
        12,
        {"creationflags": 0x08000000, "encoding": "utf-8", "errors": "replace"},
        new_job=lambda: _FakeJob(log),
    )

    assert rc == 0
    assert out == '"a b"\n'
    assert not err
    assert len(calls) == 1
    arg0, kwargs = calls[0]
    assert isinstance(arg0, str)
    assert arg0 == 'cmd /d /s /c "echo "a b""'
    assert kwargs["executable"] == r"C:\Windows\System32\cmd.exe"
    assert "shell" not in kwargs
    assert kwargs["creationflags"] == (0x08000000 | job_run._CREATE_SUSPENDED)
    assert log == ["hold:4242", "disarm", "close"]


@pytest.mark.parametrize("bad_comspec", ["", "cmd.exe", r".\cmd.exe", r"\evil\cmd.exe", r"C:cmd.exe"])
def test_run_cmd_in_job_rejects_relative_or_empty_comspec(
    monkeypatch: pytest.MonkeyPatch,
    bad_comspec: str,
) -> None:
    """Relative or empty ComSpec falls back to rooted %SystemRoot%\\System32\\cmd.exe."""
    monkeypatch.setenv("ComSpec", bad_comspec)
    monkeypatch.setenv("SystemRoot", r"D:\Win")
    calls = _install_fake_popen(monkeypatch, outcomes=[0])

    job_run.run_cmd_in_job("echo ok", 5, {}, new_job=lambda: _FakeJob([]))

    _, kwargs = calls[0]
    assert kwargs["executable"] == ntpath.join(r"D:\Win", "System32", "cmd.exe")


def test_run_cmd_in_job_falls_back_to_default_when_systemroot_is_relative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When both ComSpec and SystemRoot are relative/missing, default absolute cmd.exe is used."""
    monkeypatch.delenv("ComSpec", raising=False)
    monkeypatch.setenv("SystemRoot", r"relative\win")
    calls = _install_fake_popen(monkeypatch, outcomes=[0])

    job_run.run_cmd_in_job("echo ok", 5, {}, new_job=lambda: _FakeJob([]))

    _, kwargs = calls[0]
    assert kwargs["executable"] == r"C:\Windows\System32\cmd.exe"


def test_run_cmd_in_job_rejects_shell_true() -> None:
    """run_cmd_in_job refuses caller kwargs asking for shell=True."""
    with pytest.raises(ValueError, match="shell=True"):
        job_run.run_cmd_in_job("echo ok", 5, {"shell": True})


def test_run_cmd_in_job_timeout_terminates_job_and_carries_partial_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Timeout terminates the Job Object and returns partial decoded output."""
    log: list[str] = []
    _install_fake_popen(
        monkeypatch,
        outcomes=[subprocess.TimeoutExpired("cmd", 3), 0],
        wrote=(b"partial \xff", b"err_part"),
    )

    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        job_run.run_cmd_in_job(
            'echo "slow"',
            3,
            {"encoding": "utf-8", "errors": "strict"},
            new_job=lambda: _FakeJob(log),
        )

    assert exc_info.value.output == "partial \ufffd"
    assert exc_info.value.stderr == "err_part"
    assert log == ["hold:4242", "terminate", "close"]


def test_make_run_cmd_routes_to_run_cmd_in_job_on_windows_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """make_run_cmd strips boundary whitespace, calls run_cmd_in_job on Windows, errors on POSIX."""
    seen: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        tool_utils, "run_cmd_in_job", lambda *a: seen.append(a) or (0, "ok", "")
    )
    runner = tool_utils.make_run_cmd(subprocess_kwargs=lambda: {"creationflags": 0x08000000})

    monkeypatch.setattr(tool_utils, "platform", types.SimpleNamespace(system=lambda: "Linux"))
    with pytest.raises(NotImplementedError):
        runner('echo "a b"', timeout=7)
    assert not seen

    monkeypatch.setattr(tool_utils, "platform", types.SimpleNamespace(system=lambda: "Windows"))
    assert runner(' \necho "a b"\r\n ', timeout=7) == (0, "ok", "")
    assert seen == [('echo "a b"', 7, {"creationflags": 0x08000000})]


def test_handle_exec_tool_with_real_make_run_sd_uses_run_cmd_in_job_on_windows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """A standard make_run_sd runner routes Windows exec.exec directly through run_cmd_in_job."""
    cmd_calls: list[tuple[Any, ...]] = []
    job_calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        tool_utils, "run_cmd_in_job", lambda *a: cmd_calls.append(a) or (0, '"a b"', "")
    )
    monkeypatch.setattr(
        tool_utils, "run_in_job", lambda *a: job_calls.append(a) or (0, "from_argv", "")
    )
    run_sd = tool_utils.make_run_sd(
        bin_dir=tmp_path, subprocess_kwargs=lambda: {"creationflags": 0x08000000}
    )

    monkeypatch.setattr(tool_exec, "platform", types.SimpleNamespace(system=lambda: "Windows"))
    monkeypatch.setattr(tool_utils, "platform", types.SimpleNamespace(system=lambda: "Windows"))
    win_res = tool_exec.handle_exec_tool(
        "exec.exec",
        {"cmd": 'echo "a b"\n', "timeout": 15},
        ctx=_FakeCtx(),
        run_sd=run_sd,
    )
    assert win_res is not None
    assert json.loads(win_res["content"][0]["text"])["stdout"] == '"a b"'
    assert cmd_calls == [('echo "a b"', 15, {"creationflags": 0x08000000})]
    assert not job_calls


def test_handle_exec_tool_on_posix_still_uses_bash_lc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On POSIX, handle_exec_tool invokes run_sd with ['bash', '-lc', cmd]."""
    sd_calls: list[Any] = []

    def fake_sd(argv: list[str], timeout: int = 60) -> tuple[int, str, str]:
        sd_calls.append((argv, timeout))
        return 0, "from_sd", ""

    monkeypatch.setattr(tool_exec, "platform", types.SimpleNamespace(system=lambda: "Linux"))
    lin_res = tool_exec.handle_exec_tool(
        "exec.exec",
        {"cmd": 'echo "a b"\n', "timeout": 15},
        ctx=_FakeCtx(),
        run_sd=fake_sd,
    )
    assert lin_res is not None
    assert json.loads(lin_res["content"][0]["text"])["stdout"] == "from_sd"
    assert sd_calls == [(["bash", "-lc", 'echo "a b"'], 15)]


def test_handle_exec_tool_policy_blocks_before_calling_run_cmd_in_job(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Blocklist, embedded newline guard, and cautious profile reject before run_cmd_in_job runs."""
    called: list[Any] = []
    monkeypatch.setattr(
        tool_utils, "run_cmd_in_job", lambda *a: called.append(a) or (0, "", "")
    )
    monkeypatch.setattr(tool_exec, "platform", types.SimpleNamespace(system=lambda: "Windows"))
    monkeypatch.setattr(tool_utils, "platform", types.SimpleNamespace(system=lambda: "Windows"))
    run_sd = tool_utils.make_run_sd(bin_dir=tmp_path, subprocess_kwargs=dict)

    blocked = tool_exec.handle_exec_tool(
        "exec.exec", {"cmd": 'echo "hi"'}, ctx=_FakeCtx(blocked="denied"), run_sd=run_sd
    )
    assert blocked is not None
    assert blocked["isError"] is True

    newline = tool_exec.handle_exec_tool(
        "exec.exec", {"cmd": "echo a\necho b"}, ctx=_FakeCtx(), run_sd=run_sd
    )
    assert newline is not None
    assert newline["isError"] is True

    cautious = tool_exec.handle_exec_tool(
        "exec.exec", {"cmd": 'echo "a" & echo "b"'}, ctx=_FakeCtx(profile="cautious"), run_sd=run_sd
    )
    assert cautious is not None
    assert cautious["isError"] is True
    assert not called


def test_win_cmd_runner_for_handles_non_weakrefable_callable() -> None:
    """win_cmd_runner_for returns None safely for builtins or non-weakrefable objects."""
    assert tool_utils.win_cmd_runner_for(print) is None
    assert tool_utils.win_cmd_runner_for(42) is None


def test_run_cmd_in_job_never_passes_shell_keyword_in_ast() -> None:
    """AST guard: run_cmd_in_job never calls Popen with shell=..."""
    source = (ROOT / "arena" / "exec" / "job_run.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    fn = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "run_cmd_in_job"
    )
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "subprocess.Popen":
            assert all(kw.arg != "shell" for kw in node.keywords)


@pytest.mark.skipif(sys.platform != "win32", reason="exercises real cmd.exe on Windows")
def test_real_windows_cmd_in_job_preserves_quotes() -> None:
    """Live cmd.exe check on Windows runners for the exact #700 cases."""
    kwargs = {"creationflags": 0x08000000}
    rc1, out1, _ = job_run.run_cmd_in_job('echo "a b"', 10, kwargs)
    assert rc1 == 0
    assert out1.strip() == '"a b"'

    rc2, out2, _ = job_run.run_cmd_in_job(
        'if exist "C:\\Windows" (echo yes) else (echo no)', 10, kwargs
    )
    assert rc2 == 0
    assert out2.strip() == "yes"

    rc3, out3, _ = job_run.run_cmd_in_job('start "" /b /wait cmd /c "echo started_ok"', 10, kwargs)
    assert rc3 == 0
    assert "started_ok" in out3
