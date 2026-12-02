"""`desktop.type` on Windows types the characters it was given, or says that it did not (#681)."""
# `keybd_event` took the code point in a BYTE parameter, so `к` (U+043A) was
# typed as `:` (U+003A) and the call answered ok; a character above U+FFFF was
# skipped. Typing now goes through `SendInput`, one key event per UTF-16 code
# unit. Nothing here presses a real key: `user32` is a stand-in that records
# the events, on every platform.
from __future__ import annotations

import asyncio
import ctypes
import json
import sys
from pathlib import Path

import pytest

from arena.desktop.backends import windows, windows_input, windows_typing
from arena.desktop.backends.windows_input import INPUT, INPUT_KEYBOARD
from arena.input_helper import helper_server

DOWN, UP = 0x0004, 0x0006
#: The line the run of 1 December typed into Notepad, from the issue.
LINE_OF_THE_RUN = "Привет, мир! ёЁ «кавычки» — тире 日本語 😀 €"


class _User32:
    """Stands in for user32: records every `SendInput`, and takes as many events as it is told to."""

    def __init__(self, takes=None):
        """`takes(call_number, count)` says how many events the system accepts; all of them by default."""
        self.calls: list[list[tuple[int, int, int, int]]] = []
        self.takes = takes

    def SendInput(self, count, events, size):  # noqa: N802 -- the name user32 has
        """Record one call as (type, wVk, wScan, dwFlags) per event."""
        assert size == ctypes.sizeof(events[0])
        self.calls.append([_fields(events[at]) for at in range(count)])
        return count if self.takes is None else self.takes(len(self.calls), count)

    def keybd_event(self, *args):
        """The call that carried a code point in a byte; nothing may reach it again."""
        raise AssertionError(f"keybd_event{args}: the scan code there is a BYTE")

    def scan_words_pressed(self) -> list[int]:
        """The `wScan` of every key-down event, in order."""
        return [scan for call in self.calls for _, _, scan, flags in call if flags == DOWN]


def _fields(event) -> tuple[int, int, int, int]:
    """One event of either `INPUT` layout (the backend names its union `u`, the helper `ii`)."""
    key = (event.u if hasattr(event, "u") else event.ii).ki
    return (event.type, key.wVk, key.wScan, key.dwFlags)


def _as_text(words: list[int]) -> str:
    """What a window that receives these UTF-16 code units shows."""
    return b"".join(word.to_bytes(2, "little") for word in words).decode("utf-16-le")


def test_a_cyrillic_letter_is_sent_whole_not_as_its_low_byte():
    user32 = _User32()

    windows_typing.type_text(user32, "к")

    assert user32.calls == [[(INPUT_KEYBOARD, 0, 0x043A, DOWN), (INPUT_KEYBOARD, 0, 0x043A, UP)]]


def test_the_line_of_the_run_arrives_as_it_was_written():
    user32 = _User32()

    typed = windows_typing.type_text(user32, LINE_OF_THE_RUN)

    assert _as_text(user32.scan_words_pressed()) == LINE_OF_THE_RUN
    assert typed == len(LINE_OF_THE_RUN) == len(user32.calls)


def test_a_character_above_ffff_is_one_call_with_its_surrogate_pair():
    user32 = _User32()

    windows_typing.type_text(user32, "😀")

    assert user32.calls == [[
        (INPUT_KEYBOARD, 0, 0xD83D, DOWN), (INPUT_KEYBOARD, 0, 0xD83D, UP),
        (INPUT_KEYBOARD, 0, 0xDE00, DOWN), (INPUT_KEYBOARD, 0, 0xDE00, UP),
    ]]


@pytest.mark.parametrize(("text", "units"), [
    ("", []),
    ("a", [[0x61]]),
    ("\uffff", [[0xFFFF]]),
    ("\U00010000", [[0xD800, 0xDC00]]),
    ("a😀я", [[0x61], [0xD83D, 0xDE00], [0x044F]]),
])
def test_code_units_are_utf16_one_list_per_character(text, units):
    assert windows_typing.code_units(text) == units


