"""#682: desktop.click_text and desktop.text_action click through the same path as desktop.click, Windows included."""
# On Windows the two routes found the text and then answered 503 "No click tool
# available (need ydotool or xdotool)": they asked the Linux command builder
# and never the native backend that `desktop.click` used. `click_point` makes
# that choice once. These tests drive it directly and through the three
# routes, with a stand-in for `windows.click` that records what it was asked.
from __future__ import annotations

import asyncio
import ctypes
import json
import sys
from pathlib import Path

import pytest
from aiohttp.test_utils import make_mocked_request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import unified_bridge as ub  # noqa: E402
from arena.desktop import text_action  # noqa: E402
from arena.desktop.backends import windows  # noqa: E402
from arena.desktop.backends.windows_pointer import PointNotOnScreen  # noqa: E402
from arena.desktop.click_point import Click, click_failure, click_point  # noqa: E402
from arena.desktop.input_handlers import make_desktop_input_handlers  # noqa: E402
from arena.desktop.ocr_handler import make_desktop_ocr_handlers  # noqa: E402
from arena.desktop.text_action_handler import make_desktop_text_action_handler  # noqa: E402
from arena.handler_context import DesktopHandlerContext  # noqa: E402

WINDOWS = {"has_win32_input": True}
XDOTOOL = {"has_xdotool": True}
YDOTOOL = {"has_ydotool": True}
NOTHING = {"session_type": "wayland"}
NO_TOOL = "No click tool available (need ydotool or xdotool)"

#: What OCR found: the word sits at 120..190 by 140..160, its centre at (155, 150).
MATCH = {"text": "Arena", "bbox": {"x": 120, "y": 140, "width": 70, "height": 20}, "center": {"x": 155, "y": 150}}


class _Host:
    """Everything a click can reach: the Windows backend and the shell, both recorded."""

    def __init__(self, monkeypatch, env, **faults):
        backend_error, shell_answer = faults.get("backend_error"), faults.get("shell_answer")
        self.env = env
        self.clicks: list[tuple] = []
        self.commands: list[str] = []
        self.errors = 0
        self.actions = 0
        self._backend_error = backend_error
        self._shell_answer = shell_answer or {"ok": True, "stdout": "", "stderr": "", "exit_code": 0}
        monkeypatch.setattr(windows, "click", self._click)
        monkeypatch.setattr("arena.desktop.click_point.shutil.which", lambda name: None)

    def _click(self, x, y, **how):
        self.clicks.append((x, y, how["button"], how["double"]))
        if self._backend_error:
            raise self._backend_error

    async def shell(self, cmd, timeout=None):
        self.commands.append(cmd)
        return self._shell_answer

    def _record(self, *, is_error=False, **_):
        self.errors += bool(is_error)

    def _acted(self):
        self.actions += 1

    async def _ocr(self, **kwargs):
        return {"ok": True, "query": kwargs["query"], "matches": [MATCH], "best_match": MATCH}

    async def _no_window(self):
        return None

    def ctx(self) -> DesktopHandlerContext:
        return DesktopHandlerContext(
            require_auth=lambda *a, **k: None, record_request=self._record,
            cors_json_response=ub._cors_json_response, control_check=lambda *a, **k: None,
            control_record_agent_action=self._acted, desktop_exec=self.shell,
            detect_desktop_env=lambda: self.env, get_active_window=self._no_window,
            kwin_windows_via_script=lambda: None, capture_screenshot=ub.capture_desktop_screenshot,
            ocr_desktop=self._ocr, kwin_focus_window=lambda *a, **k: {"ok": False},
            focus_window=ub.focus_window, audit=lambda *a, **k: None,
        )


def _post(handler, path: str, body: dict) -> tuple[int, dict]:
    """Drive a handler with a JSON body."""
    request = make_mocked_request("POST", path, headers={"Content-Type": "application/json"})

    async def read():
        return json.dumps(body).encode()

    async def as_json():
        return body

    request.read = read
    request.json = as_json
    response = asyncio.run(handler(request))
    return response.status, json.loads(response.body.decode())


def _click_point(host: _Host, click: Click) -> dict:
    return asyncio.run(click_point(host.env, click, host.shell))


# --- click_point itself ---------------------------------------------------


def test_on_windows_the_click_goes_to_the_native_backend_and_no_command_is_run(monkeypatch):
    host = _Host(monkeypatch, WINDOWS)
    assert _click_point(host, Click(10, 20)) == {"ok": True, "tool": "user32", "backend": "windows"}
    assert host.clicks == [(10, 20, "left", False)]
    assert host.commands == []


def test_on_windows_the_button_and_the_double_click_reach_the_backend(monkeypatch):
    host = _Host(monkeypatch, WINDOWS)
    _click_point(host, Click(7, 9, button="right", double=True))
    assert host.clicks == [(7, 9, "right", True)]


