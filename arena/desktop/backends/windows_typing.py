"""Typing text on Windows: one key event per UTF-16 code unit, through SendInput (#681)."""
# `keybd_event(0, code, KEYEVENTF_UNICODE, ...)` was how `windows.type_text`
# sent a character. Its second parameter is a BYTE, so only the low eight bits
# of the code point reached the system: `к` (U+043A) was typed as `:` (U+003A),
# and the call answered ok. `KEYBDINPUT.wScan` is a WORD, which is what a
# UTF-16 code unit needs; a character above U+FFFF is its two surrogates, sent
# one after the other, where it used to be skipped without a word.
#
# The `user32` handle is passed in, so everything here runs on any platform
# against a stand-in that records what it was sent.

from __future__ import annotations

import ctypes
import time
from collections.abc import Callable
from typing import Any

from arena.desktop.backends._win32_api import KEYEVENTF_UNICODE
from arena.desktop.backends.windows_input import INPUT, INPUT_KEYBOARD, KEYBDINPUT, KEYEVENTF_KEYUP


def code_units(text: object) -> list[list[int]]:
    """The UTF-16 code units of each character of the text: one, or a surrogate pair above U+FFFF."""
    if not isinstance(text, str):
        raise ValueError(f"'text' must be a string, got {type(text).__name__}; nothing was typed")
    units = []
    for index, char in enumerate(text):
        try:
            raw = char.encode("utf-16-le")
        except UnicodeEncodeError:
            raise ValueError(
                f"'text' has half of a surrogate pair at index {index} (U+{ord(char):04X}); "
                "it is not a character, nothing was typed") from None
        units.append([int.from_bytes(raw[at:at + 2], "little") for at in range(0, len(raw), 2)])
    return units


def _press_and_release(units: list[int]) -> Any:
    """The events of one character: each code unit down, then up."""
    events = (INPUT * (2 * len(units)))()
    for at, unit in enumerate(units):
        for half, flags in enumerate((KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)):
            event = events[2 * at + half]
            event.type = INPUT_KEYBOARD
            event.u.ki = KEYBDINPUT(0, unit, flags, 0, 0)
    return events


def type_text(user32: Any, text: str, delay_ms: float = 0, sleep: Callable[[float], None] = time.sleep) -> int:
    """Type the text into the focused window and return the number of characters sent."""
    # Validate raw input first so lone-surrogate error indices match the caller's string;
    # then drop CR from CRLF pairs so multi-line edit controls insert one line break (#712).
    raw_units = code_units(text)
    characters = code_units(text.replace("\r\n", "\n")) if "\r\n" in text else raw_units
    for index, units in enumerate(characters):
        events = _press_and_release(units)
        taken = user32.SendInput(len(events), events, ctypes.sizeof(INPUT))
        if taken != len(events):
            raise OSError(
                f"SendInput took {taken} of {len(events)} events at character {index + 1} of {len(characters)} "
                f"(blocked by UIPI or another input); {index} were typed before it")
        if delay_ms > 0:
            sleep(delay_ms / 1000.0)
    return len(characters)


__all__ = ["code_units", "type_text"]
