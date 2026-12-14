"""The ASGI adapter under the SDK: what it does when the application or the client misbehaves (#790)."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from arena.mcp.asgi_aiohttp import serve_asgi

START = {"type": "http.response.start", "status": 202, "headers": [(b"content-type", b"text/plain")]}


class _Transport:
    """Stands for the connection: `is_closing()` gives the queued answers in turn, then says it is open."""

    def __init__(self, *closing: bool) -> None:
        """Queue the answers and count the questions."""
        self.answers = list(closing)
        self.asked = 0

    def is_closing(self) -> bool:
        """Answer the adapter's poll."""
        self.asked += 1
        return self.answers.pop(0) if self.answers else False

    @staticmethod
    def get_extra_info(name: str) -> None:
        """No peer or socket address: the scope then carries none."""
        assert name in ("peername", "sockname")


def _serve(app: Any, **request_options: Any) -> web.StreamResponse:
    async def main() -> web.StreamResponse:
        return await serve_asgi(make_mocked_request("POST", "/mcp", **request_options), app, poll=0.01)

    return asyncio.run(main())


def test_an_application_that_sends_nothing_gets_a_500() -> None:
    """The client is told the server failed; it is not left waiting on an open connection."""
    async def silent(scope: dict, receive: Any, send: Any) -> None:
        assert scope["type"] == "http"

    response = _serve(silent)
    assert response.status == 500
    assert response.text == "the ASGI application sent no response"


def test_a_body_before_the_start_message_is_an_error_of_the_application() -> None:
    """The adapter does not invent a status for a body it cannot attribute."""
    async def backwards(scope: dict, receive: Any, send: Any) -> None:
        await send({"type": "http.response.body", "body": b"too early"})

    with pytest.raises(RuntimeError, match="sent a body before its start message"):
        _serve(backwards)


def test_a_start_message_alone_is_sent_as_a_complete_empty_response() -> None:
    """An application that returns after the head still gets its status delivered."""
    async def head_only(scope: dict, receive: Any, send: Any) -> None:
        await send(START)

    response = _serve(head_only)
    assert response.status == 202
    assert response.prepared
    assert response.headers["content-type"] == "text/plain"


def test_a_client_that_left_before_the_head_was_written_does_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nobody is there to read the answer; that is not a server error."""
    async def gone(self: web.StreamResponse, request: web.Request) -> None:
        raise ConnectionResetError("peer went away")

    async def head_only(scope: dict, receive: Any, send: Any) -> None:
        await send(START)

    monkeypatch.setattr(web.StreamResponse, "prepare", gone)
    response = _serve(head_only)
    assert response.status == 202
    assert not response.prepared


def test_a_client_that_leaves_mid_stream_is_reported_to_the_application_as_a_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK learns that an SSE reader is gone this way: the failed write ends its wait on `receive`."""
    seen: list[str] = []

    async def broken_pipe(self: web.StreamResponse, data: bytes) -> None:
        raise ConnectionResetError("peer went away")

    async def stream(scope: dict, receive: Any, send: Any) -> None:
        async def listen() -> None:
            seen.append((await receive())["type"])
            seen.append((await receive())["type"])

        listening = asyncio.ensure_future(listen())
        await send(START)
        await asyncio.sleep(0.05)
        assert seen == ["http.request"]
        await send({"type": "http.response.body", "body": b"event: ping\n\n", "more_body": True})
        await asyncio.wait_for(listening, 2)

    monkeypatch.setattr(web.StreamResponse, "write", broken_pipe)
    _serve(stream, transport=_Transport())
    assert seen == ["http.request", "http.disconnect"]


@pytest.mark.parametrize("closing", [(True,), (False, False, True)], ids=["already closed", "closes while the application waits"])
def test_a_closed_connection_is_reported_as_a_disconnect(closing: tuple[bool, ...]) -> None:
    """The adapter looks at the transport itself: aiohttp does not call back when a reader of a stream goes away."""
    seen: list[str] = []

    async def waiting(scope: dict, receive: Any, send: Any) -> None:
        seen.append((await receive())["type"])
        seen.append((await asyncio.wait_for(receive(), 2))["type"])
        await send(START)

    transport = _Transport(*closing)
    _serve(waiting, transport=transport)
    assert seen == ["http.request", "http.disconnect"]
    assert transport.asked == len(closing)


def test_an_empty_last_body_ends_the_response_without_a_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only real bytes are written; a message of a type the adapter does not know is passed over."""
    written: list[bytes] = []

    async def record(self: web.StreamResponse, data: bytes) -> None:
        written.append(data)

    async def app(scope: dict, receive: Any, send: Any) -> None:
        await send({"type": "http.response.debug"})
        await send(START)
        await send({"type": "http.response.body", "body": b"one", "more_body": True})
        await send({"type": "http.response.body"})

    monkeypatch.setattr(web.StreamResponse, "write", record)
    response = _serve(app)
    assert response.prepared
    assert written == [b"one"]