def test_on_windows_a_backend_error_is_a_500_that_says_what_it_was(monkeypatch):
    host = _Host(monkeypatch, WINDOWS, backend_error=OSError("access denied"))
    assert _click_point(host, Click(1, 2)) == {
        "ok": False, "status": 500, "error": "Windows click failed: access denied"}
    assert host.commands == []


@pytest.mark.parametrize("error", [
    OSError("refused"), ValueError("not a number"), TypeError("not a number"), OverflowError("too large"),
    NotImplementedError("not on this platform"), ctypes.ArgumentError("argument 1"),
], ids=lambda error: type(error).__name__)
def test_on_windows_every_kind_of_error_the_backend_raises_is_a_500_with_its_text(monkeypatch, error):
    host = _Host(monkeypatch, WINDOWS, backend_error=error)
    assert _click_point(host, Click(1, 2)) == {
        "ok": False, "status": 500, "error": f"Windows click failed: {error}"}


def test_on_windows_a_defect_of_ours_is_not_reported_as_a_failed_click(monkeypatch):
    """A KeyError is no answer of the system: it reaches the server's error handler, traceback and all."""
    host = _Host(monkeypatch, WINDOWS, backend_error=KeyError("a bug"))
    with pytest.raises(KeyError):
        _click_point(host, Click(1, 2))


def test_with_xdotool_the_command_is_run_and_the_backend_is_not_touched(monkeypatch):
    host = _Host(monkeypatch, XDOTOOL)
    assert _click_point(host, Click(10, 20)) == {"ok": True, "tool": "xdotool"}
    assert host.clicks == []
    assert len(host.commands) == 1
    assert "xdotool mousemove 10 20" in host.commands[0]
    assert "windowactivate" in host.commands[0]
    assert host.commands[0].endswith("xdotool click  1")


def test_with_xdotool_the_button_the_double_click_and_no_activation_reach_the_command(monkeypatch):
    host = _Host(monkeypatch, XDOTOOL)
    _click_point(host, Click(3, 4, button="right", double=True, activate=False))
    assert "windowactivate" not in host.commands[0]
    assert host.commands[0].endswith("xdotool click --repeat 2 3")


def test_with_ydotool_the_answer_names_ydotool(monkeypatch):
    host = _Host(monkeypatch, YDOTOOL)
    assert _click_point(host, Click(5, 6, button="middle")) == {"ok": True, "tool": "ydotool"}
    assert host.commands == ["ydotool mousemove --absolute 5 6 && ydotool click 0x112"]


def test_with_no_tool_the_answer_is_503_and_lists_what_is_missing(monkeypatch):
    host = _Host(monkeypatch, NOTHING)
    assert _click_point(host, Click(1, 2)) == {
        "ok": False, "status": 503, "error": NO_TOOL, "unavailable": ["ydotool", "xdotool"]}
    assert host.commands == []
    assert host.clicks == []


def test_a_command_that_fails_is_a_500_with_what_the_tool_said(monkeypatch):
    host = _Host(monkeypatch, XDOTOOL, shell_answer={"ok": False, "stderr": "Can't open display"})
    assert _click_point(host, Click(1, 2)) == {
        "ok": False, "status": 500, "error": "Click failed (xdotool): Can't open display"}


def test_a_command_that_fails_without_stderr_reports_its_error_field(monkeypatch):
    host = _Host(monkeypatch, XDOTOOL, shell_answer={"ok": False, "error": "timed out"})
    assert _click_point(host, Click(1, 2))["error"] == "Click failed (xdotool): timed out"


@pytest.mark.parametrize(("done", "counted"), [
    ({"ok": False, "status": 500, "error": "Windows click failed: x"}, 1),
    ({"ok": False, "status": 503, "error": NO_TOOL, "unavailable": ["ydotool", "xdotool"]}, 0),
])
def test_a_failed_click_is_counted_as_an_error_and_a_missing_tool_is_not(monkeypatch, done, counted):
    host = _Host(monkeypatch, NOTHING)
    response = click_failure(host.ctx(), done)
    assert response.status == done["status"]
    assert json.loads(response.body.decode()) == {key: value for key, value in done.items() if key != "status"}
    assert host.errors == counted


# --- POST /v1/desktop/click_text -----------------------------------------


def _click_text(host: _Host, **body) -> tuple[int, dict]:
    handler = make_desktop_ocr_handlers(host.ctx()).click_text
    return _post(handler, "/v1/desktop/click_text", {"query": "Arena", **body})


def test_click_text_on_windows_clicks_the_centre_of_the_text_it_found(monkeypatch):
    host = _Host(monkeypatch, WINDOWS)
    status, answer = _click_text(host)
    assert status == 200
    assert host.clicks == [(155, 150, "left", False)]
    assert host.commands == []
    assert (answer["clicked"], answer["dry_run"], answer["click_tool"]) == (True, False, "user32")
    assert answer["target"] == {"x": 155, "y": 150, "position": "center", "offset_x": 0, "offset_y": 0}
    assert host.actions == 1


