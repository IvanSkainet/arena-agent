"""Regression tests for #676: Windows console OEM decoding and exec.exec encoding override."""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from arena.exec import job_run
from arena.mcp.tool_exec import handle_exec_tool
from arena.mcp.tool_registry import MCP_TOOLS
from arena.mcp.tool_utils import make_run_sd


def _stub_ctx() -> Any:
    """Build a minimal allow-all exec tool context."""
    return SimpleNamespace(
        app_config=lambda: {"profile": "owner-shell"},
        blocked_reason=lambda _cmd: None,
        first_word=lambda cmd: cmd.strip().split()[0] if cmd.strip() else "",
        cautious_allow=set(),
    )


def test_decode_captured_bytes_prefers_strict_utf8() -> None:
    """Valid UTF-8 bytes decode as UTF-8 even when OEM fallback is cp866."""
    raw = "Привет Шя\r\n".encode("utf-8")
    assert job_run.decode_captured_bytes(raw, fallback_encoding="cp866") == "Привет Шя\n"


@pytest.mark.parametrize(
    "sample",
    [
        "Привет Шя\r\n",  # contains 0x98 in cp866, which fails cp1251 strict decode
        "Системе не удается найти указанный путь.\r\n",
        "Write-Error 'тест ошибки' : тест ошибки\r\n",
        "ИНФОРМАЦИЯ: не удается найти файлы по заданным шаблонам.\r\n",
    ],
)
def test_decode_captured_bytes_decodes_cp866_console_output(sample: str) -> None:
    """OEM cp866 bytes (including 0x98) decode cleanly instead of mojibake or crash."""
    raw = sample.encode("cp866")
    expected = sample.replace("\r\n", "\n")
    assert job_run.decode_captured_bytes(raw, fallback_encoding="cp866") == expected


def test_decode_captured_bytes_honors_explicit_encoding() -> None:
    """Explicit encoding overrides UTF-8/OEM auto-detection."""
    raw = "Привет\r\n".encode("cp1251")
    assert job_run.decode_captured_bytes(raw, encoding="cp1251") == "Привет\n"


def test_decode_captured_bytes_uses_windows_oem_codepage_on_nt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Windows (`os.name == 'nt'`), auto fallback queries kernel32.GetOEMCP()."""
    fake_windll = SimpleNamespace(kernel32=SimpleNamespace(GetOEMCP=lambda: 866))
    monkeypatch.setattr(job_run.os, "name", "nt")
    monkeypatch.setattr(job_run.ctypes, "windll", fake_windll, raising=False)
    raw = "Привет Шя\r\n".encode("cp866")
    assert job_run.decode_captured_bytes(raw) == "Привет Шя\n"


def test_windows_oem_encoding_handles_invalid_codepage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero or unknown codepage from GetOEMCP falls back cleanly without raising."""
    fake_windll = SimpleNamespace(kernel32=SimpleNamespace(GetOEMCP=lambda: 0))
    monkeypatch.setattr(job_run.ctypes, "windll", fake_windll, raising=False)
    codec = job_run._windows_oem_encoding()
    assert isinstance(codec, str)
    assert codec


def test_exec_tool_forwards_explicit_encoding_on_windows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Valid `encoding` reaches `run_cmd_in_job` kwargs with `errors='replace'`."""
    seen: list[dict[str, Any]] = []

    def _fake_run_cmd(cmd: str, timeout: float, kwargs: dict[str, Any]) -> tuple[int, str, str]:
        seen.append({"cmd": cmd, "timeout": timeout, "kwargs": dict(kwargs)})
        return 0, "Привет", ""

    monkeypatch.setattr("arena.mcp.tool_exec.platform.system", lambda: "Windows")
    monkeypatch.setattr("arena.mcp.tool_utils.platform.system", lambda: "Windows")
    monkeypatch.setattr("arena.mcp.tool_utils.run_cmd_in_job", _fake_run_cmd)
    run_sd = make_run_sd(bin_dir=str(tmp_path), subprocess_kwargs=dict)
    res = handle_exec_tool(
        "exec.exec",
        {"cmd": "echo hi", "encoding": "cp1251"},
        ctx=_stub_ctx(),
        run_sd=run_sd,
    )
    assert res is not None
    payload = json.loads(res["content"][0]["text"])
    assert payload["stdout"] == "Привет"
    assert seen[0]["kwargs"]["encoding"] == "cp1251"
    assert seen[0]["kwargs"]["errors"] == "replace"


def test_exec_tool_omits_encoding_kwarg_when_not_requested() -> None:
    """Legacy two-argument `run_sd(argv, timeout=...)` stubs keep working."""
    calls: list[tuple[Any, Any]] = []

    def _two_arg_runner(argv: list[str], timeout: int = 60) -> tuple[int, str, str]:
        calls.append((argv, timeout))
        return 0, "ok", ""

    res = handle_exec_tool("exec.exec", {"cmd": "echo ok"}, ctx=_stub_ctx(), run_sd=_two_arg_runner)
    assert res is not None
    assert len(calls) == 1


@pytest.mark.parametrize("bad_encoding", ["", "   ", 123, "not-a-real-codec-xyz"])
def test_exec_tool_rejects_invalid_encoding(bad_encoding: Any) -> None:
    """Unknown, empty, or non-string encoding is refused with isError before running."""
    ran = False

    def _never(*_args: Any, **_kwargs: Any) -> tuple[int, str, str]:
        nonlocal ran
        ran = True
        return 0, "", ""

    res = handle_exec_tool(
        "exec.exec",
        {"cmd": "echo ok", "encoding": bad_encoding},
        ctx=_stub_ctx(),
        run_sd=_never,
    )
    assert res is not None
    assert res.get("isError") is True
    assert "encoding" in res["content"][0]["text"]
    assert ran is False


def test_exec_tool_schema_declares_optional_encoding() -> None:
    """MCP `exec.exec` inputSchema lists optional string `encoding` property."""
    schema = next(t["inputSchema"] for t in MCP_TOOLS if t["name"] == "exec.exec")
    assert schema["properties"]["encoding"]["type"] == "string"
    assert "encoding" not in schema["required"]
