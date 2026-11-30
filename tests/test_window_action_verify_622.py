"""#622: on Windows a moved window is checked against the rectangle that was set."""
from __future__ import annotations

import asyncio
import ctypes
import subprocess  # nosec B404 -- fixed argv, no shell: the process that owns the test's window
import sys
import types

import pytest

from arena.desktop import window_action
from arena.desktop.backends import _win32_windows

_WIN_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows")

# The numbers of the report: asked for 0,0 1600x940; the listing then showed
# the visible frame, 10 px inside on the left, the right and the bottom.
ASKED = {"x": 0, "y": 0, "width": 1600, "height": 940}
VISIBLE = {"x": 10, "y": 0, "width": 1580, "height": 930}
HWND = 4242
# The same window maximized: what a listing shows, and its outer rectangle.
SCREEN = {"x": 0, "y": 0, "width": 2560, "height": 1400}
SCREEN_OUTER = {"x": -10, "y": -10, "width": 2580, "height": 1420}


async def _no_tools(cmd, timeout=10):
    return {"ok": False, "stdout": "", "stderr": "", "exit_code": 127}


def _listed(geometry: dict) -> dict:
    return {"ok": True, "windows": [{"id": str(HWND), "title": "game", "geometry": geometry}], "displays": []}


class _User32:
    """Enough of user32 for the move: the window takes the rectangle it is given, or keeps its own."""

    def __init__(self, outer: dict, obeys: bool = True):
        self.outer = dict(outer)
        self.obeys = obeys

    def IsWindow(self, hwnd):
        return hwnd == HWND

    def GetWindowRect(self, hwnd, ref):
        rect = ref._obj
        rect.left, rect.top = self.outer["x"], self.outer["y"]
        rect.right, rect.bottom = self.outer["x"] + self.outer["width"], self.outer["y"] + self.outer["height"]
        return 1

    def SetWindowPos(self, hwnd, after, *rectangle_and_flags):
        x, y, width, height, _flags = rectangle_and_flags
        if self.obeys:
            self.outer = {"x": x, "y": y, "width": width, "height": height}
        return 1

    def ShowWindow(self, hwnd, how):
        # Maximize: the window fills the screen, or stays as it was.
        if self.obeys and how == 3:
            self.outer = dict(SCREEN_OUTER)
        return 1


@pytest.fixture(name="windows")
def _windows(monkeypatch):
    """Windows as the action sees it: user32, a listing with the visible frame, and the outer rectangle."""
    def install(user32: _User32, outer_readable: bool = True, listed_after: dict | None = None):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(user32=user32), raising=False)
        listings = [VISIBLE, listed_after or VISIBLE]

        async def listing(**_kwargs):
            return _listed(listings.pop(0))

        async def no_wait(_seconds):
            return None

        monkeypatch.setattr(window_action, "list_desktop_windows", listing)
        # The wait before the second listing: no clock in these tests.
        monkeypatch.setattr(window_action.asyncio, "sleep", no_wait)
        outer = (lambda hwnd: dict(user32.outer)) if outer_readable else (lambda hwnd: None)
        monkeypatch.setattr(_win32_windows, "outer_window_geometry", outer)
        return user32
    return install


def _act(action: str, **asked) -> dict:
    return asyncio.run(window_action.perform_window_action(
        action, target_id=str(HWND), verify_timeout_ms=0, desktop_exec=_no_tools,
        detect_env=lambda: {"has_win32_windows": True}, kwin_windows_via_script=None, **asked))


def _move(**asked) -> dict:
    return _act("move_resize", **asked)


def test_a_window_that_is_where_it_was_put_is_reported_as_moved(windows):
    windows(_User32({"x": 300, "y": 200, "width": 800, "height": 600}))
    result = _move(**ASKED)
    assert (result["ok"], result["verified"], result["tool"]) == (True, True, "windows_user32")
    assert result["window_rect"] == ASKED
    assert result["after"]["geometry"] == VISIBLE, "the listing still reports the visible frame"


def test_a_window_that_did_not_take_the_rectangle_is_reported_as_not_moved(windows):
    stayed = {"x": 300, "y": 200, "width": 800, "height": 600}
    windows(_User32(stayed, obeys=False))
    result = _move(**ASKED)
    assert (result["ok"], result["verified"]) == (False, False)
    assert result["window_rect"] == stayed


def test_only_what_was_asked_for_is_compared(windows):
    windows(_User32({"x": 300, "y": 200, "width": 800, "height": 600}))
    result = _move(width=1600, height=940)
    assert (result["ok"], result["verified"]) == (True, True)
    assert result["window_rect"] == {"x": 300, "y": 200, "width": 1600, "height": 940}


