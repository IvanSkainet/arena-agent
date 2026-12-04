"""Regression tests for #722: cancelled Windows click must not inject button presses."""
from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from arena.desktop.backends import windows, windows_pointer
from arena.desktop.click_point import Click, click_point


def _install_fake_win32(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Patch windows module to simulate Win32 pointer and mouse_event without OS calls."""
    events: list[tuple[Any, ...]] = []

    class _FakeUser32:
        def mouse_event(self, flags: int, *_rest: Any) -> None:
            """Record a synthetic Win32 mouse_event call."""
            events.append(("mouse_event", flags))

    monkeypatch.setattr(windows, "_IS_WINDOWS", True)
    monkeypatch.setattr(windows, "user32", _FakeUser32())
    monkeypatch.setattr(
        windows_pointer,
        "put_pointer",
        lambda _u, x, y: events.append(("put_pointer", x, y)),
    )
    monkeypatch.setattr(windows_pointer, "require_pointer_at", lambda _u, _x, _y: None)
    monkeypatch.setattr(windows_pointer, "require_pointer_stayed", lambda _u, _pt, _w: None)
    return events


def test_pre_cancelled_event_skips_pointer_move_and_press(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Already-set cancel event prevents SetCursorPos and mouse_event completely."""
    events = _install_fake_win32(monkeypatch)
    cancel = threading.Event()
    cancel.set()
    with windows.click_cancel_scope(cancel), pytest.raises(
        windows.ClickCancelled, match="before moving"
    ):
        windows.click(10, 20)
    assert not events


def test_cancelled_during_pre_click_delay_skips_mouse_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling while waiting before the click aborts before mouse_event is sent."""
    events = _install_fake_win32(monkeypatch)
    entered = threading.Event()
    worker_done = threading.Event()
    orig_wait = threading.Event.wait

    def _blocking_wait(self: threading.Event, timeout: float | None = None) -> bool:
        if timeout == 0.03:
            entered.set()
            return orig_wait(self, 2.0)
        return orig_wait(self, timeout)

    monkeypatch.setattr(threading.Event, "wait", _blocking_wait)
    orig_scope = windows.click_cancel_scope

    def _tracking_scope(ev: threading.Event | None) -> Any:
        cm = orig_scope(ev)

        class _Wrap:
            def __enter__(self) -> None:
                cm.__enter__()

            def __exit__(self, *args: Any) -> Any:
                try:
                    return cm.__exit__(*args)
                finally:
                    worker_done.set()

        return _Wrap()

    monkeypatch.setattr(windows, "click_cancel_scope", _tracking_scope)

    async def _run() -> None:
        task = asyncio.create_task(click_point({"has_win32_input": True}, Click(50, 60), None))
        await asyncio.to_thread(entered.wait, 2.0)
        assert entered.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert worker_done.wait(2.0)
    assert events == [("put_pointer", 50, 60)]


def test_cancelled_during_button_hold_still_releases_button(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling after mouse down still emits mouse up so the button never sticks."""
    events = _install_fake_win32(monkeypatch)
    cancel = threading.Event()

    def _cancel_on_down(flags: int, *_rest: Any) -> None:
        events.append(("mouse_event", flags))
        if flags == windows.MOUSEEVENTF_LEFTDOWN:
            cancel.set()

    monkeypatch.setattr(windows.user32, "mouse_event", _cancel_on_down)
    with windows.click_cancel_scope(cancel), pytest.raises(
        windows.ClickCancelled, match="released"
    ):
        windows.click(5, 6)
    assert events == [
        ("put_pointer", 5, 6),
        ("mouse_event", windows.MOUSEEVENTF_LEFTDOWN),
        ("mouse_event", windows.MOUSEEVENTF_LEFTUP),
    ]


def test_cancelled_between_double_click_skips_second_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling during the inter-click pause skips the second press of a double click."""
    events = _install_fake_win32(monkeypatch)
    cancel = threading.Event()

    def _cancel_on_first_up(flags: int, *_rest: Any) -> None:
        events.append(("mouse_event", flags))
        if flags == windows.MOUSEEVENTF_LEFTUP:
            cancel.set()

    monkeypatch.setattr(windows.user32, "mouse_event", _cancel_on_first_up)
    with windows.click_cancel_scope(cancel), pytest.raises(
        windows.ClickCancelled, match="second click was not made"
    ):
        windows.click(7, 8, double=True)
    assert events == [
        ("put_pointer", 7, 8),
        ("mouse_event", windows.MOUSEEVENTF_LEFTDOWN),
        ("mouse_event", windows.MOUSEEVENTF_LEFTUP),
    ]
