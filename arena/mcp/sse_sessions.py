"""Per-session SSE state: a bounded reply queue and the dispatches still running."""
from __future__ import annotations

import asyncio
from typing import Any

# How many unsent replies one open stream may hold. A client that stops reading
# while requests keep arriving used to grow an unbounded queue until the bridge
# ran out of memory (Sourcery and CodeRabbit, #748); past this many, the reply is
# dropped and the log says so, rather than the process dying for every session.
REPLY_BACKLOG = 256

_CLOSED = object()


def closed_message() -> object:
    """The marker that ends a session's stream."""
    return _CLOSED


def is_closed(message: Any) -> bool:
    """Whether `message` is the end-of-stream marker."""
    return message is _CLOSED


def new_state(created: int) -> dict[str, Any]:
    """A fresh session: an empty bounded queue and an empty in-flight set."""
    return {
        "created": created,
        "sse_queue": asyncio.Queue(maxsize=REPLY_BACKLOG),
        "inflight": set(),
    }


def queue_of(state: Any) -> asyncio.Queue | None:
    """The session's reply queue, or None when `state` is not a live session."""
    queue = state.get("sse_queue") if isinstance(state, dict) else None
    return queue if isinstance(queue, asyncio.Queue) else None


def publish(state: Any, message: Any) -> bool:
    """Queue one server message; False when the reader is too far behind."""
    queue = queue_of(state)
    if queue is None:
        return False
    try:
        queue.put_nowait(message)
    except asyncio.QueueFull:
        return False
    return True


def push_closed(state: Any) -> None:
    """End the stream even when the client has stopped reading its replies."""
    queue = queue_of(state)
    if queue is None:
        return
    while True:
        try:
            queue.put_nowait(_CLOSED)
            return
        except asyncio.QueueFull:
            try:
                queue.get_nowait()  # the oldest unsent reply, dropped to make room for the end
            except asyncio.QueueEmpty:
                return


def track(state: Any, task: asyncio.Task) -> None:
    """Remember a dispatch, so closing the session can stop it."""
    inflight = state.get("inflight") if isinstance(state, dict) else None
    if isinstance(inflight, set):
        inflight.add(task)


def untrack(state: Any, task: asyncio.Task) -> None:
    """Forget a dispatch that has finished."""
    inflight = state.get("inflight") if isinstance(state, dict) else None
    if isinstance(inflight, set):
        inflight.discard(task)


def cancel_inflight(state: Any) -> int:
    """Cancel the dispatches still running for a closed session; returns how many."""
    inflight = state.get("inflight") if isinstance(state, dict) else None
    if not isinstance(inflight, set):
        return 0
    running = [task for task in inflight if not task.done()]
    for task in running:
        task.cancel()
    inflight.clear()
    return len(running)


__all__ = [
    "REPLY_BACKLOG",
    "cancel_inflight",
    "closed_message",
    "is_closed",
    "new_state",
    "publish",
    "push_closed",
    "queue_of",
    "track",
    "untrack",
]