def test_without_the_outer_rectangle_the_listing_is_what_is_compared(windows):
    """As before this change: the visible frame is not what was asked for, and the answer says so."""
    windows(_User32({"x": 300, "y": 200, "width": 800, "height": 600}), outer_readable=False)
    result = _move(**ASKED)
    assert (result["ok"], result["verified"], result["window_rect"]) == (False, False, None)


def test_the_whole_answer_of_a_move(windows):
    """Every field, by name: the answer was reflowed in this change and a renamed key would be silent."""
    windows(_User32({"x": 300, "y": 200, "width": 800, "height": 600}))
    listed = {"id": str(HWND), "title": "game", "geometry": VISIBLE}

    assert _move(**ASKED) == {
        "ok": True, "action": "move_resize", "effective_action": "move_resize",
        "target_id": str(HWND), "title_contains": "", "target_title": "", "tool": "windows_user32",
        "before": listed, "after": listed, "verified": True, "window_rect": ASKED,
        "backend_detail": {"ok": True, "exit_code": 0, "stdout": "", "stderr": ""},
        "planned_geometry": None, "source_display": None, "target_display": None,
    }


def test_a_move_that_is_not_verified_reads_no_rectangle(windows):
    windows(_User32({"x": 300, "y": 200, "width": 800, "height": 600}))
    result = _move(verify=False, **ASKED)

    assert (result["ok"], result["verified"], result["after"]) == (True, None, None)
    assert result["window_rect"] is None


def test_a_planned_action_reports_its_plan(windows, monkeypatch):
    """`center` and its kind compute the rectangle; the answer carries it and the two displays."""
    windows(_User32({"x": 300, "y": 200, "width": 800, "height": 600}))
    planned = {"x": 100, "y": 50, "width": 800, "height": 600}
    plan = {"ok": True, **planned, "source_display": {"name": "left"}, "target_display": {"name": "right"}}
    monkeypatch.setattr(window_action, "plan_window_action_geometry", lambda action, **_kwargs: plan)

    result = asyncio.run(window_action.perform_window_action(
        "center", target_id=str(HWND), verify_timeout_ms=0, desktop_exec=_no_tools,
        detect_env=lambda: {"has_win32_windows": True}, kwin_windows_via_script=None))

    assert (result["action"], result["effective_action"]) == ("center", "move_resize")
    assert (result["ok"], result["verified"]) == (True, True)
    assert result["window_rect"] == planned
    assert result["planned_geometry"] == planned
    assert result["source_display"] == {"name": "left"}
    assert result["target_display"] == {"name": "right"}


# Found in the review of #648. Every check but the one with numbers compares
# the listing before with the listing after; with the outer rectangle in place
# of the second one, a window that had not changed read as one that grew.

def test_a_maximize_that_did_nothing_is_reported_as_not_applied(windows):
    windows(_User32(ASKED, obeys=False))
    result = _act("maximize")
    assert (result["ok"], result["verified"], result["window_rect"]) == (False, False, None)


def test_a_maximize_that_happened_is_seen_in_the_listing(windows):
    windows(_User32(ASKED), listed_after=SCREEN)
    result = _act("maximize")
    assert (result["ok"], result["verified"], result["window_rect"]) == (True, True, None)
    assert result["after"]["geometry"] == SCREEN


@pytest.mark.parametrize("action", ["move", "resize", "move_resize"])
def test_a_move_with_no_numbers_changes_nothing_and_says_so(windows, action):
    windows(_User32(ASKED))
    result = _act(action)
    assert (result["ok"], result["verified"], result["window_rect"]) == (False, False, None)


ONE_NUMBER = [(0, None, None, None), (None, 0, None, None), (None, None, 1600, None), (None, None, None, 940)]


@pytest.mark.parametrize("asked", ONE_NUMBER)
def test_one_number_is_enough_to_read_the_outer_rectangle(monkeypatch, asked):
    monkeypatch.setattr(_win32_windows, "outer_window_geometry", lambda hwnd: dict(ASKED))
    for action in ("move", "resize", "move_resize"):
        assert window_action._rect_the_backend_set("windows_user32", str(HWND), action, asked) == ASKED


NO_RECTANGLE = ["maximize", "fullscreen", "restore", "unmaximize", "unfullscreen", "minimize", "close"]


@pytest.mark.parametrize("action", NO_RECTANGLE)
def test_an_action_that_sets_no_rectangle_reads_none(monkeypatch, action):
    monkeypatch.setattr(_win32_windows, "outer_window_geometry", lambda hwnd: dict(ASKED))
    assert window_action._rect_the_backend_set("windows_user32", str(HWND), action, (0, 0, 1600, 940)) is None


def test_other_backends_are_compared_with_their_listing(monkeypatch):
    monkeypatch.setattr(_win32_windows, "outer_window_geometry", lambda hwnd: dict(ASKED))
    numbers = (0, 0, 1600, 940)
    assert window_action._rect_the_backend_set("wmctrl", str(HWND), "move_resize", numbers) is None
    assert window_action._rect_the_backend_set("kwin_window_action", "{editor}", "move_resize", numbers) is None


