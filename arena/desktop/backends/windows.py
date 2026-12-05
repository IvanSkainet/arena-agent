"""Windows backend for the desktop automation surface.

This module ships with v4.81.0. Before it, every helper in
``arena/desktop/*.py`` shelled out to ``spectacle`` / ``grim`` /
``scrot`` / ``xdotool`` / ``ydotool``, which meant every
``/v1/desktop/*`` endpoint returned ``"No screenshot tool
available"`` on Windows even though the Windows API surface
exposes everything natively via ``user32.dll`` + ``gdi32.dll``.

The module is stdlib-only (``ctypes``). ``Pillow`` is used
opportunistically for JPEG/WebP transforms; PNG output is
produced by hand-written BITMAPFILEHEADER + BITMAPINFOHEADER
so a minimal install still gets PNG-compatible bytes (in fact
we emit BMP under a ``.png`` extension only if Pillow is
missing — the caller can transcode).

Design notes:

* We never call ``AttachThreadInput`` between an elevated and
  a non-elevated thread. Windows blocks that transition and
  returns False silently. Instead, ``focus_window`` asks for the
  switch and, only when it is refused, presses Alt with a key inside
  before asking again: Alt releases the foreground lock, the key
  inside keeps menus closed (#683).
* ``MainWindowHandle`` from ``Get-Process`` lies for Delphi /
  Lazarus / LCL apps (Cheat Engine, Delphi installers,
  Rad Studio). The real user-facing window is a ``TCustomForm``
  or ``TFormMain`` window, not the top-level ``TApplication``
  frame. ``list_windows`` walks every visible top-level window
  regardless of process ``MainWindowHandle`` and returns the
  full set, so callers can pick the visible one.
* One coordinate space: physical pixels of the virtual desktop, for
  capture, window geometry and input alike. ``_win32_api`` declares the
  process DPI-aware on import to make that true on scaled displays (#513).
* Every function is a plain sync call. The caller wraps in
  ``run_in_executor`` where needed. Keeping the backend sync
  makes it easy to test on Windows without an asyncio loop.

v4.81.1: the ctypes signature declarations and the BMP helpers
were moved out into ``_win32_api.py`` so this file stays under
the 600-line "modular runtime" threshold enforced by
``tests/test_architecture_boundaries.py``.
"""
from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import sys
import threading
import time
from collections.abc import Generator
from typing import Any

from arena.desktop.backends import _win32_api as _api, windows_focus, windows_pointer

# Re-exported so `windows.py` keeps its public surface after #351 moved
# enumeration into a sibling module: callers, tests and the backend
# router all reach these through `backends.windows`.
from arena.desktop.backends._win32_windows import (  # noqa: F401
    _SHELL_WINDOW_CLASSES,
    DWMWA_EXTENDED_FRAME_BOUNDS,
    _best_window_geometry,
    _child_window_candidates,
    _client_rect_geometry,
    _describe_window,
    _enumerate_windows,
    _geometry_area,
    _is_untitled_shell_window,
    _rect_to_geometry,
    _select_best_visual_child,
    _window_rect_geometry,
    _window_text,
    list_windows,
    list_windows_with_foreground,
)

# `ctypes.get_last_error` is Windows-only; alias through Any so the guarded
# call does not read as a missing attribute on Linux checkouts.
_ct: Any = ctypes

_IS_WINDOWS = sys.platform == "win32"

# Re-exported for callers/tests that historically imported these
# names directly from this module.
user32 = _api.user32
gdi32 = _api.gdi32
kernel32 = _api.kernel32
dwmapi = _api.dwmapi
VK_MAP = _api.VK_MAP

SW_RESTORE = _api.SW_RESTORE
SW_SHOW = _api.SW_SHOW
SWP_SHOWWINDOW = _api.SWP_SHOWWINDOW
MOUSEEVENTF_LEFTDOWN = _api.MOUSEEVENTF_LEFTDOWN
MOUSEEVENTF_LEFTUP = _api.MOUSEEVENTF_LEFTUP
MOUSEEVENTF_RIGHTDOWN = _api.MOUSEEVENTF_RIGHTDOWN
MOUSEEVENTF_RIGHTUP = _api.MOUSEEVENTF_RIGHTUP
MOUSEEVENTF_MIDDLEDOWN = _api.MOUSEEVENTF_MIDDLEDOWN
MOUSEEVENTF_MIDDLEUP = _api.MOUSEEVENTF_MIDDLEUP
KEYEVENTF_KEYUP = _api.KEYEVENTF_KEYUP
KEYEVENTF_UNICODE = _api.KEYEVENTF_UNICODE
SM_XVIRTUALSCREEN = _api.SM_XVIRTUALSCREEN
SM_YVIRTUALSCREEN = _api.SM_YVIRTUALSCREEN
SM_CXVIRTUALSCREEN = _api.SM_CXVIRTUALSCREEN
SM_CYVIRTUALSCREEN = _api.SM_CYVIRTUALSCREEN
SRCCOPY = _api.SRCCOPY

