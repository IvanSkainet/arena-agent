"""Regression tests for review fixes applied to PR #725 (pyrefly 1.5.2 upgrade)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from arena import agent_session, control
from arena.desktop import input as desktop_input
from arena.desktop.window_action_handler import make_desktop_window_action_handler
from arena.memory.profiles import validate_memory_profile
from arena.mobile.handlers_media import make_media_handlers
from arena.planner.logic import build_plan
from scripts import recon_ip


class _EvilInt(int):
    """Int subclass attempting shell injection through __format__."""

    def __format__(self, spec: str) -> str:
        """Return injected shell syntax instead of digits."""
        return "1; touch /tmp/PWNED"


def _json_request(payload: dict) -> web.Request:
    """Build a mocked POST request carrying a JSON body."""
    raw = json.dumps(payload).encode("utf-8")
    req = make_mocked_request("POST", "/test", headers={"Content-Type": "application/json"})
    req._read_bytes = raw  # noqa: SLF001
    return req


def test_desktop_input_rejects_bad_coords_and_evil_int_subclass() -> None:
    """Click and mouse builders reject injection strings, bools, floats, and format overrides."""
    env = {"has_ydotool": True, "has_xdotool": False}
    for bad in ("1; touch /tmp/PWNED", True, 2.5, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            desktop_input.build_click_command(env=env, x=bad, y=10)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            desktop_input.build_mouse_command(env=env, x=10, y=bad)  # type: ignore[arg-type]

    cmd_click, tool_click, err_click = desktop_input.build_click_command(
        env=env, x=_EvilInt(42), y=7,
    )
    assert err_click is None
    assert tool_click == "ydotool"
    assert cmd_click is not None
    assert "42 7" in cmd_click
    assert "PWNED" not in cmd_click

    cmd_mouse, tool_mouse, err_mouse = desktop_input.build_mouse_command(
        env=env, x=3, y=_EvilInt(99),
    )
    assert err_mouse is None
    assert tool_mouse == "ydotool"
    assert cmd_mouse is not None
    assert "3 99" in cmd_mouse
    assert "PWNED" not in cmd_mouse


def test_validate_memory_profile_rejects_non_strings() -> None:
    """Non-string non-None profile values are rejected instead of coerced."""
    assert validate_memory_profile(123) == "profile must be a string"
    assert validate_memory_profile(0) == "profile must be a string"
    assert validate_memory_profile(False) == "profile must be a string"
    assert validate_memory_profile(None) is None
    assert validate_memory_profile("") is None
    assert validate_memory_profile("work/project") is None


def test_build_plan_rejects_bare_string_constraints() -> None:
    """Passing a bare string as constraints raises ValueError instead of splitting characters."""
    with pytest.raises(ValueError, match="constraints"):
        build_plan(goal="run checks", constraints="no-network")  # type: ignore[arg-type]


def test_append_note_coerces_non_string_to_str(monkeypatch: pytest.MonkeyPatch) -> None:
    """append_note persists a plain str even when an untyped caller passes an int."""
    saved: dict = {}
    monkeypatch.setattr(agent_session, "read_checkpoint", lambda: {"goal": "g", "notes": []})
    monkeypatch.setattr(agent_session, "write_checkpoint", saved.update)
    agent_session.append_note(123)
    assert saved["notes"] == ["123"]
    assert isinstance(saved["notes"][0], str)


def test_halt_block_handles_non_string_tool_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """_agent_halt_block_for_tool returns a halt block instead of raising AttributeError."""
    monkeypatch.setattr(control, "_agent_halt_reason", lambda: {"halted": True, "reason": "stop"})
    block = control._agent_halt_block_for_tool(123)  # noqa: SLF001
    assert isinstance(block, dict)
    assert block["halted"] is True
    assert block["tool"] == 123


def test_window_action_rejects_fractional_timeout_before_executing() -> None:
    """Invalid timeout_ms answers HTTP 400 without invoking any desktop backend."""
    desktop_exec = AsyncMock()
    ctx = SimpleNamespace(
        require_auth=lambda _req: None,
        control_check=lambda: None,
        record_request=lambda **_kw: None,
        cors_json_response=lambda body, status=200: web.json_response(body, status=status),
        desktop_exec=desktop_exec,
        detect_desktop_env=lambda: {"session_type": "x11"},
        kwin_windows_via_script=AsyncMock(),
        capture_screenshot=AsyncMock(),
        get_active_window=AsyncMock(),
        ocr_desktop=AsyncMock(),
        audit=lambda _evt: None,
    )
    handler = make_desktop_window_action_handler(ctx)  # type: ignore[arg-type]
    for bad_timeout in ("12.5", -1, 45_001):
        req = _json_request({"action": "minimize", "timeout_ms": bad_timeout})
        resp = asyncio.run(handler(req))
        assert resp.status == 400
        assert "timeout_ms" in (resp.text or "")
    assert desktop_exec.await_count == 0


def test_camera_pull_rejects_fractional_max_size() -> None:
    """handle_camera_pull refuses fractional or decimal-string max_size with HTTP 400."""
    called = []
    ctx = SimpleNamespace(
        require_auth=lambda _req: None,
        record_request=lambda **_kw: None,
        cors_json_response=lambda body, status=200: web.json_response(body, status=status),
        audit=lambda _evt: None,
    )

    async def fake_read_json(req: web.Request) -> dict:
        return json.loads(await req.read())

    async def fake_run(fn, *args, **kwargs):
        called.append((fn, args, kwargs))
        return {"ok": True}

    handlers = make_media_handlers(
        ctx,
        run=fake_run,
        read_json=fake_read_json,
        cors=lambda b, s=200: web.json_response(b, status=s),
    )
    for bad in ("1024.5", 1024.5):
        req = _json_request({"path": "/sdcard/DCIM/a.jpg", "max_size": bad})
        resp = asyncio.run(handlers["camera_pull"](req))
        assert resp.status == 400
        assert "max_size" in resp.text
    assert not called


def test_recon_ip_reconfigures_duck_typed_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    """recon_ip calls reconfigure(encoding='utf-8') on non-TextIOWrapper stdout proxies."""
    calls: list[dict] = []

    class _ProxyStdout:
        def reconfigure(self, **kw: object) -> None:
            """Record reconfigure calls."""
            calls.append(kw)

        def write(self, _s: str) -> int:
            """Accept written output."""
            return len(_s)

        def flush(self) -> None:
            """No-op flush."""
            return None

    monkeypatch.setattr(recon_ip.sys, "stdout", _ProxyStdout())
    monkeypatch.setattr(recon_ip.sys, "argv", ["recon_ip.py", "--quiet"])
    monkeypatch.setattr(recon_ip, "collect", lambda timeout=5.0: {"best_ip": "127.0.0.1"})
    recon_ip.main()
    assert calls == [{"encoding": "utf-8"}]