def test_click_text_on_windows_passes_the_position_the_offset_the_button_and_the_double_click(monkeypatch):
    host = _Host(monkeypatch, WINDOWS)
    status, answer = _click_text(host, target_position="left", offset_x=3, offset_y=-2, button="right", double=True)
    assert status == 200
    assert host.clicks == [(123, 148, "right", True)]
    assert answer["target"]["x"] == 123


def test_click_text_dry_run_on_windows_finds_the_point_and_does_not_click(monkeypatch):
    host = _Host(monkeypatch, WINDOWS)
    status, answer = _click_text(host, dry_run=True)
    assert status == 200
    assert (answer["clicked"], answer["dry_run"]) == (False, True)
    assert host.clicks == []
    assert host.actions == 0


def test_click_text_on_windows_reports_a_backend_error_as_500_and_counts_it(monkeypatch):
    host = _Host(monkeypatch, WINDOWS, backend_error=OSError("access denied"))
    status, answer = _click_text(host)
    assert status == 500
    assert answer == {"ok": False, "error": "Windows click failed: access denied"}
    assert host.errors == 1
    assert host.actions == 0


def test_click_text_with_xdotool_still_runs_the_command(monkeypatch):
    host = _Host(monkeypatch, XDOTOOL)
    status, answer = _click_text(host, button="middle", activate=False)
    assert status == 200
    assert answer["click_tool"] == "xdotool"
    assert "xdotool mousemove 155 150" in host.commands[0]
    assert "windowactivate" not in host.commands[0]
    assert host.commands[0].endswith("xdotool click  2")
    assert host.clicks == []


def test_click_text_with_no_tool_is_still_503_with_the_list(monkeypatch):
    host = _Host(monkeypatch, NOTHING)
    status, answer = _click_text(host)
    assert status == 503
    assert answer == {"ok": False, "error": NO_TOOL, "unavailable": ["ydotool", "xdotool"]}
    assert host.errors == 0


def test_click_text_reports_a_failed_command_as_500_and_counts_it(monkeypatch):
    host = _Host(monkeypatch, XDOTOOL, shell_answer={"ok": False, "stderr": "Can't open display"})
    status, answer = _click_text(host)
    assert status == 500
    assert answer == {"ok": False, "error": "Click failed (xdotool): Can't open display"}
    assert host.errors == 1
    assert host.actions == 0


# --- desktop.text_action with action "click" -----------------------------

def test_click_text_on_windows_answers_400_for_a_point_on_no_screen_and_counts_it(monkeypatch):
    """The text was found, the offset put the point outside every screen: the caller's mistake, like in desktop.click (#721)."""
    host = _Host(monkeypatch, WINDOWS, backend_error=PointNotOnScreen("the point (5155, 150) is on no screen"))
    status, answer = _click_text(host, offset_x=5000)
    assert status == 400
    assert answer == {"ok": False, "error": "the point (5155, 150) is on no screen"}
    assert host.clicks == [(5155, 150, "left", False)]
    assert (host.errors, host.actions) == (1, 0)


async def _resolved(**kwargs):
    return {"ok": True, "query": kwargs.get("query"), "best_match": MATCH, "matches": [MATCH],
            "target_window": {"id": "{win}", "title": "Arena Page"}}


def _text_action(monkeypatch, host: _Host, **body) -> tuple[int, dict]:
    monkeypatch.setattr(text_action, "resolve_text_window_target", _resolved)
    handler = make_desktop_text_action_handler(host.ctx())
    return _post(handler, "/v1/desktop/text_action", {"action": "click", "query": "Arena", **body})


def test_text_action_click_on_windows_clicks_through_the_native_backend(monkeypatch):
    host = _Host(monkeypatch, WINDOWS)
    status, answer = _text_action(monkeypatch, host, button="right", double=True, target_position="right", offset_x=1)
    assert status == 200
    assert host.clicks == [(191, 150, "right", True)]
    assert host.commands == []
    assert (answer["ok"], answer["clicked"], answer["click_tool"], answer["workflow_action"]) == (
        True, True, "user32", "click")
    assert answer["target"] == {"x": 191, "y": 150, "position": "right", "offset_x": 1, "offset_y": 0}
    assert host.actions == 1


def test_text_action_click_dry_run_on_windows_does_not_click(monkeypatch):
    host = _Host(monkeypatch, WINDOWS)
    status, answer = _text_action(monkeypatch, host, dry_run=True)
    assert status == 200
    assert answer["dry_run"] is True
    # The rehearsal says where the click would go: a caller checks that before asking for it.
    assert answer["target"] == {"x": 155, "y": 150, "position": "center", "offset_x": 0, "offset_y": 0}
    assert host.clicks == []
    assert host.actions == 0