# Backwards-compat re-exports for the pre-v4.81.1 layout, where the
# BMP fallback encoder lived in this module. Some tests import them
# from here directly.
_hbitmap_to_png_bytes = _api.hbitmap_to_png_bytes
_raw_bgra_to_bmp = _api.raw_bgra_to_bmp


def is_available() -> bool:
    """Whether this backend can run in the current process.

    Returns True only on native Windows Python. This is
    checked at import time in the router; callers can
    short-circuit if not available and fall back to the
    Linux dispatch.
    """
    return _IS_WINDOWS


# ---------------------------------------------------------------------------
# Screen metrics
# ---------------------------------------------------------------------------
def virtual_screen_rect() -> tuple[int, int, int, int]:
    """Return (x, y, width, height) of the virtual desktop, in physical pixels."""
    if not _IS_WINDOWS:
        raise NotImplementedError("windows backend not available on this platform")
    x = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    y = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    w = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
    h = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
    return (x, y, w, h)


# ---------------------------------------------------------------------------
# Screenshot
# ---------------------------------------------------------------------------
def capture_screenshot(
    *,
    region_x: int | float | str | None = None,
    region_y: int | float | str | None = None,
    region_width: int | float | str | None = None,
    region_height: int | float | str | None = None,
) -> bytes:
    """Capture the virtual desktop (or a subregion) and return PNG bytes.

    Uses BitBlt from the desktop DC into a compatible DC. If
    Pillow is available the buffer is transcoded to PNG, else
    BMP bytes are returned (still a valid image, callers can
    detect via magic bytes).
    """
    if not _IS_WINDOWS:
        raise NotImplementedError("windows backend not available on this platform")

    vx, vy, vw, vh = virtual_screen_rect()
    if region_x is not None and region_y is not None and region_width and region_height:
        x, y = int(region_x), int(region_y)
        w, h = int(region_width), int(region_height)
    else:
        x, y, w, h = vx, vy, vw, vh

    if w <= 0 or h <= 0:
        raise ValueError(f"invalid capture region: {w}x{h}")

    hwnd_desktop = user32.GetDesktopWindow()
    hdc_screen = user32.GetDC(hwnd_desktop)
    hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
    try:
        gdi32.SelectObject(hdc_mem, hbmp)
        ok = gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, x, y, SRCCOPY)
        if not ok:
            raise OSError(f"BitBlt failed: LastError={_ct.get_last_error()}")
        return _api.hbitmap_to_png_bytes(hbmp, w, h)
    finally:
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(hwnd_desktop, hdc_screen)




def get_active_window() -> dict[str, Any] | None:
    """Return the currently-focused window, or None if none."""
    if not _IS_WINDOWS:
        raise NotImplementedError("windows backend not available on this platform")
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    for w in list_windows(visible_only=False):
        if int(w["id"]) == int(hwnd):
            return w
    title_buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, title_buf, 512)
    return {"id": str(hwnd), "title": title_buf.value, "active": True}


# ---------------------------------------------------------------------------
# Window discovery
# ---------------------------------------------------------------------------
def find_main_window_for_pid(pid: int) -> dict[str, Any] | None:
    """Return the best visible top-level window for a given PID.

    Delphi / Lazarus / LCL apps (Cheat Engine, most RAD-Studio
    installers) expose ``MainWindowHandle`` from Get-Process as
    a hidden ``TApplication`` frame at (-32000, -32000). The
    real user-facing form is a ``TCustomForm`` or ``TFormMain``
    that gets a distinct HWND.

    Heuristic: from all visible top-level windows owned by
    ``pid``, prefer the one whose geometry is on-screen AND
    has a non-empty title. Fall back to largest visible one.
    """
    if not _IS_WINDOWS:
        raise NotImplementedError("windows backend not available on this platform")
    candidates = [w for w in list_windows(visible_only=True) if w["pid"] == pid]
    if not candidates:
        return None
    on_screen = [
        w for w in candidates
        if w["geometry"]["x"] > -30000 and w["geometry"]["y"] > -30000
        and w["geometry"]["width"] > 20 and w["geometry"]["height"] > 20
    ]
    with_title = [w for w in on_screen if w["title"].strip()]
    if with_title:
        with_title.sort(key=lambda w: -(w["geometry"]["width"] * w["geometry"]["height"]))
        return with_title[0]
    if on_screen:
        on_screen.sort(key=lambda w: -(w["geometry"]["width"] * w["geometry"]["height"]))
        return on_screen[0]
    candidates.sort(key=lambda w: -(w["geometry"]["width"] * w["geometry"]["height"]))
    return candidates[0]