def test_a_window_id_that_is_not_a_number_has_no_outer_rectangle():
    assert window_action._rect_the_backend_set("windows_user32", "{editor}", "move_resize", (0, 0, 1600, 940)) is None


def test_a_listed_window_keeps_everything_but_its_geometry():
    listed = {"id": "1", "title": "game", "geometry": VISIBLE}
    assert window_action._with_geometry(listed, ASKED) == {"id": "1", "title": "game", "geometry": ASKED}
    assert listed["geometry"] == VISIBLE, "the listing itself is not changed"
    assert window_action._with_geometry(listed, None) is listed
    assert window_action._with_geometry(None, ASKED) is None


def test_the_outer_rectangle_is_read_with_get_window_rect(monkeypatch):
    monkeypatch.setattr(_win32_windows, "_IS_WINDOWS", True)
    monkeypatch.setattr(_win32_windows, "user32", _User32(ASKED))
    assert _win32_windows.outer_window_geometry(HWND) == ASKED


def test_the_outer_rectangle_is_none_when_the_call_fails(monkeypatch):
    monkeypatch.setattr(_win32_windows, "_IS_WINDOWS", True)
    monkeypatch.setattr(_win32_windows, "user32", types.SimpleNamespace(GetWindowRect=lambda hwnd, ref: 0))
    assert _win32_windows.outer_window_geometry(HWND) is None


@pytest.mark.skipif(sys.platform == "win32", reason="the answer off Windows")
def test_there_is_no_outer_rectangle_off_windows():
    assert _win32_windows.outer_window_geometry(HWND) is None


# --- a real window, on Windows only ---------------------------------------

LIVE_ASKED = {"x": 40, "y": 60, "width": 700, "height": 400}

# The window lives in a process of its own, which answers its messages. A
# window made by the test's own thread hangs the listing: `GetWindowText` for
# a window of the same process sends it a message, and the thread that would
# answer is the one waiting for the listing (the first version of this test
# did that, and the test worker was killed by the time limit).
WINDOW_OWNER = """
import ctypes, ctypes.wintypes as wt
user32 = ctypes.WinDLL("user32", use_last_error=True)
INT = ctypes.c_int
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, INT, INT, INT, INT, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
user32.CreateWindowExW.restype = wt.HWND
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
# WS_OVERLAPPEDWINDOW | WS_VISIBLE: a top-level window with a resize border.
STYLE = 0x00CF0000 | 0x10000000
hwnd = user32.CreateWindowExW(0, "STATIC", "arena-agent test 622", STYLE, 120, 120, 500, 300, None, None, None, None)
print(int(hwnd or 0), ctypes.get_last_error(), flush=True)
message = wt.MSG()
while hwnd and user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
    user32.DispatchMessageW(ctypes.byref(message))
"""


@pytest.fixture(name="real_window")
def _real_window():
    """A top-level window with a resize border, in a process that answers its messages."""
    command = [sys.executable, "-c", WINDOW_OWNER]
    # nosemgrep: dangerous-subprocess-use-audit -- fixed argv (this interpreter, WINDOW_OWNER), no shell, no input
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as owner:  # nosec B603 -- fixed argv, no shell
        try:
            hwnd, error = (int(word) for word in owner.stdout.readline().split())
            if not hwnd:
                pytest.skip(f"this session cannot create a window (error {error})")
            yield hwnd
        finally:
            owner.kill()


def _live_move(hwnd: int) -> dict:
    return asyncio.run(window_action.perform_window_action(
        "move_resize", target_id=str(hwnd), verify_timeout_ms=300, desktop_exec=_no_tools,
        detect_env=lambda: {"has_win32_windows": True}, kwin_windows_via_script=None, **LIVE_ASKED))


@_WIN_ONLY
@pytest.mark.timeout(60)
def test_live_a_real_window_that_was_moved_is_reported_as_moved(real_window):
    result = _live_move(real_window)
    assert result["tool"] == "windows_user32"
    assert result["window_rect"] == LIVE_ASKED, "SetWindowPos sets, and GetWindowRect reads, the outer rectangle"
    assert result["after"] is not None, "the window is in the listing"
    assert (result["ok"], result["verified"]) == (True, True), result["after"]


@_WIN_ONLY
@pytest.mark.timeout(60)
def test_live_the_listing_of_that_window_is_not_what_was_asked_for(real_window):
    """The defect, on a host that draws an invisible border: the old comparison says "not moved"."""
    result = _live_move(real_window)
    listed = result["after"]["geometry"]
    if listed == LIVE_ASKED:
        pytest.skip(f"no invisible border here: the listing reports {listed} ({result['after'].get('geometry_source')})")
    assert window_action._verify_action("move_resize", result["before"], result["after"], **LIVE_ASKED) is False
    assert result["ok"] is True
