"""The SSE transport of the standalone MCP server: a stream per session, in threads (#753)."""
# The same contract as the bridge's (`arena.mcp.sse_transport`): the POST is
# answered 202 at once, the request runs in its own thread, and its answer is
# written to the stream of the session as `event: message`. That server is
# `http.server` with a thread per connection, so the queue is `queue.Queue`.
from __future__ import annotations

import queue
import threading
from collections.abc import Callable
from typing import Any

from arena.mcp.sse_transport import BACKLOG, KEEPALIVE_S, refusal, settle, written

__all__ = ["ThreadStream", "answer_on_stream", "pump", "run_apart", "undelivered"]

Rpc = Callable[[dict[str, Any]], dict[str, Any] | None]


class ThreadStream:
    """One open stream: the answers waiting to be written, and how many requests it owes one to."""

    def __init__(self) -> None:
        """Start open and empty."""
        self.queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.owed = 0
        self.open = True
        self._lock = threading.Lock()

    # `open` changes and is asked under the lock, together with what depends on it.
    # Asked apart, a POST could take a place on a stream that closed in between and
    # run a request nobody would hear of, and a worker could queue its answer after
    # the closed stream had been emptied, where it is neither written nor logged.

    def reserve(self) -> bool:
        """Take a place for one more request, or say there is none: the stream is closed or owes its backlog."""
        with self._lock:
            if not self.open or self.owed >= BACKLOG:
                return False
            self.owed += 1
            return True

    def release(self) -> None:
        """Give a place back: the answer was written, or there is none to write."""
        with self._lock:
            self.owed -= 1

    def publish(self, answer: dict[str, Any]) -> bool:
        """Queue the answer for the reader, or say the reader is gone."""
        with self._lock:
            if not self.open:
                return False
            self.queue.put(answer)
            return True

    def close(self) -> None:
        """No reader any more: nothing is accepted and nothing is queued from here on."""
        with self._lock:
            self.open = False


def pump(stream: ThreadStream, write: Callable[[bytes], None], keepalive_s: float = KEEPALIVE_S) -> None:
    """Write each answer as it arrives, and a keepalive when none did in time. Ends when `write` raises."""
    try:
        while True:
            try:
                answer = stream.queue.get(timeout=keepalive_s)
            except queue.Empty:
                write(b": keepalive\n\n")
                continue
            try:
                write(written(answer))
            except BaseException:
                # Taken off the queue and not sent: back it goes, to be counted with the rest.
                stream.queue.put(answer)
                raise
            stream.release()
    finally:
        stream.close()


def undelivered(stream: ThreadStream) -> list[Any]:
    """The ids of the answers a closed stream still held: each request ran and its caller was not told."""
    ids = []
    while True:
        try:
            ids.append(stream.queue.get_nowait().get("id"))
        except queue.Empty:
            return ids


def answer_on_stream(stream: ThreadStream, rpc: Rpc, msg: dict[str, Any], log: Callable[[str], Any]) -> None:
    """Run one accepted request and put its answer on the stream it came for."""
    try:
        answer = rpc(msg)
    # Every failure, on purpose: the caller has a 202 and no other way to hear of it.
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        answer = refusal(msg, -32603, f"{type(exc).__name__}: {exc}")
    settle(stream, msg, answer, log)


def run_apart(stream: ThreadStream, rpc: Rpc, msg: dict[str, Any], log: Callable[[str], Any]) -> threading.Thread | None:
    """Start an accepted request in its own thread, so the POST that brought it can be answered now."""
    worker = threading.Thread(target=answer_on_stream, args=(stream, rpc, msg, log), daemon=True, name="mcp-sse-request")
    try:
        worker.start()
    except RuntimeError:
        # The system gave no thread. Nothing runs, so the place goes back and the caller is told.
        stream.release()
        return None
    return worker
