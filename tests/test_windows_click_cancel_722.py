"""Regression tests for #722: a cancelled Windows click request must not press a button afterwards."""
from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from arena.desktop.backends import windows, windows_pointer
from arena.desktop.click_point import Click, click_point

_DOWN = ("mouse_event", windows.MOUSEEVENTF_LEFTDOWN)
_UP = ("mouse_event", windows.MOUSEEVENTF_LEFTUP)


class _FakeDesktop:
    """A `user32` that records what `click()` sends and sets `cancel` when `cancel_on` is sent."""

    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []
        self.cancel = threading.Event()
        self.cancel_on: tuple[Any, ...] | None = None

    def record(self, event: tuple[Any, ...]) -> None:
        self.events.append(event)
        if event == self.cancel_on:
            self.cancel.set()

    def mouse_event(self, flags: int, *_rest: Any) -> None:
        self.record(("mouse_event", flags))

    def pause(self, seconds: float) -> None:
        """Stand-in for `time.sleep`: no wait, not in `events`, but `cancel_on` can name it."""
        if ("pause", seconds) == self.cancel_on:
            self.cancel.set()


@pytest.fixture(name="desktop")
def _desktop(monkeypatch: pytest.MonkeyPatch) -> _FakeDesktop:
    desktop = _FakeDesktop()
    monkeypatch.setattr(windows, "_IS_WINDOWS", True)
    monkeypatch.setattr(windows, "user32", desktop)
    monkeypatch.setattr(windows_pointer, "put_pointer", lambda _u, x, y: desktop.record(("put_pointer", x, y)))
    monkeypatch.setattr(windows_pointer, "require_pointer_at", lambda _u, _x, _y: None)
    monkeypatch.setattr(windows_pointer, "require_pointer_stayed", lambda _u, _pt, _w: None)
    monkeypatch.setattr("time.sleep", desktop.pause)
    return desktop


def test_cancelled_before_the_call_moves_and_presses_nothing(desktop: _FakeDesktop) -> None:
    desktop.cancel.set()
    with windows.click_cancel_scope(desktop.cancel), pytest.raises(windows.ClickCancelled, match="before moving"):
        windows.click(10, 20)
    assert not desktop.events


def test_cancelled_after_the_move_presses_nothing(desktop: _FakeDesktop) -> None:
    desktop.cancel_on = ("put_pointer", 10, 20)
    with windows.click_cancel_scope(desktop.cancel), pytest.raises(windows.ClickCancelled, match="before the press"):
        windows.click(10, 20)
    assert desktop.events == [("put_pointer", 10, 20)]


def test_cancelled_while_the_button_is_down_still_releases_it(desktop: _FakeDesktop) -> None:
    """The click was made in full by then, so it is not reported as cancelled."""
    desktop.cancel_on = _DOWN
    with windows.click_cancel_scope(desktop.cancel):
        windows.click(5, 6)
    assert desktop.events == [("put_pointer", 5, 6), _DOWN, _UP]


@pytest.mark.parametrize("cancel_on", [_DOWN, _UP, ("pause", 0.05)], ids=["during-first-hold", "after-first-click", "between-clicks"])
def test_cancelled_during_a_double_click_skips_the_second_click(
    desktop: _FakeDesktop, cancel_on: tuple[Any, ...],
) -> None:
    desktop.cancel_on = cancel_on
    with windows.click_cancel_scope(desktop.cancel), pytest.raises(
        windows.ClickCancelled, match="second click was not made",
    ):
        windows.click(7, 8, double=True)
    assert desktop.events == [("put_pointer", 7, 8), _DOWN, _UP]


def test_a_set_event_does_not_outlive_its_scope(desktop: _FakeDesktop) -> None:
    """Executor threads are reused: the next click in the same thread belongs to another request."""
    desktop.cancel.set()
    with windows.click_cancel_scope(desktop.cancel):
        pass
    windows.click(1, 2)
    assert desktop.events == [("put_pointer", 1, 2), _DOWN, _UP]


def test_nested_scope_gives_the_outer_event_back(desktop: _FakeDesktop) -> None:
    desktop.cancel.set()
    with windows.click_cancel_scope(desktop.cancel):
        with windows.click_cancel_scope(None):
            windows.click(1, 2)
        with pytest.raises(windows.ClickCancelled):
            windows.click(3, 4)
    assert desktop.events == [("put_pointer", 1, 2), _DOWN, _UP]


def test_cancelling_the_request_during_the_pause_stops_the_press(
    desktop: _FakeDesktop, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The measurement from #722: the caller is cancelled while the worker thread sits in the pause."""
    in_pause = threading.Event()
    caller_gone = threading.Event()

    def pause(_seconds: float) -> None:
        in_pause.set()
        assert caller_gone.wait(5.0)

    monkeypatch.setattr("time.sleep", pause)

    async def request() -> None:
        task = asyncio.create_task(click_point({"has_win32_input": True}, Click(50, 60), None))
        assert await asyncio.to_thread(in_pause.wait, 5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        caller_gone.set()

    # asyncio.run joins the default executor on the way out, so the worker thread is finished below.
    asyncio.run(request())
    assert desktop.events == [("put_pointer", 50, 60)]
