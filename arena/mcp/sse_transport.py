"""The legacy SSE transport of MCP: what a stream holds, and how an answer gets onto it (#753)."""
# `GET /sse` opens a stream and names a `/messages?session_id=...` path. A request
# posted there was run and its answer thrown away: the stream carried the first
# `event: endpoint` and then nothing but keepalives, so a client waited for the
# answer to `initialize` for ever while its `tools/call` did run.
#
# Here a stream owns a queue. The POST is answered 202 at once and the request
# runs apart from that connection; its answer is written to the stream as
# `event: message`.
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

__all__ = ["BACKLOG", "KEEPALIVE_S", "SseStream", "answer_on_stream", "frame", "pump", "refusal", "sse_refusal", "undelivered"]

#: Requests a stream may have accepted and not yet written the answer of.
#: Past it a POST is refused before anything runs: a reader that stopped
#: reading must not make the server keep answers without end.
BACKLOG = 64
#: A comment line this often keeps a quiet stream from being cut as idle.
KEEPALIVE_S = 15.0

Rpc = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]


class SseStream:
    """One open stream: the answers waiting to be written, and how many requests it owes one to."""

    def __init__(self) -> None:
        """Start open and empty."""
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.owed = 0
        self.open = True
        self.tasks: set[asyncio.Task[None]] = set()

    def reserve(self) -> bool:
        """Take a place for one more request, or say there is none."""
        if self.owed >= BACKLOG:
            return False
        self.owed += 1
        return True

    def release(self) -> None:
        """Give a place back: the answer was written, or there is none to write."""
        self.owed -= 1


def frame(answer: dict[str, Any]) -> bytes:
    """One `event: message` carrying the JSON-RPC object."""
    # ASCII only: an id that is half a surrogate pair comes back in the answer
    # and cannot be encoded as UTF-8, which would end the stream for every
    # answer after it. Escaped, the data is also one line whatever it holds.
    return b"event: message\ndata: " + json.dumps(answer, ensure_ascii=True).encode("ascii") + b"\n\n"


def refusal(msg: Any, code: int, text: str) -> dict[str, Any]:
    """The JSON-RPC error for a message that was not run."""
    rid = msg.get("id") if isinstance(msg, dict) else None
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": text}}


def sse_refusal(msg: Any, stream: SseStream | None) -> tuple[int, dict[str, Any] | None]:
    """The HTTP status and the JSON-RPC error for a message that will not be run, or `(0, None)`."""
    # A message that is not refused has taken its place on the stream.
    if not isinstance(msg, dict):
        return 400, refusal(msg, -32600, "Invalid Request: one JSON-RPC object per POST")
    if stream is None or not stream.open:
        return 404, refusal(msg, -32001, "no open SSE stream for this session_id: open GET /sse and post to the path it names")
    if not stream.reserve():
        return 503, refusal(msg, -32000, f"the stream owes {BACKLOG} answers it has not been able to write: read it, then send again")
    return 0, None


async def pump(stream: SseStream, write: Callable[[bytes], Awaitable[None]], keepalive_s: float = KEEPALIVE_S) -> None:
    """Write each answer as it arrives, and a keepalive when none did in time. Ends when `write` raises."""
    waiting: asyncio.Task[dict[str, Any]] | None = None
    try:
        while True:
            # One getter kept across keepalives. `wait_for` would cancel it at
            # each timeout, and a cancelled `Queue.get` can take an answer with it.
            waiting = waiting or asyncio.ensure_future(stream.queue.get())
            done, _ = await asyncio.wait({waiting}, timeout=keepalive_s)
            if not done:
                await write(b": keepalive\n\n")
                continue
            answer, waiting = waiting.result(), None
            try:
                await write(frame(answer))
            except BaseException:
                # Taken off the queue and not sent: back it goes, to be counted with the rest.
                stream.queue.put_nowait(answer)
                raise
            stream.release()
    finally:
        stream.open = False
        _stop_waiting(stream, waiting)


def _stop_waiting(stream: SseStream, waiting: asyncio.Task[dict[str, Any]] | None) -> None:
    """End the getter; an answer it had already taken goes back on the queue."""
    if waiting is None:
        return
    if waiting.done() and not waiting.cancelled():
        stream.queue.put_nowait(waiting.result())
    waiting.cancel()


def undelivered(stream: SseStream) -> list[Any]:
    """The ids of the answers a closed stream still held: each request ran and its caller was not told."""
    ids = []
    while not stream.queue.empty():
        ids.append(stream.queue.get_nowait().get("id"))
    return ids


async def answer_on_stream(stream: SseStream, rpc: Rpc, msg: dict[str, Any], log_error: Callable[..., None]) -> None:
    """Run one accepted request and put its answer on the stream it came for."""
    try:
        answer = await rpc(msg)
    # Every failure, on purpose: the caller has a 202 and no other way to hear of it.
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        answer = refusal(msg, -32603, f"{type(exc).__name__}: {exc}")
    if answer is None:
        # A notification: nothing to say.
        stream.release()
        return
    if not stream.open:
        # It ran, and the reader is gone. The 202 is long sent; the log is the only place left to say so.
        stream.release()
        log_error(f"MCP SSE: the answer to request id {msg.get('id')!r} ({msg.get('method')}) was not delivered: the stream had closed")
        return
    stream.queue.put_nowait(answer)
