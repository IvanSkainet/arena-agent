"""#640: a thread that does not finish in a test is shown where it is."""
from __future__ import annotations

import inspect
import threading

import pytest

from tests._threads import THREAD_BUDGET_S, join_or_show_where, wait_or_show_where


def test_a_thread_that_finishes_is_joined_without_a_word():
    """The thread is still held when the wait begins, so returning at once would leave it running."""
    let_go = threading.Event()
    thread = threading.Thread(target=let_go.wait, args=(THREAD_BUDGET_S,), daemon=True)
    release = threading.Timer(0.2, let_go.set)
    thread.start()
    release.start()
    try:
        join_or_show_where(thread)
        assert not thread.is_alive()
    finally:
        let_go.set()
        release.join(THREAD_BUDGET_S)


def test_an_event_that_is_set_is_waited_for_without_a_word():
    reached = threading.Event()
    reached.set()
    assert wait_or_show_where(reached, "already there") is None


def test_an_event_that_is_never_set_fails_the_test_with_the_place_every_thread_is_at():
    inside = threading.Event()
    let_go = threading.Event()

    def stuck_before_the_event():
        inside.set()
        let_go.wait(THREAD_BUDGET_S)

    thread = threading.Thread(target=stuck_before_the_event, name="the-stuck-thread", daemon=True)
    thread.start()
    try:
        assert inside.wait(THREAD_BUDGET_S)
        with pytest.raises(pytest.fail.Exception) as failure:
            wait_or_show_where(threading.Event(), "the worker reaches its write", budget=0.05)
    finally:
        let_go.set()
        thread.join(THREAD_BUDGET_S)
    said = str(failure.value)
    assert "the worker reaches its write: not reached after 0.05 s" in said
    assert "stuck_before_the_event" in said, "the stack of the thread that should have set it"


def test_a_thread_that_does_not_finish_fails_the_test_with_the_place_it_is_at():
    inside = threading.Event()
    let_go = threading.Event()

    def held_here_by_the_test():
        inside.set()
        let_go.wait(THREAD_BUDGET_S)

    thread = threading.Thread(target=held_here_by_the_test, name="the-held-thread", daemon=True)
    thread.start()
    try:
        assert inside.wait(THREAD_BUDGET_S), "the thread has to be in its function before its stack can name it"
        with pytest.raises(pytest.fail.Exception) as failure:
            join_or_show_where(thread, budget=0.05)
    finally:
        let_go.set()
        thread.join(THREAD_BUDGET_S)
    said = str(failure.value)
    assert "the-held-thread" in said
    assert "still running after 0.05 s" in said
    assert "held_here_by_the_test" in said, "the stack of the thread names the function it is in"


def test_a_thread_that_could_outlive_the_test_run_is_refused_before_it_is_waited_for():
    thread = threading.Thread(target=lambda: None, name="not-a-daemon")
    thread.start()
    try:
        with pytest.raises(pytest.fail.Exception) as failure:
            join_or_show_where(thread)
    finally:
        thread.join(THREAD_BUDGET_S)
    assert "not-a-daemon is not a daemon thread" in str(failure.value)


def test_the_budget_is_one_a_slow_runner_does_not_use_up():
    assert THREAD_BUDGET_S >= 30.0


def test_the_wait_uses_that_budget_when_it_is_given_none():
    assert inspect.signature(join_or_show_where).parameters["budget"].default == pytest.approx(THREAD_BUDGET_S)
