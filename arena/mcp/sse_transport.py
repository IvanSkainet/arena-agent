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
import math
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from arena.observability.redact import redact_string

__all__ = [
    "BACKLOG", "ID_MAX", "KEEPALIVE_S", "SseStream", "answer_on_stream", "forget_session", "frame", "named", "pump",
    "refusal", "said", "settle", "sse_refusal", "undelivered", "written",
]

#: Requests a stream may have accepted and not yet written the answer of.
#: Past it a POST is refused before anything runs: a reader that stopped
#: reading must not make the server keep answers without end.
BACKLOG = 64
#: A comment line this often keeps a quiet stream from being cut as idle.
KEEPALIVE_S = 15.0
#: The longest request id, in characters. The id comes back in the answer, and an
#: answer waits on the queue of a stream nobody reads: without a limit the caller
#: decides how much the server keeps.
ID_MAX = 256
_SAID_MAX = 80
_NO_STREAM = "no open SSE stream for this session_id: open GET /sse and post to the path it names"

Rpc = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]
Wait = Callable[..., Awaitable[tuple[set[Any], set[Any]]]]


class Stream(Protocol):
    """What the stream of either transport does for a request that was accepted."""

    def publish(self, answer: dict[str, Any]) -> bool:
        """Queue the answer for the reader, or say the reader is gone."""
        raise NotImplementedError

    def release(self) -> None:
        """Give a place back."""


class SseStream:
    """One open stream: the answers waiting to be written, and how many requests it owes one to."""

    def __init__(self) -> None:
        """Start open and empty."""
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.owed = 0
        self.open = True
        self.tasks: set[asyncio.Task[None]] = set()

    def reserve(self) -> bool:
        """Take a place for one more request, or say there is none: the stream is closed or owes its backlog."""
        if not self.open or self.owed >= BACKLOG:
            return False
        self.owed += 1
        return True

    def release(self) -> None:
        """Give a place back: the answer was written, or there is none to write."""
        self.owed -= 1

    def publish(self, answer: dict[str, Any]) -> bool:
        """Queue the answer for the reader, or say the reader is gone."""
        if not self.open:
            return False
        self.queue.put_nowait(answer)
        return True

    def close(self) -> None:
        """No reader any more: nothing is accepted and nothing is queued from here on."""
        self.open = False


