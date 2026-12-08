"""Run an ASGI application inside an aiohttp handler, one call per request (#732, variant C).

The MCP SDK exposes its HTTP entry points as ASGI callables. Mounting them here keeps one
listener and one auth path: the request is passed to the SDK as an ASGI call, and the messages
the SDK sends back are written to the aiohttp response as they come.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

ASGIApp = Callable[..., Awaitable[None]]


def _scope(request: web.Request) -> dict[str, Any]:
    transport = request.transport
    peer = transport.get_extra_info("peername") if transport else None
    sock = transport.get_extra_info("sockname") if transport else None
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": f"{request.version.major}.{request.version.minor}",
        "method": request.method,
        "scheme": request.scheme,
        "path": request.path,
        "raw_path": request.raw_path.split("?")[0].encode("latin-1"),
        "query_string": request.query_string.encode("latin-1"),
        "root_path": "",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in request.headers.items()],
        "client": tuple(peer[:2]) if peer else None,
        "server": tuple(sock[:2]) if sock else None,
        "state": {},
    }


_HOP_BY_HOP = ("transfer-encoding", "connection")


class _Exchange:
    """The state of one ASGI call: what the application receives and what it sends back."""

    def __init__(self, request: web.Request, headers: dict[str, str] | None, poll: float) -> None:
        self.request = request
        self.headers = headers or {}
        self.poll = poll
        self.body_read = False
        self.gone = asyncio.Event()
        self.response: web.StreamResponse | None = None

    async def receive(self) -> dict:
        if not self.body_read:
            return await self._request_body()
        await self._until_gone()
        return {"type": "http.disconnect"}

    async def _request_body(self) -> dict:
        chunk = await self.request.content.readany()
        if chunk:
            return {"type": "http.request", "body": chunk, "more_body": True}
        self.body_read = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _until_gone(self) -> None:
        while not self.gone.is_set():
            transport = self.request.transport
            if transport is None or transport.is_closing():
                self.gone.set()
                return
            try:
                await asyncio.wait_for(self.gone.wait(), self.poll)
            except asyncio.TimeoutError:
                pass

    async def send(self, message: dict) -> None:
        if message["type"] == "http.response.start":
            self.response = self._response_head(message)
        elif message["type"] == "http.response.body":
            await self._write(message)

    def _response_head(self, message: dict) -> web.StreamResponse:
        response = web.StreamResponse(status=message["status"])
        for key, value in message.get("headers", []):
            name = key.decode("latin-1")
            if name.lower() not in _HOP_BY_HOP:
                response.headers.add(name, value.decode("latin-1"))
        for name, value in self.headers.items():
            response.headers.setdefault(name, value)
        return response

    async def _write(self, message: dict) -> None:
        if self.response is None:
            raise RuntimeError("the ASGI application sent a body before its start message")
        try:
            if not self.response.prepared:
                await self.response.prepare(self.request)
            body = message.get("body", b"")
            if body:
                await self.response.write(body)
            if not message.get("more_body", False):
                await self.response.write_eof()
        except ConnectionError:
            self.gone.set()

    async def result(self) -> web.StreamResponse:
        if self.response is None:
            return web.Response(status=500, text="the ASGI application sent no response")
        if not self.response.prepared:
            try:
                await self.response.prepare(self.request)
                await self.response.write_eof()
            except ConnectionError:
                pass
        return self.response


async def serve_asgi(
    request: web.Request,
    app: ASGIApp,
    *,
    headers: dict[str, str] | None = None,
    poll: float = 0.2,
) -> web.StreamResponse:
    """Run one ASGI call for this request and return the response it produced."""
    exchange = _Exchange(request, headers, poll)
    try:
        await app(_scope(request), exchange.receive, exchange.send)
    finally:
        exchange.gone.set()
    return await exchange.result()
