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

from arena.desktop import input as desktop_input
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
    """Verify ydotool clear=True with empty text deletes the selection instead of typing ''."""
    cmd, tool, err = build_type_command(env={"has_ydotool": True}, text="", delay=25, clear=True)
    assert err is None
    assert tool == "ydotool"
    assert cmd == "ydotool key 29:1 30:1 30:0 29:0 && sleep 0.1 && ydotool key 14:1 14:0"


def test_xdotool_clear_with_empty_text_sends_ctrl_a_then_backspace() -> None:
    """Verify xdotool clear=True with empty text deletes the selection instead of typing ''."""
    cmd, tool, err = build_type_command(env={"has_xdotool": True}, text="", delay=25, clear=True)
    assert err is None
    assert tool == "xdotool"
    assert cmd is not None
    assert "xdotool key ctrl+a && sleep 0.1 &&" in cmd
    assert cmd.endswith("xdotool key BackSpace")
    assert "xdotool type" not in cmd


@pytest.mark.parametrize(("env", "expected"), [
    ({"has_ydotool": True}, "ydotool key 29:1 30:1 30:0 29:0 && sleep 0.1 && ydotool type --key-delay 50 abc"),
    ({"has_xdotool": True}, "DISPLAY=:0 xdotool key ctrl+a && sleep 0.1 && DISPLAY=:0 xdotool type --delay 50 abc"),
    ({"has_wtype": True, "has_xdotool": True, "session_type": "x11"},
     "DISPLAY=:0 xdotool key ctrl+a && sleep 0.1 && DISPLAY=:0 xdotool type --delay 50 abc"),
], ids=["ydotool", "xdotool", "xdotool-beside-wtype-on-x11"])
def test_clear_with_text_selects_all_and_then_types_the_replacement(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, Any], expected: str,
) -> None:
    """The whole command, so that the order (Ctrl+A, pause, the text) and the text itself are checked."""
    monkeypatch.setattr(desktop_input, "display_env", lambda: "DISPLAY=:0")
    cmd, tool, err = build_type_command(env=env, text="abc", clear=True)
    assert (cmd, err) == (expected, None)
    assert tool == ("ydotool" if env.get("has_ydotool") else "xdotool")


@pytest.mark.parametrize("text", ["", "hello"])
@pytest.mark.parametrize("env", [
    {"has_wtype": True},
    {"has_wtype": True, "has_xdotool": True, "session_type": "wayland"},
    {"has_wtype": True, "has_xdotool": True, "wayland": True, "session_type": "unknown"},
    {"has_xdotool": True, "session_type": "wayland"},
], ids=["wtype-only", "wayland-session", "wayland-display", "xdotool-only-on-wayland"])
def test_clear_is_refused_where_no_tool_can_do_it(env: dict[str, Any], text: str) -> None:
    """Nothing here can clear: wtype is not used for it, and on Wayland xdotool's Ctrl+A would not reach the window."""
    cmd, tool, err = build_type_command(env=env, text=text, clear=True)
    assert (cmd, tool) == (None, "none")
    assert isinstance(err, MissingTool)
    assert "wtype" in str(err)
    assert "Wayland" in str(err)
    assert err.needs == ("ydotool", "xdotool")


@pytest.mark.parametrize("session", ["wayland", "x11"])
def test_clear_with_no_tool_at_all_names_only_the_tools_that_can_clear(session: str) -> None:
    """Found by CodeRabbit: the refusal named wtype, and installing wtype would not make `clear` work."""
    cmd, tool, err = build_type_command(env={"session_type": session}, text="x", clear=True)
    assert (cmd, tool) == (None, "none")
    assert isinstance(err, MissingTool)
    assert str(err).startswith("clear=True requires ydotool, or xdotool in an X11 session")
    assert err.needs == ("ydotool", "xdotool")


def test_typing_with_no_tool_at_all_still_names_all_three() -> None:
    cmd, tool, err = build_type_command(env={"session_type": "wayland"}, text="x")
    assert (cmd, tool) == (None, "none")
    assert isinstance(err, MissingTool)
    assert str(err).startswith("No type tool available")
    assert err.needs == ("ydotool", "wtype", "xdotool")


def test_ydotool_clears_on_wayland() -> None:
    cmd, tool, err = build_type_command(env={"has_ydotool": True, "has_wtype": True, "session_type": "wayland"}, text="", clear=True)
    assert (cmd, tool, err) == ("ydotool key 29:1 30:1 30:0 29:0 && sleep 0.1 && ydotool key 14:1 14:0", "ydotool", None)


@pytest.mark.parametrize("session", ["wayland", "x11"])
def test_without_clear_wtype_is_still_chosen_before_xdotool(session: str) -> None:
    env = {"has_wtype": True, "has_xdotool": True, "session_type": session}
    assert build_type_command(env=env, text="hi", clear=False) == ("wtype hi", "wtype", None)


def test_a_refused_request_does_not_switch_the_layout() -> None:
    """Review of #738: the 503 came after `setLayout 0` had already run."""
    desktop_exec = AsyncMock(return_value={"ok": True})
    handler = _type_handler({"has_wtype": True}, desktop_exec=desktop_exec)
    resp = asyncio.run(handler(_json_request({"text": "hi", "clear": True, "ensure_latin": True})))
    assert resp.status == 503
    assert desktop_exec.await_count == 0


def test_an_accepted_request_switches_the_layout_and_then_types() -> None:
    desktop_exec = AsyncMock(return_value={"ok": True})
    handler = _type_handler({"has_wtype": True}, desktop_exec=desktop_exec)
    resp = asyncio.run(handler(_json_request({"text": "hi", "ensure_latin": True})))
    assert resp.status == 200
    sent = [call.args[0] for call in desktop_exec.await_args_list]
    assert len(sent) == 2
    assert "setLayout 0" in sent[0]
    assert sent[1] == "wtype hi"
    assert json.loads(resp.text or "{}")["layout_switched"] is True


def test_http_type_route_returns_503_for_wtype_clear() -> None:
    """HTTP /v1/desktop/type with wtype-only and clear=True returns 503 without executing wtype."""
    desktop_exec = AsyncMock(return_value={"ok": True})
    handler = _type_handler({"has_wtype": True}, desktop_exec=desktop_exec)
    resp = asyncio.run(handler(_json_request({"text": "hi", "clear": True, "ensure_latin": False})))
    assert resp.status == 503
    body = json.loads(resp.text or "{}")
    assert body["ok"] is False
    assert desktop_exec.await_count == 0


def _record_windows_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Patch win_backend.key and win_backend.type_text to record ordered calls."""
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
    return calls


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"text": "", "clear": True}, [("key", "a", ["ctrl"]), ("key", "backspace", None)]),
        ({"text": "ok", "clear": True, "delay": 10}, [("key", "a", ["ctrl"]), ("type", "ok", 10)]),
    ],
)
def test_windows_type_clear_behaviour(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
    expected: list[tuple[Any, ...]],
) -> None:
    """Windows /v1/desktop/type sends Backspace for empty clear and type_text otherwise."""
    calls = _record_windows_calls(monkeypatch)
    handler = _type_handler({"has_win32_input": True})
    resp = asyncio.run(handler(_json_request(payload)))
    assert resp.status == 200
    assert calls == expected
