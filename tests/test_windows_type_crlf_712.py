"""Regression tests for #712: CRLF line endings must send one line break on Windows."""
from __future__ import annotations

from typing import Any

import pytest

from arena.desktop.backends import windows_typing
from arena.input_helper import helper_server
from tests.test_desktop_type_unicode_681 import _post, _type_handler


def _record_user32(sent: list[int]) -> Any:
    """Create a fake user32 recording KEYEVENTF_UNICODE key-down scan codes."""

    class _FakeUser32:
        def SendInput(self, count: int, events: Any, _size: int) -> int:
            for idx in range(0, count, 2):
                sent.append(int(events[idx].u.ki.wScan))
            return count

    return _FakeUser32()


@pytest.mark.parametrize(
    ("text", "expected_units"),
    [
        ("one\r\ntwo", [ord(c) for c in "one\ntwo"]),
        ("a\r\n\r\nb", [ord(c) for c in "a\n\nb"]),
        ("one\ntwo", [ord(c) for c in "one\ntwo"]),
        ("lone\rcr", [ord(c) for c in "lone\rcr"]),
        ("\r\r\n", [0x000D, 0x000A]),
        ("\r\n", [0x000A]),
    ],
)
def test_windows_typing_collapses_crlf_to_single_lf(text: str, expected_units: list[int]) -> None:
    """Verify windows_typing.type_text drops CR from CRLF while preserving lone CR and LF."""
    sent: list[int] = []
    count = windows_typing.type_text(_record_user32(sent), text, delay_ms=0)
    assert sent == expected_units
    assert count == len(expected_units)


def test_windows_typing_reports_original_index_for_surrogate_after_crlf() -> None:
    """Lone surrogate error index reflects caller input before CRLF collapsing."""
    sent: list[int] = []
    fake_user32 = _record_user32(sent)
    with pytest.raises(ValueError, match=r"at index 3 \(U\+D83D\)"):
        windows_typing.type_text(fake_user32, "a\r\n\ud83d", delay_ms=0)
    assert not sent


def test_code_units_remains_unmodified_for_crlf() -> None:
    """Verify code_units stays a raw UTF-16 converter without altering CRLF."""
    assert windows_typing.code_units("a\r\nb") == [[ord("a")], [0x000D], [0x000A], [ord("b")]]


@pytest.mark.parametrize(
    ("text", "expected_units"),
    [
        ("one\r\ntwo", [ord(c) for c in "one\ntwo"]),
        ("a\r\n\r\nb", [ord(c) for c in "a\n\nb"]),
        ("lone\rcr", [ord(c) for c in "lone\rcr"]),
        ("\r\r\n", [0x000D, 0x000A]),
        ("one\ntwo", [ord(c) for c in "one\ntwo"]),
        ("a\nb\r\nc", [ord(c) for c in "a\nb\nc"]),
    ],
)
def test_helper_do_type_collapses_crlf_to_single_lf(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    expected_units: list[int],
) -> None:
    """Verify helper_server.do_type collapses CRLF to LF and reports normalized sent length."""
    sent: list[int] = []

    def _fake_send(*events: Any) -> int:
        for idx in range(0, len(events), 2):
            sent.append(int(events[idx].ii.ki.wScan))
        return len(events)

    monkeypatch.setattr(helper_server, "_send_input", _fake_send)
    res = helper_server.do_type(text, delay_ms=0)
    told = {"crlf_collapsed": text.count("\r\n")} if "\r\n" in text else {}
    assert res == {"ok": True, "action": "type", "length": len(expected_units), **told}
    assert sent == expected_units


def test_helper_do_type_reports_original_index_for_surrogate_after_crlf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify helper_server.do_type preserves the raw surrogate index on refusal after CRLF."""
    called = False

    def _boom(*_events: Any) -> int:
        nonlocal called
        called = True
        return 0

    monkeypatch.setattr(helper_server, "_send_input", _boom)
    res = helper_server.do_type("a\r\n\ud83d", delay_ms=0)
    assert res["ok"] is False
    assert "at index 3 (U+D83D)" in res["error"]
    assert res["length"] == 4
    assert called is False


def test_windows_typing_counts_a_refused_key_in_the_characters_it_sends() -> None:
    """A refusal after a CRLF names the place among the characters sent, not among the caller's."""

    class _RefusesThirdKey:
        calls = 0

        def SendInput(self, count: int, _events: Any, _size: int) -> int:
            self.calls += 1
            return 0 if self.calls == 3 else count

    user32 = _RefusesThirdKey()
    with pytest.raises(OSError, match=r"took 0 of 2 events at character 3 of 3 .*; 2 were typed before it"):
        windows_typing.type_text(user32, "a\r\nb", delay_ms=0)