def find_window_by_title(needle: str, *, exact: bool = False) -> dict[str, Any] | None:
    """Find a visible top-level window whose title matches ``needle``."""
    if not _IS_WINDOWS:
        raise NotImplementedError("windows backend not available on this platform")
    needle_l = needle.lower()
    for w in list_windows(visible_only=True):
        title = w.get("title") or ""
        if exact and title == needle:
            return w
        if not exact and needle_l in title.lower():
            return w
    return None


# ---------------------------------------------------------------------------
# Window focus / geometry
# ---------------------------------------------------------------------------
def focus_window(hwnd: int) -> bool:
    """Bring ``hwnd`` to the foreground, restoring it if minimized."""
    # A window that is in front already is left alone. Otherwise the
    # switch is requested as it is, and only when the system refuses it
    # (the foreground lock) is Alt pressed, with a key inside so that no
    # menu opens (#683). See `windows_focus`.
    if not _IS_WINDOWS:
        raise NotImplementedError("windows backend not available on this platform")
    return windows_focus.take_foreground(user32, hwnd)


def move_window(hwnd: int, x: int, y: int, w: int, h: int) -> bool:
    """Move/resize a top-level window and make it visible."""
    if not _IS_WINDOWS:
        raise NotImplementedError("windows backend not available on this platform")
    hwnd_p = wt.HWND(hwnd)
    if not user32.IsWindow(hwnd_p):
        return False
    return bool(user32.SetWindowPos(hwnd_p, wt.HWND(0), x, y, w, h, SWP_SHOWWINDOW))


# ---------------------------------------------------------------------------
# Mouse input
# ---------------------------------------------------------------------------
_click_cancel = threading.local()
_BEFORE_THE_PRESS = "before the press"
_SECOND_CLICK_SKIPPED = "after the first click; the second click was not made"


class ClickCancelled(RuntimeError):
    """The request behind a Windows click was cancelled, so the next move or press was not made (#722)."""


class ClickCancel:
    """What the caller of a click holds to call it off: once `cancel()` has returned, no press is started (#722)."""

    def __init__(self) -> None:
        """Not cancelled, and nothing being sent."""
        # Re-entrant: the thread that is sending an event may itself be the one that cancels.
        self._lock = threading.RLock()
        self._cancelled = False

    def cancel(self) -> None:
        """Call the click off; waits for an event that is being sent right now, which was sent before the cancellation."""
        with self._lock:
            self._cancelled = True

    def raise_if_cancelled(self, stage: str) -> None:
        """Raise `ClickCancelled` naming `stage` if the click has been called off."""
        if self._cancelled:
            raise ClickCancelled(f"Windows click cancelled {stage}")

    @contextlib.contextmanager
    def unless_cancelled(self, stage: str) -> Generator[None, None, None]:
        """Run the body with `cancel()` held off, or raise `ClickCancelled` if it has returned already."""
        # One lock around the look and the event: a look alone leaves a moment
        # after it in which the caller is told "cancelled" and the press follows
        # (review of #740).
        with self._lock:
            self.raise_if_cancelled(stage)
            yield


@contextlib.contextmanager
def click_cancel_scope(cancel: ClickCancel | None) -> Generator[None, None, None]:
    """Bind `cancel` to `click()` calls in this thread; the previous binding returns on exit (#722)."""
    prev = getattr(_click_cancel, "current", None)
    _click_cancel.current = cancel
    try:
        yield
    finally:
        # Executor threads are reused: a cancellation left behind would stop a later caller's click.
        _click_cancel.current = prev


def _cancel_of_this_call() -> ClickCancel:
    """The `ClickCancel` bound to this thread, or one nobody holds."""
    return getattr(_click_cancel, "current", None) or ClickCancel()


def _press_and_release(buttons: tuple[int, int], point: tuple[int, int], when: str, unless: str) -> None:
    """One press and its release, no press if cancelled (`unless` says where); `OSError` after the release if the pointer left `point` (#721)."""
    down, up = buttons
    with _cancel_of_this_call().unless_cancelled(unless):
        user32.mouse_event(down, 0, 0, 0, None)
    try:
        time.sleep(0.03)
        windows_pointer.require_pointer_stayed(user32, point, when)
    finally:
        # Whatever the look found, a button that went down comes up.
        user32.mouse_event(up, 0, 0, 0, None)