@pytest.mark.parametrize(("text", "index", "code"), [("\ud83d", 0, "U+D83D"), ("ab\udc00c", 2, "U+DC00")])
def test_half_a_surrogate_pair_is_refused_before_anything_is_typed(text, index, code):
    user32 = _User32()

    with pytest.raises(ValueError) as refusal:
        windows_typing.type_text(user32, text)

    assert str(refusal.value) == (
        f"'text' has half of a surrogate pair at index {index} ({code}); it is not a character, nothing was typed")
    assert user32.calls == []


@pytest.mark.parametrize("text", [5, None, ["a"], b"a"])
def test_text_that_is_not_a_string_is_refused(text):
    user32 = _User32()

    with pytest.raises(ValueError) as refusal:
        windows_typing.type_text(user32, text)

    assert str(refusal.value) == f"'text' must be a string, got {type(text).__name__}; nothing was typed"
    assert user32.calls == []


def test_events_the_system_did_not_take_are_an_error_that_says_how_far_it_got():
    user32 = _User32(takes=lambda call, count: 0 if call == 3 else count)

    with pytest.raises(OSError) as failure:
        windows_typing.type_text(user32, "абвгд")

    assert str(failure.value) == (
        "SendInput took 0 of 2 events at character 3 of 5 (blocked by UIPI or another input); 2 were typed before it")
    assert _as_text(user32.scan_words_pressed()) == "абв"  # the third was offered and not taken; nothing after it


def test_half_of_a_character_taken_is_an_error_too():
    user32 = _User32(takes=lambda call, count: count - 1)

    with pytest.raises(OSError) as failure:
        windows_typing.type_text(user32, "😀")

    assert str(failure.value).startswith("SendInput took 3 of 4 events at character 1 of 1 ")


@pytest.mark.parametrize(("delay_ms", "slept"), [(0, []), (5, [0.005, 0.005, 0.005]), (12.5, [0.0125] * 3)])
def test_the_delay_is_slept_after_each_character(delay_ms, slept):
    pauses: list[float] = []

    windows_typing.type_text(_User32(), "a😀я", delay_ms, sleep=pauses.append)

    assert pauses == slept


def test_the_backend_types_through_send_input(monkeypatch):
    user32 = _User32()
    monkeypatch.setattr(windows, "_IS_WINDOWS", True)
    monkeypatch.setattr(windows, "user32", user32)
    monkeypatch.setattr(windows_input, "system_user32", lambda: user32)

    windows.type_text("кот 😀", delay_ms=0)

    assert _as_text(user32.scan_words_pressed()) == "кот 😀"


def test_the_backend_hands_its_delay_on(monkeypatch):
    seen = {}
    monkeypatch.setattr(windows, "_IS_WINDOWS", True)
    monkeypatch.setattr(windows_input, "system_user32", lambda: "the handle")
    monkeypatch.setattr(windows_typing, "type_text", lambda user32, text, delay_ms: seen.update(
        user32=user32, text=text, delay_ms=delay_ms))

    windows.type_text("x", delay_ms=7)

    assert seen == {"user32": "the handle", "text": "x", "delay_ms": 7}


# --- POST /v1/desktop/type, the native Windows branch -------------------------------------------


#: The `delay_ms` of every call the route made to the backend, newest last.
_DELAYS: list[int] = []