def test_helper_do_type_counts_a_refused_key_in_the_characters_it_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    """In the helper's answer `typed`, `length`, and the message all count the characters sent."""
    calls: list[int] = []

    def _refuses_third_key(*events: Any) -> int:
        calls.append(len(events))
        return 0 if len(calls) == 3 else len(events)

    monkeypatch.setattr(helper_server, "_send_input", _refuses_third_key)
    res = helper_server.do_type("a\r\nb", delay_ms=0)
    assert res == {
        "ok": False, "action": "type", "typed": 2, "length": 3, "crlf_collapsed": 1,
        "error": "SendInput took 0 of 2 events at character 3 of 3",
    }


@pytest.mark.parametrize(("text", "told"), [
    ("one\r\ntwo\r\n", {"crlf_collapsed": 2}),
    ("one\ntwo", {}),
    ("lone\rcr", {}),
])
def test_the_route_says_how_many_crlf_went_as_one_key(monkeypatch: pytest.MonkeyPatch, text: str, told: dict) -> None:
    """Found by Cubic: the answer echoed the text asked for and did not say it was typed otherwise."""
    typed: list[tuple] = []

    status, answer = _post(_type_handler(monkeypatch, typed), {"text": text})

    assert status == 200
    assert answer == {
        "ok": True, "text": text, "tool": "user32", "backend": "windows",
        "ensure_latin": True, "layout_switched": False, **told,
    }
    assert typed == [("type", text)]


class _RefusesKey:
    """A user32 that takes every key but the one with this number."""

    def __init__(self, number: int) -> None:
        """Remember which key to refuse."""
        self.number = number
        self.calls = 0

    def SendInput(self, count: int, _events: Any, _size: int) -> int:
        """Take the events, or none of them for the refused key."""
        self.calls += 1
        return 0 if self.calls == self.number else count


@pytest.mark.parametrize(("refused", "pairs"), [(1, 0), (2, 0), (3, 1), (4, 1), (5, 2), (6, 2)])
def test_a_stopped_call_counts_the_crlf_that_went_before_it(refused: int, pairs: int) -> None:
    """Found by CodeRabbit: a call that stops part way must not claim the pairs it never reached."""
    user32 = _RefusesKey(refused)
    with pytest.raises(windows_typing.SendStopped) as stopped:
        windows_typing.type_text(user32, "a\r\nb\r\n\rc", delay_ms=0)
    assert stopped.value.crlf_collapsed == pairs
    assert f"; {refused - 1} were typed before it" in str(stopped.value)


@pytest.mark.parametrize(("refused", "told"), [
    (1, {}), (2, {}), (3, {"crlf_collapsed": 1}), (4, {"crlf_collapsed": 1}), (5, {"crlf_collapsed": 2}),
    (6, {"crlf_collapsed": 2}),
])
def test_the_helper_counts_the_crlf_that_went_before_it_stopped(
    monkeypatch: pytest.MonkeyPatch, refused: int, told: dict,
) -> None:
    """The helper's stopped answer says the pairs among the characters in `typed`, not the pairs of the text."""
    calls: list[int] = []

    def _refuses(*events: Any) -> int:
        calls.append(len(events))
        return 0 if len(calls) == refused else len(events)

    monkeypatch.setattr(helper_server, "_send_input", _refuses)
    res = helper_server.do_type("a\r\nb\r\n\rc", delay_ms=0)
    assert res == {
        "ok": False, "action": "type", "typed": refused - 1, "length": 6, **told,
        "error": f"SendInput took 0 of 2 events at character {refused} of 6",
    }


@pytest.mark.parametrize(("pairs", "told"), [(2, {"crlf_collapsed": 2}), (0, {})])
def test_the_route_says_how_many_crlf_went_before_the_call_stopped(
    monkeypatch: pytest.MonkeyPatch, pairs: int, told: dict,
) -> None:
    """The 500 of a call that stopped part way carries the count the backend gave, and nothing for none."""
    typed: list[tuple] = []
    failure = windows_typing.SendStopped("SendInput took 0 of 2 events", pairs)

    status, answer = _post(_type_handler(monkeypatch, typed, fails_with=failure), {"text": "a\r\nb\r\nc\r\n"})

    assert status == 500
    assert answer == {"ok": False, "error": "Windows type failed: SendInput took 0 of 2 events", **told}


def test_the_route_adds_nothing_to_a_failure_that_is_not_a_stopped_send(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another failure of the backend has no count; the text's own pairs are not put in its place."""
    typed: list[tuple] = []

    status, answer = _post(_type_handler(monkeypatch, typed, fails_with=OSError("no desktop")), {"text": "a\r\nb"})

    assert status == 500
    assert answer == {"ok": False, "error": "Windows type failed: no desktop"}