def frame(answer: dict[str, Any]) -> bytes:
    """One `event: message` carrying the JSON-RPC object."""
    # ASCII only: an id that is half a surrogate pair comes back in the answer
    # and cannot be encoded as UTF-8, which would end the stream for every
    # answer after it. Escaped, the data is also one line whatever it holds.
    # `allow_nan=False`: `NaN` and `Infinity` are not JSON, and a client that reads
    # JSON strictly could not read the answer at all. Refused here, `written` says so.
    return b"event: message\ndata: " + json.dumps(answer, ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n\n"


def written(answer: dict[str, Any]) -> bytes:
    """The frame of an answer; of an error with the same id when the answer is not JSON."""
    # A tool can return what `json` cannot write. Raised in the pump that would
    # look like a lost connection and end the stream for every answer after it.
    try:
        return frame(answer)
    except (TypeError, ValueError, RecursionError) as exc:
        return frame(refusal(answer, -32603, f"the answer could not be written as JSON: {type(exc).__name__}"))


def _id_ok(rid: Any) -> bool:
    """JSON-RPC: an id is a string, a number or null. Here a string also has a longest length."""
    if isinstance(rid, str):
        return len(rid) <= ID_MAX
    return rid is None or _is_number(rid)


def _is_number(rid: Any) -> bool:
    """A JSON number. `True` and `False` are `int` to Python and are not numbers to JSON; nor is a float that is not finite."""
    # `json.loads` reads `1e400` as `inf` and takes `NaN` as it stands. Sent back as an id, neither is JSON.
    # An `int` is asked first: `math.isfinite` cannot take one that is too large for a float.
    if isinstance(rid, bool):
        return False
    return isinstance(rid, int) or (isinstance(rid, float) and math.isfinite(rid))


def refusal(msg: Any, code: int, text: str) -> dict[str, Any]:
    """The JSON-RPC error for a message that was not run."""
    rid = msg.get("id") if isinstance(msg, dict) else None
    return {"jsonrpc": "2.0", "id": rid if _id_ok(rid) else None, "error": {"code": code, "message": text}}


def named(msg: dict[str, Any]) -> str:
    """The id and the method of a request for a log line: one line, short, and no credential in it."""
    # Both are the caller's text.
    rid, method = (_shown(msg.get(key))[:_SAID_MAX] for key in ("id", "method"))
    return f"id {rid} ({method})"


def _shown(value: Any) -> str:
    """One value of the caller's for a log line: what looks like a token taken out, then on one line."""
    # In that order. `repr` keeps a line break from starting a forged log line, and
    # it also doubles a backslash: a registered token that holds one is no longer
    # the same text after it, and the redactor would let it through.
    return repr(redact_string(value)) if isinstance(value, str) else redact_string(repr(value))


def said(ids: list[Any]) -> str:
    """The ids of lost answers for a log line, under the same rules as `named`."""
    return f"[{', '.join(_shown(rid) for rid in ids)}]"[:_SAID_MAX * 8]


def _is_call(msg: Any) -> bool:
    """One JSON-RPC 2.0 request or notification: an object that says so and names a method."""
    # An object without a method is an answer, and this server asks its clients nothing to answer.
    return isinstance(msg, dict) and msg.get("jsonrpc") == "2.0" and isinstance(msg.get("method"), str)


def forget_session(sessions: dict[str, Any], session: str) -> None:
    """`DELETE /mcp`: forget a session of the Streamable HTTP transport, and no other."""
    # Both transports keep their sessions in one table. A stream of this transport ends when
    # its reader leaves: taken out of the table here, it would stay open and answer nothing.
    if "sse" not in sessions.get(session, {}):
        sessions.pop(session, None)


def sse_refusal(msg: Any, stream: Any) -> tuple[int, dict[str, Any] | None]:
    """The HTTP status and the JSON-RPC error for a message that will not be run, or `(0, None)`."""
    # A message that is not refused has taken its place on the stream. Whether the
    # stream is open is asked inside `reserve`, in one step with taking the place:
    # in the threaded server the stream can close between two separate questions.
    if not _is_call(msg):
        return 400, refusal(msg, -32600, "Invalid Request: one JSON-RPC 2.0 object with a method per POST")
    if not _id_ok(msg.get("id")):
        return 400, refusal(msg, -32600, f"Invalid Request: an id is a string of at most {ID_MAX} characters, a finite number or null")
    if stream is None:
        return 404, refusal(msg, -32001, _NO_STREAM)
    if stream.reserve():
        return 0, None
    if stream.open:
        return 503, refusal(msg, -32000, f"the stream holds {BACKLOG} messages that are running or not yet written: read it, then send again")
    return 404, refusal(msg, -32001, _NO_STREAM)


async def pump(stream: SseStream, write: Callable[[bytes], Awaitable[None]], keepalive_s: float = KEEPALIVE_S, wait: Wait = asyncio.wait) -> None:
    """Write each answer as it arrives, and a keepalive when none did in time. Ends when `write` raises."""
    # `wait` is `asyncio.wait`. A test passes its own, so that no test waits on a real timer.
    waiting: asyncio.Task[dict[str, Any]] | None = None
    try:
        while True:
            # One getter kept across keepalives. `wait_for` would cancel it at
            # each timeout, and a cancelled `Queue.get` can take an answer with it.
            waiting = waiting or asyncio.ensure_future(stream.queue.get())
            done, _ = await wait({waiting}, timeout=keepalive_s)
            if not done:
                await write(b": keepalive\n\n")
                continue
            answer, waiting = waiting.result(), None
            try:
                await write(written(answer))
            except BaseException:
                # Taken off the queue and not sent: back it goes, to be counted with the rest.
                stream.queue.put_nowait(answer)
                raise
            stream.release()
    finally:
        stream.close()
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
    settle(stream, msg, answer, log_error)


def settle(stream: Stream, msg: dict[str, Any], answer: dict[str, Any] | None, log_error: Callable[..., Any]) -> None:
    """What becomes of the answer to a request that has run: queued for the reader, or accounted for."""
    if "id" not in msg:
        # A notification. JSON-RPC: it is not answered, whatever came of it.
        stream.release()
        return
    if answer is None:
        # The RPC layer answers nothing to what it takes for a notification, and this one
        # came with an id: its sender has a 202 and waits. Said on the stream, not passed over.
        answer = refusal(msg, -32600, "Invalid Request: this method is a notification, it is not answered and takes no id")
    if stream.publish(answer):
        return
    # It ran, and the reader is gone. The 202 is long sent; the log is the only place left to say so.
    stream.release()
    log_error(f"MCP SSE: the answer to request {named(msg)} was not delivered: the stream had closed")