def _type_handler(monkeypatch, typed, fails_with=None):
    """The real handler on its Windows branch; `typed` gets every backend call."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import unified_bridge as ub
    from arena.desktop.input_handlers import make_desktop_input_handlers
    from arena.handler_context import DesktopHandlerContext

    def type_text(text, *, delay_ms=5):
        typed.append(("type", text))
        _DELAYS.append(delay_ms)
        if fails_with:
            raise fails_with

    monkeypatch.setattr(windows, "type_text", type_text)
    monkeypatch.setattr(windows, "key", lambda name, modifiers=None: typed.append(("key", name, modifiers)))

    async def no_shell(cmd, timeout=None):  # pragma: no cover -- must not run
        raise AssertionError(f"the Windows branch shelled out: {cmd!r}")

    ctx = DesktopHandlerContext(
        require_auth=lambda *a, **k: None, record_request=lambda *a, **k: None,
        cors_json_response=ub._cors_json_response, control_check=lambda *a, **k: None,
        control_record_agent_action=lambda *a, **k: None, desktop_exec=no_shell,
        detect_desktop_env=lambda: {"has_win32_input": True}, get_active_window=ub._get_active_window,
        kwin_windows_via_script=ub._kwin_windows_via_script, capture_screenshot=ub.capture_desktop_screenshot,
        ocr_desktop=ub.ocr_desktop, kwin_focus_window=ub.kwin_focus_window_via_script,
        focus_window=ub.focus_window, audit=lambda *a, **k: None,
    )
    return make_desktop_input_handlers(ctx)[1]


def _post(handler, body) -> tuple[int, dict]:
    """Drive the handler with a JSON body."""
    from aiohttp.test_utils import make_mocked_request

    request = make_mocked_request("POST", "/v1/desktop/type", headers={"Content-Type": "application/json"})

    async def read():
        return json.dumps(body).encode()

    request.read = read
    response = asyncio.run(handler(request))
    return response.status, json.loads(response.body.decode())


def test_the_route_types_the_text_and_selects_first_when_asked(monkeypatch):
    typed: list[tuple] = []

    status, answer = _post(_type_handler(monkeypatch, typed), {"text": "кот 😀", "clear": True, "delay": 0})

    assert status == 200
    assert answer == {"ok": True, "text": "кот 😀", "tool": "user32", "backend": "windows",
                      "ensure_latin": True, "layout_switched": False}
    assert typed == [("key", "a", ["ctrl"]), ("type", "кот 😀")]


def test_the_route_does_not_select_when_it_is_not_asked_to(monkeypatch):
    typed: list[tuple] = []

    status, answer = _post(_type_handler(monkeypatch, typed), {"text": "кот", "ensure_latin": False})

    assert (status, answer["ensure_latin"]) == (200, False)
    assert typed == [("type", "кот")]


@pytest.mark.parametrize(("delay", "milliseconds"), [(0.6, 1), (12.4, 12), (0, 0)])
def test_the_route_passes_the_delay_to_the_backend_as_the_nearest_millisecond(monkeypatch, delay, milliseconds):
    status, _answer = _post(_type_handler(monkeypatch, []), {"text": "a", "delay": delay})

    assert (status, _DELAYS[-1]) == (200, milliseconds)


@pytest.mark.parametrize(("text", "says"), [
    ("ab\ud83d", "'text' has half of a surrogate pair at index 2 (U+D83D); it is not a character, nothing was typed"),
    (5, "'text' must be a string, got int; nothing was typed"),
])
def test_the_route_refuses_untypeable_text_before_it_selects_anything(monkeypatch, text, says):
    typed: list[tuple] = []

    status, answer = _post(_type_handler(monkeypatch, typed), {"text": text, "clear": True})

    assert (status, answer) == (400, {"ok": False, "error": says})
    assert typed == []


def test_the_route_answers_500_with_the_reason_when_the_system_takes_no_input(monkeypatch):
    typed: list[tuple] = []
    refusal = OSError("SendInput took 0 of 2 events at character 1 of 3; 0 were typed before it")

    status, answer = _post(_type_handler(monkeypatch, typed, fails_with=refusal), {"text": "кот"})

    assert (status, answer) == (500, {"ok": False, "error": f"Windows type failed: {refusal}"})


# --- the interactive input helper, which has a `do_type` of its own -----------------------------


def test_the_helper_sends_a_character_above_ffff_as_its_surrogate_pair(monkeypatch):
    user32 = _User32()
    monkeypatch.setattr(helper_server, "user32", user32)

    answer = helper_server.do_type("я😀", delay_ms=0)

    assert answer == {"ok": True, "action": "type", "length": 2}
    assert user32.calls == [
        [(INPUT_KEYBOARD, 0, 0x044F, DOWN), (INPUT_KEYBOARD, 0, 0x044F, UP)],
        [(INPUT_KEYBOARD, 0, 0xD83D, DOWN), (INPUT_KEYBOARD, 0, 0xD83D, UP),
         (INPUT_KEYBOARD, 0, 0xDE00, DOWN), (INPUT_KEYBOARD, 0, 0xDE00, UP)],
    ]


def test_the_helper_types_the_line_of_the_run(monkeypatch):
    user32 = _User32()
    monkeypatch.setattr(helper_server, "user32", user32)

    helper_server.do_type(LINE_OF_THE_RUN, delay_ms=0)

    assert _as_text(user32.scan_words_pressed()) == LINE_OF_THE_RUN


def test_the_helper_says_so_when_the_system_takes_no_input(monkeypatch):
    user32 = _User32(takes=lambda call, count: 0 if call == 2 else count)
    monkeypatch.setattr(helper_server, "user32", user32)

    answer = helper_server.do_type("абв", delay_ms=0)

    assert answer == {"ok": False, "action": "type", "typed": 1, "length": 3,
                      "error": "SendInput took 0 of 2 events at character 2 of 3"}
    assert len(user32.calls) == 2


@pytest.mark.parametrize(("text", "index", "code"), [
    ("\ud800", 0, "U+D800"),
    ("ab\ud83d", 2, "U+D83D"),
    ("\ude00x", 0, "U+DE00"),
    ("\udfff", 0, "U+DFFF"),
])
def test_the_helper_refuses_half_a_surrogate_pair_before_anything_is_typed(monkeypatch, text, index, code):
    """Found by Cubic: the helper sent the half and answered ok, where the bridge's own route refuses."""
    user32 = _User32()
    monkeypatch.setattr(helper_server, "user32", user32)

    answer = helper_server.do_type(text, delay_ms=0)

    assert answer == {
        "ok": False, "action": "type", "typed": 0, "length": len(text),
        "error": f"'text' has half of a surrogate pair at index {index} ({code}); it is not a character, nothing was typed",
    }
    assert user32.calls == []