def test_text_action_click_on_windows_reports_a_backend_error_as_500(monkeypatch):
    host = _Host(monkeypatch, WINDOWS, backend_error=OSError("access denied"))
    status, answer = _text_action(monkeypatch, host)
    assert status == 500
    assert answer["ok"] is False
    assert answer["error"] == "Windows click failed: access denied"
    assert "clicked" not in answer
    assert host.actions == 0


def test_text_action_click_on_windows_answers_400_for_a_point_on_no_screen_and_counts_it(monkeypatch):
    host = _Host(monkeypatch, WINDOWS, backend_error=PointNotOnScreen("the point (155, -4850) is on no screen"))
    status, answer = _text_action(monkeypatch, host, offset_y=-5000)
    assert status == 400
    assert (answer["ok"], answer["error"]) == (False, "the point (155, -4850) is on no screen")
    assert "clicked" not in answer
    assert host.clicks == [(155, -4850, "left", False)]
    assert (host.errors, host.actions) == (1, 0)


def test_text_action_click_with_xdotool_still_runs_the_command(monkeypatch):
    host = _Host(monkeypatch, XDOTOOL)
    status, answer = _text_action(monkeypatch, host, activate=False)
    assert status == 200
    assert answer["click_tool"] == "xdotool"
    assert "xdotool mousemove 155 150" in host.commands[0]
    assert "windowactivate" not in host.commands[0]
    assert host.clicks == []


def test_text_action_click_with_no_tool_is_503_and_not_a_success(monkeypatch):
    host = _Host(monkeypatch, NOTHING)
    status, answer = _text_action(monkeypatch, host)
    assert status == 503
    assert answer["ok"] is False
    assert answer["error"] == NO_TOOL
    assert answer["unavailable"] == ["ydotool", "xdotool"]


def test_text_action_click_reports_a_failed_command_as_500(monkeypatch):
    host = _Host(monkeypatch, XDOTOOL, shell_answer={"ok": False, "stderr": "Can't open display"})
    status, answer = _text_action(monkeypatch, host)
    assert status == 500
    assert answer["ok"] is False
    assert answer["error"] == "Click failed (xdotool): Can't open display"


# --- POST /v1/desktop/click keeps its answers ----------------------------


def _click(host: _Host, **body) -> tuple[int, dict]:
    handler = make_desktop_input_handlers(host.ctx())[0]
    return _post(handler, "/v1/desktop/click", body)


def test_desktop_click_on_windows_answers_as_before(monkeypatch):
    host = _Host(monkeypatch, WINDOWS)
    status, answer = _click(host, x=40, y=50, button="middle", double=True)
    assert status == 200
    assert answer == {"ok": True, "x": 40, "y": 50, "button": "middle", "double": True,
                      "tool": "user32", "backend": "windows"}
    assert host.clicks == [(40, 50, "middle", True)]
    assert host.commands == []


def test_desktop_click_on_windows_reports_a_backend_error_as_500_and_counts_it(monkeypatch):
    host = _Host(monkeypatch, WINDOWS, backend_error=OSError("access denied"))
    status, answer = _click(host, x=1, y=2)
    assert status == 500
    assert answer == {"ok": False, "error": "Windows click failed: access denied"}
    assert host.errors == 1


def test_desktop_click_with_xdotool_answers_as_before(monkeypatch):
    host = _Host(monkeypatch, XDOTOOL)
    status, answer = _click(host, x=40, y=50)
    assert status == 200
    assert answer == {"ok": True, "x": 40, "y": 50, "button": "left", "double": False, "tool": "xdotool"}
    assert "xdotool mousemove 40 50" in host.commands[0]
    assert "windowactivate" in host.commands[0]


def test_desktop_click_passes_activate_false_to_the_command(monkeypatch):
    host = _Host(monkeypatch, XDOTOOL)
    _click(host, x=40, y=50, activate=False)
    assert "windowactivate" not in host.commands[0]


def test_desktop_click_with_no_tool_is_503_and_is_not_counted_as_an_error(monkeypatch):
    host = _Host(monkeypatch, NOTHING)
    status, answer = _click(host, x=1, y=2)
    assert status == 503
    assert answer == {"ok": False, "error": NO_TOOL, "unavailable": ["ydotool", "xdotool"]}
    assert host.errors == 0


def test_desktop_click_reports_a_failed_command_as_500_and_counts_it(monkeypatch):
    host = _Host(monkeypatch, XDOTOOL, shell_answer={"ok": False, "stderr": "Can't open display"})
    status, answer = _click(host, x=1, y=2)
    assert status == 500
    assert answer == {"ok": False, "error": "Click failed (xdotool): Can't open display"}
    assert host.errors == 1
