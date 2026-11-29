"""#640: a thread that does not finish in a test is shown where it is."""
from __future__ import annotations

import threading

import pytest

from tests._threads import THREAD_BUDGET_S, join_or_show_where


def test_a_thread_that_finishes_is_joined_without_a_word():
    thread = threading.Thread(target=lambda: None)
    thread.start()
    join_or_show_where(thread)
    assert not thread.is_alive()


def test_a_thread_that_does_not_finish_fails_the_test_with_the_place_it_is_at():
    let_go = threading.Event()

    def held_here_by_the_test():
        let_go.wait(THREAD_BUDGET_S)

    thread = threading.Thread(target=held_here_by_the_test, name="the-held-thread")
    thread.start()
    try:
        with pytest.raises(pytest.fail.Exception) as failure:
            join_or_show_where(thread, budget=0.05)
    finally:
        let_go.set()
        thread.join(THREAD_BUDGET_S)
    said = str(failure.value)
    assert "the-held-thread" in said
    assert "still running after 0.05 s" in said
    assert "held_here_by_the_test" in said, "the stack of the thread names the function it is in"


def test_the_budget_is_one_a_slow_runner_does_not_use_up():
    assert THREAD_BUDGET_S >= 30.0
