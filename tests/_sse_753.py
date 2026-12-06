"""#753: what the tests of the SSE transport of the bridge share."""
# Not a test module: a sink for a stream to write into, answers to write, and what the error log was given.
from __future__ import annotations

import asyncio
from typing import Any
from unittest import mock

from arena.mcp import sse_transport as sse

ENDS = ConnectionResetError("the reader went away")


class Sink:
    """What a stream wrote; the write after `ends_after` fails, as a closed connection does."""

    def __init__(self, ends_after: int) -> None:
        """Start empty."""
        self.wrote: list[bytes] = []
        self.ends_after = ends_after
        self.grew: asyncio.Event | None = None

    async def write(self, data: bytes) -> None:
        """Keep the bytes, or fail."""
        if len(self.wrote) >= self.ends_after:
            raise ENDS
        self.wrote.append(data)
        if self.grew:
            self.grew.set()

    async def until(self, seen: Any) -> None:
        """Wait to be told of writes until `seen(wrote)` holds. Bounded, so a stream that never writes fails the test."""
        while not seen(self.wrote):
            self.grew = asyncio.Event()
            try:
                await asyncio.wait_for(self.grew.wait(), 5)
            except asyncio.TimeoutError:
                raise AssertionError(f"the stream wrote {self.wrote!r}") from None


def pieces(count: int) -> Any:
    """The stream has written that many pieces."""
    return lambda wrote: len(wrote) >= count


def piece(data: bytes) -> Any:
    """The stream has written this piece."""
    return lambda wrote: data in wrote


def answer(rid: Any, text: str = "ok") -> dict[str, Any]:
    """A JSON-RPC result."""
    return {"jsonrpc": "2.0", "id": rid, "result": {"text": text}}


# An id is the caller's text, and a caller can put a credential in it.
WORD = "ABCDEFGH" * 3
MARKED_ID = "Bearer " + WORD


def said(log: mock.Mock) -> str:
    """Everything the error log was given."""
    return " ".join(str(call.args[0]) for call in log.call_args_list)


def closed_stream() -> sse.SseStream:
    """A stream whose reader is gone."""
    stream = sse.SseStream()
    stream.close()
    return stream
