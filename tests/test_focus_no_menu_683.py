"""Bringing a window to the front on Windows must not leave a menu open (#683)."""
# `focus_window` pressed and released Alt before every switch. A lone Alt is what puts a window's menu bar into
# keyboard mode, so text typed after a focus call went to the menu. `_Desktop` stands in for `user32` and models
# the two things the defect is made of: which window is in front, and what a lone Alt does to it.
from __future__ import annotations

import pytest

from arena.desktop.backends import windows

ALT, NO_MEANING, UP = 0x12, 0xE8, 0x0002
TARGET, OTHER = 10, 20


class _Keyboard:
    """Every key event, and whether a released Alt was a lone one."""

    def __init__(self):
        self.keys: list = []
        self.alt_pressed_ever = False
        self._window = None    # the window in front when Alt went down
        self._lone = False     # Alt is down and no other key has been pressed since

    def event(self, key, flags, front):
        """Record one event; return the window a lone Alt has just been completed for, else None."""
        self.keys.append((key, flags))
        if key != ALT:
            self._lone = False
        elif not flags & UP:
            self.alt_pressed_ever, self._window, self._lone = True, front, True
        elif self._lone:
            self._lone = False
            return self._window
        return None


class _Desktop:
    """`lock`: "open" lets any switch through, "until alt" only after Alt was pressed, "closed" never."""

    def __init__(self, front, lock="open"):
        self.front, self.lock = front, lock
        self.minimized: set = set()
        self.answer = None     # what SetForegroundWindow says whatever it did; None: the truth
        self.menu: set = set()
        self.calls: list = []
        self._keyboard = _Keyboard()

    @property
    def keys(self):
        return self._keyboard.keys

    def IsWindow(self, handle):  # noqa: N802
        return handle.value in (TARGET, OTHER)

    def IsIconic(self, handle):  # noqa: N802
        return handle.value in self.minimized

    def ShowWindow(self, handle, command):  # noqa: N802
        self.calls.append(("ShowWindow", handle.value, command))
        if command == 9:
            self.minimized.discard(handle.value)
        return 1

    def GetForegroundWindow(self):  # noqa: N802
        return self.front

    def BringWindowToTop(self, handle):  # noqa: N802
        self.calls.append(("BringWindowToTop", handle.value))
        return 1

    def SetForegroundWindow(self, handle):  # noqa: N802
        self.calls.append(("SetForegroundWindow", handle.value))
        allowed = self.lock == "open" or (self.lock == "until alt" and self._keyboard.alt_pressed_ever)
        if allowed and self.front != handle.value:
            self.menu.discard(self.front)   # a window that leaves the front leaves its menu
            self.front = handle.value
        return int(allowed if self.answer is None else self.answer)

    def keybd_event(self, key, *rest):
        _scan, flags, _extra = rest    # the real function takes exactly four arguments
        window = self._keyboard.event(key, flags, self.front)
        if window is not None and window == self.front:
            self.menu ^= {window}      # a lone Alt: the menu bar of the window in front, on or off

    def asked(self):
        return [call for call in self.calls if call[0] == "SetForegroundWindow"]


@pytest.fixture(name="focus")
def _focus(monkeypatch):
    slept: list = []
    monkeypatch.setattr(windows, "_IS_WINDOWS", True)
    monkeypatch.setattr("time.sleep", slept.append)

    def call(desktop, hwnd=TARGET):
        monkeypatch.setattr(windows, "user32", desktop)
        return windows.focus_window(hwnd)

    call.slept = slept
    return call


@pytest.mark.parametrize("lock", ["open", "until alt", "closed"])
@pytest.mark.parametrize("front", [TARGET, OTHER, None])
def test_no_window_is_left_with_a_menu(focus, front, lock):
    desktop = _Desktop(front, lock)
    focus(desktop)
    assert desktop.menu == set(), f"a menu is active in window {desktop.menu} after the focus call"
    pressed = [key for key, flags in desktop.keys if not flags & UP]
    released = [key for key, flags in desktop.keys if flags & UP]
    assert sorted(pressed) == sorted(released), "a key was left held"


