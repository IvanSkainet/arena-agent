"""Regression tests for #718: desktop.type clear=True with empty text and wtype refusal."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from arena.desktop.availability import MissingTool
from arena.desktop.backends import windows as win_backend
from arena.desktop.input import build_type_command
from arena.desktop.input_handlers import make_desktop_input_handlers


def _json_request(payload: dict[str, Any]) -> web.Request:
    """Build a mocked aiohttp JSON POST request."""
    req = make_mocked_request("POST", "/v1/desktop/type")
    req.json = AsyncMock(return_value=payload)
    return req


def _type_handler(env: dict[str, Any], desktop_exec: Any = None) -> Any:
    """Build handle_v1_desktop_type with a minimal context stub."""
    ctx = SimpleNamespace(
        require_auth=lambda _req: None,
        control_check=lambda: None,
        control_record_agent_action=lambda: None,
        record_request=lambda **_kw: None,
        cors_json_response=lambda body, status=200: web.json_response(body, status=status),
        detect_desktop_env=lambda: env,
        desktop_exec=desktop_exec or AsyncMock(return_value={"ok": True}),
        get_active_window=AsyncMock(return_value={"ok": True, "title": "test"}),
        audit=lambda _evt: None,
    )
    return make_desktop_input_handlers(ctx)[1]  # type: ignore[arg-type]


def test_ydotool_clear_with_empty_text_sends_ctrl_a_then_backspace() -> None:
    """ydotool clear=True with empty text deletes the selection instead of typing ''."""
    cmd, tool, err = build_type_command(env={"has_ydotool": True}, text="", delay=25, clear=True)
    assert err is None
    assert tool == "ydotool"
    assert cmd == "ydotool key 29:1 30:1 30:0 29:0 && sleep 0.1 && ydotool key 14:1 14:0"


def test_xdotool_clear_with_empty_text_sends_ctrl_a_then_backspace() -> None:
    """xdotool clear=True with empty text deletes the selection instead of typing ''."""
    cmd, tool, err = build_type_command(env={"has_xdotool": True}, text="", delay=25, clear=True)
    assert err is None
    assert tool == "xdotool"
    assert cmd is not None
    assert "xdotool key ctrl+a && sleep 0.1 &&" in cmd
    assert cmd.endswith("xdotool key BackSpace")
    assert "xdotool type" not in cmd


def test_ydotool_and_xdotool_clear_with_text_still_type_replacement() -> None:
    """Non-empty text with clear=True keeps Ctrl+A followed by typing the replacement."""
    y_cmd, y_tool, y_err = build_type_command(env={"has_ydotool": True}, text="abc", clear=True)
    assert y_err is None
    assert y_tool == "ydotool"
    assert y_cmd is not None
    assert "29:1 30:1 30:0 29:0" in y_cmd
    assert "ydotool type" in y_cmd
    assert "14:1 14:0" not in y_cmd

    x_cmd, x_tool, x_err = build_type_command(env={"has_xdotool": True}, text="abc", clear=True)
    assert x_err is None
    assert x_tool == "xdotool"
    assert x_cmd is not None
    assert "xdotool key ctrl+a" in x_cmd
    assert "xdotool type" in x_cmd
    assert "BackSpace" not in x_cmd


@pytest.mark.parametrize("text", ["", "hello"])
def test_wtype_only_refuses_clear_with_missing_tool(text: str) -> None:
    """When only wtype is available, clear=True refuses instead of silently skipping clear."""
    cmd, tool, err = build_type_command(env={"has_wtype": True}, text=text, clear=True)
    assert cmd is None
    assert tool == "none"
    assert isinstance(err, MissingTool)
    assert "wtype" in str(err)
    assert err.needs == ("ydotool", "xdotool")


def test_wtype_with_xdotool_falls_back_to_xdotool_when_clear_requested() -> None:
    """With wtype and xdotool present, clear=True picks xdotool and clear=False keeps wtype."""
    env = {"has_wtype": True, "has_xdotool": True}
    cmd_c, tool_c, err_c = build_type_command(env=env, text="hi", clear=True)
    assert err_c is None
    assert tool_c == "xdotool"
    assert cmd_c is not None
    assert "ctrl+a" in cmd_c

    cmd_n, tool_n, err_n = build_type_command(env=env, text="hi", clear=False)
    assert err_n is None
    assert tool_n == "wtype"
    assert cmd_n == "wtype hi"


def test_http_type_route_returns_503_for_wtype_clear() -> None:
    """HTTP /v1/desktop/type with wtype-only and clear=True returns 503 without executing wtype."""
    desktop_exec = AsyncMock(return_value={"ok": True})
    handler = _type_handler({"has_wtype": True}, desktop_exec=desktop_exec)
    resp = asyncio.run(handler(_json_request({"text": "hi", "clear": True, "ensure_latin": False})))
    assert resp.status == 503
    body = json.loads(resp.text or "{}")
    assert body["ok"] is False
    assert desktop_exec.await_count == 0


def test_windows_type_clear_with_empty_text_sends_ctrl_a_and_backspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows /v1/desktop/type with clear=True and text='' sends Ctrl+A then Backspace."""
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        win_backend,
        "key",
        lambda k, modifiers=None: calls.append(("key", k, modifiers)),
    )
    monkeypatch.setattr(
        win_backend,
        "type_text",
        lambda t, delay_ms=0: calls.append(("type", t, delay_ms)),
    )
    handler = _type_handler({"has_win32_input": True})
    resp = asyncio.run(handler(_json_request({"text": "", "clear": True})))
    assert resp.status == 200
    assert calls == [("key", "a", ["ctrl"]), ("key", "backspace", None)]


def test_windows_type_clear_with_non_empty_text_keeps_ctrl_a_then_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows /v1/desktop/type with clear=True and non-empty text keeps Ctrl+A then type_text."""
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        win_backend,
        "key",
        lambda k, modifiers=None: calls.append(("key", k, modifiers)),
    )
    monkeypatch.setattr(
        win_backend,
        "type_text",
        lambda t, delay_ms=0: calls.append(("type", t, delay_ms)),
    )
    handler = _type_handler({"has_win32_input": True})
    resp = asyncio.run(handler(_json_request({"text": "ok", "clear": True, "delay": 10})))
    assert resp.status == 200
    assert calls == [("key", "a", ["ctrl"]), ("type", "ok", 10)]