_CLICK_EVENTS = {
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


def click(x: int | float | str, y: int | float | str, *, button: str = "left", double: bool = False) -> None:
    """Send a synthetic mouse click at absolute screen coords (physical pixels); an error and no press if the pointer is not there (#721)."""
    if not _IS_WINDOWS:
        raise NotImplementedError("windows backend not available on this platform")
    # #721: no press unless the pointer is on the point, and still on it after
    # the pause (a hand on the mouse moves it too). The pointer is looked at
    # again before each later event, and the error says what was sent by then.
    point = (int(x), int(y))
    # A look only, no lock: the move settles over a few frames, `cancel()` runs
    # on the event loop and would wait for all of them. A press is what must
    # not follow a cancellation; that has the lock, in `_press_and_release`.
    _cancel_of_this_call().raise_if_cancelled("before moving the pointer")
    windows_pointer.put_pointer(user32, *point)
    time.sleep(0.03)
    windows_pointer.require_pointer_at(user32, *point)

    buttons = _CLICK_EVENTS.get(button, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))
    if not double:
        _press_and_release(buttons, point, "when the button came up", _BEFORE_THE_PRESS)
        return
    _press_and_release(buttons, point, "when the button came up; the second click was not made", _BEFORE_THE_PRESS)
    time.sleep(0.05)
    windows_pointer.require_pointer_stayed(user32, point, _SECOND_CLICK_SKIPPED)
    _press_and_release(buttons, point, "when the button came up for the second click", _SECOND_CLICK_SKIPPED)


def mouse_move(x: int | float | str, y: int | float | str) -> None:
    """Move the cursor to absolute screen coords (physical pixels); `OSError` if it did not get there (#721)."""
    if not _IS_WINDOWS:
        raise NotImplementedError("windows backend not available on this platform")
    windows_pointer.put_pointer(user32, int(x), int(y))


def cursor_position() -> tuple[int, int]:
    """Return the current cursor position as (x, y)."""
    if not _IS_WINDOWS:
        raise NotImplementedError("windows backend not available on this platform")
    p = wt.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return (p.x, p.y)


# ---------------------------------------------------------------------------
# Keyboard input
# ---------------------------------------------------------------------------
def type_text(text: str, *, delay_ms: int = 5) -> None:
    """Type unicode text into the currently-focused window."""
    if not _IS_WINDOWS:
        raise NotImplementedError("windows backend not available on this platform")
    # Through SendInput, whose scan-code field is a WORD. `keybd_event` takes a
    # BYTE there, and the low byte of a code point is another character (#681).
    from arena.desktop.backends import windows_input, windows_typing

    windows_typing.type_text(windows_input.system_user32(), text, delay_ms)


def key(name: str, *, modifiers: list[str] | None = None) -> bool:
    """Press a named virtual key with optional modifiers."""
    if not _IS_WINDOWS:
        raise NotImplementedError("windows backend not available on this platform")
    name_l = (name or "").lower().strip()
    if not name_l:
        return False
    modifiers = [m.lower().strip() for m in (modifiers or [])]

    if name_l in VK_MAP:
        vk = VK_MAP[name_l]
    elif len(name_l) == 1:
        vks = user32.VkKeyScanW(ctypes.c_wchar(name_l))
        if vks == -1:
            return False
        vk = vks & 0xFF
    else:
        return False

    mod_codes = [VK_MAP[m] for m in modifiers if m in VK_MAP]
    for mc in mod_codes:
        user32.keybd_event(mc, 0, 0, None)
    user32.keybd_event(vk, 0, 0, None)
    time.sleep(0.03)
    user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, None)
    for mc in reversed(mod_codes):
        user32.keybd_event(mc, 0, KEYEVENTF_KEYUP, None)
    return True


# ---------------------------------------------------------------------------
# Convenience wrappers used by dispatch layer
# ---------------------------------------------------------------------------
def sync_click_and_verify(
    x: int, y: int, *, button: str = "left", double: bool = False,
    focus_hwnd: int | None = None,
) -> dict[str, Any]:
    """Click at (x, y) after optionally focusing a target window."""
    if not _IS_WINDOWS:
        return {"ok": False, "error": "windows backend not available"}
    focused = None
    if focus_hwnd is not None:
        focused = focus_window(focus_hwnd)
        time.sleep(0.15)
    click(x, y, button=button, double=double)
    return {
        "ok": True,
        "backend": "windows",
        "tool": "user32",
        "focused_hwnd": focus_hwnd if focused else None,
        "x": x,
        "y": y,
        "button": button,
        "double": double,
    }
