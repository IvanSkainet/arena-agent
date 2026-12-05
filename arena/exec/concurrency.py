"""The concurrency slot behind /v1/exec and its two siblings (#333).

Lifted out of `arena/exec/handlers.py` to keep that module under the
mini-monolith threshold, and because three handlers share this and none
of them owns it.
"""
from __future__ import annotations

import threading

from aiohttp import web

from arena.handler_helpers import err_json

__all__ = ["ExecSlot", "ThreadSafeExecSemaphore", "too_many_concurrent"]


class ThreadSafeExecSemaphore:
    """Non-waiting execution capacity shared by the HTTP loop and MCP workers."""
    # MCP dispatch runs in a thread pool. An ``asyncio.Semaphore`` cannot safely
    # be acquired from both that worker's loop and the bridge's aiohttp loop, so
    # production uses this loop-independent permit counter for the same slot all
    # exec transports share. ``locked`` and ``_value`` retain the small
    # introspection surface used by diagnostics and tests.

    __slots__ = ("_available", "_lock", "_sem")

    def __init__(self, value: int) -> None:
        """Build the counter with `value` permits, refusing a negative count."""
        if value < 0:
            raise ValueError("semaphore initial value must be >= 0")
        self._available = value
        self._lock = threading.Lock()
        self._sem = threading.BoundedSemaphore(value)

    def try_acquire_nowait(self) -> bool:
        """Atomically reserve one permit from any thread or event loop."""
        with self._lock:
            if not self._sem.acquire(blocking=False):
                return False
            self._available -= 1
            return True

    def release(self) -> None:
        """Return one permit; reject over-release like ``BoundedSemaphore``."""
        with self._lock:
            self._sem.release()
            self._available += 1

    def locked(self) -> bool:
        """Whether no permit is immediately available."""
        with self._lock:
            return self._available == 0

    @property
    def _value(self) -> int:
        """Remaining permits, matching asyncio.Semaphore's diagnostic field."""
        with self._lock:
            return self._available


# A concurrency slot, taken without blocking or not at all (#333).
#
# The gate this replaces asked two questions and trusted the answer to
# both:
#
# if sem.locked() and cfg["active_exec"] >= cfg["max_concurrent"]:
# return 429
# await sem.acquire()
#
# `sem` and `active_exec` are separate accounts of the same thing, and
# nothing keeps them in step. Where the semaphore was built smaller than
# `max_concurrent` -- which is how the fuzzing bridge is configured, and
# how the fuzz gate found this -- `active_exec` never reaches the
# threshold, so the `and` is never true, so 429 is unreachable and
# every request over capacity queues on `acquire` instead. Measured on
# that config with four concurrent requests: four 200s at 1.01, 2.02,
# 3.02 and 4.03 seconds, no 429. A client with a 10-second timeout gets
# silence rather than an answer it can act on.
#
# Asking the semaphore itself, and only it, removes the disagreement:
# a slot is free or it is not, and "not" is a 429 rather than a wait.
# `active_exec` survives as the number `/v1/system` reports, now
# maintained by this object rather than by each handler. The production
# semaphore is loop-independent because raw MCP scripts are dispatched via
# a worker path as well as by HTTP.
class ExecSlot:
    """A concurrency slot, taken without blocking or not at all (#333)."""

    __slots__ = ("_cfg", "_sem", "_held", "_counter_lock")

    def __init__(self, cfg: dict) -> None:
        """Wrap the semaphore the configuration already holds for this bridge."""
        self._cfg = cfg
        self._sem = cfg["semaphore"]
        self._held = False
        self._counter_lock = cfg.setdefault("_exec_slot_counter_lock", threading.Lock())

    async def try_acquire(self) -> bool:
        """Take a slot if one is free right now, never waiting for it."""
        acquire_nowait = getattr(self._sem, "try_acquire_nowait", None)
        if callable(acquire_nowait):
            if not acquire_nowait():
                return False
        else:
            # Test/legacy configurations may still provide asyncio.Semaphore.
            # Its fast path is atomic within one loop; production uses the
            # loop-independent semaphore above so a slot cannot cross loops.
            if self._sem.locked():
                return False
            await self._sem.acquire()
        self._held = True
        with self._counter_lock:
            self._cfg["active_exec"] += 1
        return True

    def release(self) -> None:
        """Give the slot back; safe to call when none was taken."""
        if not self._held:
            return
        self._held = False
        with self._counter_lock:
            self._cfg["active_exec"] -= 1
        self._sem.release()


def too_many_concurrent(ctx, request_id: str) -> web.Response:
    """The 429 every over-capacity exec request now actually receives."""
    ctx.record_request(is_error=True, count_request=False)
    return err_json(ctx, "too many concurrent exec requests",
                    status=429, request_id=request_id)
