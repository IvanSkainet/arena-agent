"""Wait for a test's thread, and say where it is when it does not finish."""
from __future__ import annotations

import faulthandler
import tempfile
import threading

import pytest

#: How long a thread may take on a slow host. For tests that are about the
#: order of two things and not about their speed: 2 s was once not enough on
#: a Windows runner (#640).
THREAD_BUDGET_S = 30.0


def _every_stack() -> str:
    with tempfile.TemporaryFile("w+", encoding="utf-8") as out:
        faulthandler.dump_traceback(file=out, all_threads=True)
        out.seek(0)
        return out.read()


def join_or_show_where(thread: threading.Thread, budget: float = THREAD_BUDGET_S) -> None:
    """Join `thread`; if it is still running after `budget` seconds, fail with the stack of every thread."""
    if not thread.daemon:
        # A thread that never finishes would keep the test process alive
        # after the failure, until the job's own time limit.
        pytest.fail(f"{thread.name} is not a daemon thread: create it with daemon=True")
    thread.join(budget)
    if thread.is_alive():
        pytest.fail(f"{thread.name} (ident {thread.ident:#x}) is still running after {budget} s.\n{_every_stack()}")


def wait_or_show_where(reached: threading.Event, what: str, budget: float = THREAD_BUDGET_S) -> None:
    """Wait until `reached` is set; if it is not after `budget` seconds, fail with the stack of every thread."""
    # A bare `assert event.wait(...)` fails before any join is reached, and
    # then says nothing about where the thread that should have set it is.
    if not reached.wait(budget):
        pytest.fail(f"{what}: not reached after {budget} s.\n{_every_stack()}")