@pytest.mark.parametrize("lock", ["open", "until alt", "closed"])
def test_a_window_already_in_front_gets_no_key_and_no_switch(focus, lock):
    desktop = _Desktop(TARGET, lock)
    assert focus(desktop) is True
    assert desktop.keys == []
    assert desktop.asked() == []
    assert focus.slept == []


def test_a_switch_the_system_allows_needs_no_key(focus):
    desktop = _Desktop(OTHER, "open")
    assert focus(desktop) is True
    assert desktop.front == TARGET
    assert desktop.keys == []
    assert desktop.asked() == [("SetForegroundWindow", TARGET)]
    assert ("BringWindowToTop", TARGET) in desktop.calls


def test_a_refused_switch_is_asked_again_after_alt_with_a_key_inside(focus):
    desktop = _Desktop(OTHER, "until alt")
    assert focus(desktop) is True
    assert desktop.front == TARGET
    assert desktop.keys == [(ALT, 0), (NO_MEANING, 0), (NO_MEANING, UP), (ALT, UP)]
    assert desktop.asked() == [("SetForegroundWindow", TARGET)] * 2
    assert focus.slept == [0.05, 0.03, 0.05]


def test_a_switch_that_never_happens_is_reported(focus):
    desktop = _Desktop(OTHER, "closed")
    assert focus(desktop) is False
    assert desktop.front == OTHER
    assert desktop.asked() == [("SetForegroundWindow", TARGET)] * 2
    assert desktop.menu == set()


def test_a_yes_from_the_system_is_checked_against_the_window_in_front_both_times(focus):
    """`SetForegroundWindow` can answer yes and only flash the taskbar button: who is in front decides, after the retry too."""
    desktop = _Desktop(OTHER, "closed")
    desktop.answer = True
    result = focus(desktop)
    assert len(desktop.asked()) == 2, "the first yes was believed without looking"
    assert desktop.keys == [(ALT, 0), (NO_MEANING, 0), (NO_MEANING, UP), (ALT, UP)]
    assert desktop.front == OTHER
    assert result is False, "the last yes was believed while another window is in front"


def test_a_no_from_the_system_does_not_outweigh_the_window_being_in_front(focus):
    desktop = _Desktop(OTHER, "until alt")
    desktop.answer = False
    assert focus(desktop) is True
    assert desktop.front == TARGET


def test_a_minimized_window_is_restored_before_anything_else(focus):
    desktop = _Desktop(OTHER, "open")
    desktop.minimized.add(TARGET)
    assert focus(desktop) is True
    assert desktop.calls[0] == ("ShowWindow", TARGET, 9)
    assert focus.slept[0] == 0.1
    assert desktop.front == TARGET and TARGET not in desktop.minimized


def test_a_window_that_is_not_minimized_is_shown_not_restored(focus):
    desktop = _Desktop(OTHER, "open")
    focus(desktop)
    assert desktop.calls[0] == ("ShowWindow", TARGET, 5)


def test_a_handle_that_is_no_window_is_refused_untouched(focus):
    desktop = _Desktop(OTHER, "open")
    assert focus(desktop, hwnd=999) is False
    assert desktop.calls == [] and desktop.keys == [] and desktop.front == OTHER


def test_the_model_itself_opens_a_menu_on_a_lone_alt():
    """The stand-in is only worth something if the old sequence trips it."""
    desktop = _Desktop(TARGET)
    desktop.keybd_event(ALT, 0, 0, None)
    desktop.keybd_event(ALT, 0, UP, None)
    assert desktop.menu == {TARGET}
    desktop.keybd_event(ALT, 0, UP, None)   # a second release with no press is not another lone Alt
    assert desktop.menu == {TARGET}
    desktop = _Desktop(None)
    desktop.keybd_event(NO_MEANING, 0, 0, None)
    assert desktop.menu == set(), "with no window in front there is no menu to open"
    desktop = _Desktop(TARGET)
    for key, flags in [(ALT, 0), (NO_MEANING, 0), (NO_MEANING, UP), (ALT, UP)]:
        desktop.keybd_event(key, 0, flags, None)
    assert desktop.menu == set()
