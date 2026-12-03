# Bringing a window to the front on Windows (#683).
#
# `focus_window` used to press and release Alt before every switch, to get
# past the rule that lets only some programs change the window in front. A
# lone Alt is also what puts a menu bar into keyboard mode. When the target
# was in front already, the Alt went to the target itself: its first menu was
# left highlighted and the text typed next went to the menu.
#
# Now a key is sent only when the system refused the switch, and then Alt is
# never alone: a key that means nothing is pressed while Alt is held, which is
# what tells a window that this Alt was not a request for the menu.
"""Bring a window to the front on Windows without leaving a menu open."""
from __future__ import annotations

import ctypes.wintypes as wt
import time
from typing import Any

from arena.desktop.backends import _win32_api as _api

VK_MENU = 0x12
#: "Unassigned" in the table of virtual-key codes: no program has a meaning for it.
VK_NO_MEANING = 0xE8


def _in_front(user32: Any, hwnd: int) -> bool:
    return (user32.GetForegroundWindow() or 0) == hwnd


def _ask(user32: Any, handle: Any) -> None:
    user32.BringWindowToTop(handle)
    user32.SetForegroundWindow(handle)
    time.sleep(0.05)


def _alt_with_a_key_inside(user32: Any) -> None:
    user32.keybd_event(VK_MENU, 0, 0, None)
    user32.keybd_event(VK_NO_MEANING, 0, 0, None)
    user32.keybd_event(VK_NO_MEANING, 0, _api.KEYEVENTF_KEYUP, None)
    user32.keybd_event(VK_MENU, 0, _api.KEYEVENTF_KEYUP, None)


def take_foreground(user32: Any, hwnd: int) -> bool:
    """Put ``hwnd`` in front, restoring it if minimized. No key is sent when none is needed."""
    handle = wt.HWND(hwnd)
    if not user32.IsWindow(handle):
        return False
    if user32.IsIconic(handle):
        user32.ShowWindow(handle, _api.SW_RESTORE)
        time.sleep(0.1)
    else:
        user32.ShowWindow(handle, _api.SW_SHOW)
    if _in_front(user32, hwnd):
        return True
    # The answer of a request is not believed, the first time or the second:
    # the system can say yes and only flash the taskbar button. Who is in
    # front decides, because that is where the keys typed next will go.
    _ask(user32, handle)
    if _in_front(user32, hwnd):
        return True
    _alt_with_a_key_inside(user32)
    time.sleep(0.03)
    _ask(user32, handle)
    return _in_front(user32, hwnd)
