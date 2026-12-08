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


async def serve_asgi(
    request: web.Request,
    app: ASGIApp,
    *,
    headers: dict[str, str] | None = None,
    poll: float = 0.2,
) -> web.StreamResponse:
    """Run one ASGI call for this request and return the response it produced."""
    body_read = False
    gone = asyncio.Event()
    response: web.StreamResponse | None = None

    async def receive() -> dict:
        nonlocal body_read
        if not body_read:
            chunk = await request.content.readany()
            if chunk:
                return {"type": "http.request", "body": chunk, "more_body": True}
            body_read = True
            return {"type": "http.request", "body": b"", "more_body": False}
        while not gone.is_set():
            transport = request.transport
            if transport is None or transport.is_closing():
                gone.set()
                break
            try:
                await asyncio.wait_for(gone.wait(), poll)
            except asyncio.TimeoutError:
                pass
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        nonlocal response
        if message["type"] == "http.response.start":
            response = web.StreamResponse(status=message["status"])
            for key, value in message.get("headers", []):
                name = key.decode("latin-1")
                if name.lower() not in ("transfer-encoding", "connection"):
                    response.headers.add(name, value.decode("latin-1"))
            for name, value in (headers or {}).items():
                response.headers.setdefault(name, value)
            return
        if message["type"] == "http.response.body":
            if response is None:
                raise RuntimeError("the ASGI application sent a body before its start message")
            try:
                if not response.prepared:
                    await response.prepare(request)
                body = message.get("body", b"")
                if body:
                    await response.write(body)
                if not message.get("more_body", False):
                    await response.write_eof()
            except ConnectionError:
                gone.set()

    try:
        await app(_scope(request), receive, send)
    finally:
        gone.set()
    if response is None:
        return web.Response(status=500, text="the ASGI application sent no response")
    if not response.prepared:
        try:
            await response.prepare(request)
            await response.write_eof()
        except ConnectionError:
            pass
    return response