def test_the_helper_types_the_characters_on_both_sides_of_the_surrogate_range(monkeypatch):
    user32 = _User32()
    monkeypatch.setattr(helper_server, "user32", user32)

    answer = helper_server.do_type("\ud7ff\ue000", delay_ms=0)

    assert answer == {"ok": True, "action": "type", "length": 2}
    assert user32.scan_words_pressed() == [0xD7FF, 0xE000]


def test_the_helper_and_the_backend_refuse_the_same_text_in_the_same_words(monkeypatch):
    monkeypatch.setattr(helper_server, "user32", _User32())

    with pytest.raises(ValueError) as refusal:
        windows_typing.code_units("ab\ud83d")

    assert helper_server.do_type("ab\ud83d", delay_ms=0)["error"] == str(refusal.value)


def test_the_helper_sleeps_its_delay_after_each_character(monkeypatch):
    pauses: list[float] = []
    monkeypatch.setattr(helper_server, "user32", _User32())
    monkeypatch.setattr(helper_server, "time", type("_Clock", (), {"sleep": staticmethod(pauses.append)}))

    helper_server.do_type("ab", delay_ms=5)

    assert pauses == [0.005, 0.005]


@pytest.mark.skipif(sys.platform != "win32", reason="LONG and DWORD are 4 bytes on Windows only")
def test_the_two_input_layouts_have_the_size_the_system_expects():
    """`SendInput` rejects a call whose `cbSize` is not the size of its own INPUT."""
    pointer = ctypes.sizeof(ctypes.c_void_p)
    expected = 40 if pointer == 8 else 28

    assert (ctypes.sizeof(INPUT), ctypes.sizeof(helper_server.INPUT)) == (expected, expected)
