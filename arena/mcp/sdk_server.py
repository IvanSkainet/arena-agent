"""The MCP server on the official SDK, mounted behind the bridge's own auth."""
# Tools come from the same dispatcher as before (`ctx.handle_rpc`), so the kill switch, policy and
# audit stay where they were. The SDK owns the protocol: versions, sessions and the wire format.
from __future__ import annotations

import asyncio
import contextvars
import json
from typing import Any

from aiohttp import web

# Codacy's analyzer does not install project dependencies, so it cannot resolve the mcp package.
from mcp.server import Server, ServerRequestContext  # pylint: disable=no-name-in-module
from mcp.server.caching import CacheHint  # pylint: disable=no-name-in-module
from mcp.server.sse import SseServerTransport  # pylint: disable=no-name-in-module
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager  # pylint: disable=no-name-in-module
from mcp.shared.exceptions import MCPError  # pylint: disable=no-name-in-module
from mcp.types import (  # pylint: disable=no-name-in-module
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    Tool,
)

from arena.constants import VERSION
from arena.handler_context import McpHandlerContext
from arena.mcp import catalogue
from arena.mcp.asgi_aiohttp import serve_asgi
from arena.web_utils import CORS_HEADERS

TOOL_CALL_S = 210.0
# The selection `/mcp?tools=...` asked for, for the one request being answered; None means the full catalogue.
_SELECTION: contextvars.ContextVar[catalogue.Selection | None] = contextvars.ContextVar(
    "mcp_catalogue_selection", default=None)
MAX_BODY_BYTES = 50 * 1024 * 1024
_ACCEPT = (b"accept", b"application/json, text/event-stream")


def _sdk_request_id(request_context: Any) -> Any:
    request_id = getattr(request_context, "request_id", 0)
    return 0 if request_id is None else request_id


def _accepting_both(app: Any) -> Any:
    # The bridge has always answered whatever a client accepts; the SDK refuses a request that does not list both types.
    async def wrapped(scope: dict, receive: Any, send: Any) -> None:
        headers = [(k, v) for k, v in scope["headers"] if k != _ACCEPT[0]]
        await app({**scope, "headers": [*headers, _ACCEPT]}, receive, send)

    return wrapped


_MAX_ID_CHARS = 256


def _id_is_usable(value: Any) -> bool:
    if isinstance(value, str):
        return len(value) <= _MAX_ID_CHARS
    return isinstance(value, int) and not isinstance(value, bool)


def _is_request_or_notification(message: Any) -> bool:
    return isinstance(message, dict) and message.get("jsonrpc") == "2.0" and isinstance(message.get("method"), str)


def _refused(body: bytes, *, require_method: bool) -> dict[str, Any] | None:
    try:
        message = json.loads(body)
    except RecursionError:
        return _error_body(-32700, "Parse error: the body is nested too deeply")
    except ValueError:
        return None
    if require_method and not _is_request_or_notification(message):
        return _error_body(-32600, 'Invalid Request: a message needs "jsonrpc": "2.0" and a string "method"')
    if not isinstance(message, dict):
        return None
    return _id_refusal(message)


def _id_refusal(message: dict[str, Any]) -> dict[str, Any] | None:
    if "id" not in message or _id_is_usable(message["id"]):
        return None
    return _error_body(-32600, "Invalid Request: id must be a string of at most 256 characters or an integer")


def _error_body(code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}


async def _send_json(send: Any, status: int, payload: dict[str, Any]) -> None:
    data = json.dumps(payload).encode()
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]})
    await send({"type": "http.response.body", "body": data})


def _is_selection_refusal(body: bytes) -> bool:
    try:
        message = json.loads(body)
    except ValueError:
        return False
    error = message.get("error") if isinstance(message, dict) else None
    if not isinstance(error, dict) or error.get("code") != -32602:
        return False
    return str(error.get("message", "")).startswith(catalogue.PARAM + ":")


def _is_json_start(message: dict) -> bool:
    ctype = next((v for k, v in message.get("headers", []) if k.lower() == b"content-type"), b"")
    return b"application/json" in ctype


def _selection_refusal_as_400(app: Any) -> Any:
    # The SDK answers a refused selection with 400 on its versioned branch but with 200 on its legacy JSON branch.
    # A JSON answer is held until its body is complete and then sent with the status it earns; a streamed answer
    # is passed through as it comes.
    async def wrapped(scope: dict, receive: Any, send: Any) -> None:
        held_start: list[dict[str, Any]] = []
        body = bytearray()

        async def intercept(message: dict) -> None:
            if message["type"] == "http.response.start":
                if _is_json_start(message):
                    held_start.append(message)
                else:
                    await send(message)
                return
            if not held_start:
                await send(message)
                return
            start = held_start[0]
            body.extend(message.get("body", b""))
            if message.get("more_body", False):
                return
            status = 400 if _is_selection_refusal(bytes(body)) else start["status"]
            await send({**start, "status": status})
            await send({"type": "http.response.body", "body": bytes(body), "more_body": False})

        await app(scope, receive, intercept)

    return wrapped


def _refusing_invalid(app: Any, *, require_method: bool = False) -> Any:
    # The SDK drops a request whose id it cannot parse as a notification and answers 202, so the refusal has to come first.
    async def wrapped(scope: dict, receive: Any, send: Any) -> None:
        body = bytearray()
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            if len(body) > MAX_BODY_BYTES:
                await _send_json(send, 413, _error_body(-32600, "Request body is too large"))
                return
            more = message.get("more_body", False)
        refusal = _refused(bytes(body), require_method=require_method)
        if refusal is not None:
            await _send_json(send, 400, refusal)
            return
        replay = [{"type": "http.request", "body": bytes(body), "more_body": False}]

        async def replayed() -> dict:
            return replay.pop() if replay else await receive()

        await app(scope, replayed, send)

    return wrapped


def _selected(tools: list[dict[str, Any]], wanted: catalogue.Selection | None) -> list[dict[str, Any]]:
    """The tools of the selection the request asked for; a name that matches nothing is refused."""
    if wanted is None:
        return tools
    unknown = catalogue.unknown_names(wanted, [t["name"] for t in tools])
    if unknown:
        raise MCPError(-32602, f"{catalogue.PARAM}: no such set, group or tool: " + ", ".join(unknown))
    return catalogue.filter_tools(tools, wanted)


class SdkMcp:
    def __init__(self, ctx: McpHandlerContext) -> None:
        """Expose the bridge dispatcher through the SDK server."""
        self._ctx = ctx
        self._server = Server(
            "arena-unified-bridge",
            version=VERSION,
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
            cache_hints={"tools/list": CacheHint(ttl_ms=1000, scope="private")},
        )
        self._manager = StreamableHTTPSessionManager(
            app=self._server,
            json_response=True,
            stateless=True,
            max_request_body_size=MAX_BODY_BYTES,
        )
        self._sse = SseServerTransport("/messages", max_request_body_size=MAX_BODY_BYTES)
        self._task: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()

    # A coroutine function because the SDK awaits `on_list_tools`; the catalogue itself is built without waiting.
    async def _list_tools(self, _ctx: ServerRequestContext[Any], _params: PaginatedRequestParams | None) -> ListToolsResult:
        out = self._ctx.handle_rpc({"jsonrpc": "2.0", "id": 0, "method": "tools/list", "params": {}})
        if out is None or "result" not in out:
            raise MCPError(-32603, "bridge returned no catalogue for tools/list")
        tools = _selected(out["result"]["tools"], _SELECTION.get())
        return ListToolsResult(tools=[Tool.model_validate(t) for t in tools])

    async def _call_tool(
        self, request_context: ServerRequestContext[Any], params: CallToolRequestParams
    ) -> CallToolResult:
        request_id = _sdk_request_id(request_context)
        msg = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": params.name, "arguments": params.arguments or {}},
        }
        try:
            out = await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(self._ctx.executor, self._ctx.handle_rpc, msg),
                timeout=TOOL_CALL_S,
            )
        except asyncio.TimeoutError:
            raise MCPError(-32000, "MCP tools/call timed out in bridge transport; the tool may still be running") from None
        if out is None:
            # The settlement rule of master's `sse_transport.settle`: an answer that never came means the
            # RPC layer took the message for a notification — said as an invalid request, not as a fault.
            raise MCPError(-32600, "Invalid Request: this method is a notification, it is not answered and takes no id")
        if "error" in out:
            raise MCPError(out["error"]["code"], out["error"]["message"])
        return CallToolResult.model_validate(out["result"])

    async def _hold(self) -> None:
        async with self._manager.run():
            self._ready.set()
            await asyncio.Event().wait()

    async def _ensure_running(self) -> None:
        if self._task is None:
            self._task = asyncio.ensure_future(self._hold())
        task = self._task
        ready = asyncio.ensure_future(self._ready.wait())
        await asyncio.wait({ready, task}, return_when=asyncio.FIRST_COMPLETED)
        ready.cancel()
        if task.done():
            task.result()

    async def streamable(self, request: web.Request) -> web.StreamResponse:
        try:
            wanted = catalogue.parse(request.query.get(catalogue.PARAM))
        except ValueError as refused:
            return web.json_response(_error_body(-32602, str(refused)), status=400, headers=CORS_HEADERS)
        token = _SELECTION.set(wanted)
        try:
            await self._ensure_running()
            app = _accepting_both(_refusing_invalid(self._manager.handle_request))
            if wanted is not None:
                app = _selection_refusal_as_400(app)
            return await serve_asgi(request, app, headers=CORS_HEADERS)
        finally:
            _SELECTION.reset(token)

    async def streamable_delete(self, request: web.Request) -> web.StreamResponse:
        await self._ensure_running()
        return await serve_asgi(request, self._manager.handle_request, headers=CORS_HEADERS)

    async def sse_stream(self, request: web.Request) -> web.StreamResponse:
        async def app(scope: dict, receive: Any, send: Any) -> None:
            async with self._sse.connect_sse(scope, receive, send) as streams:
                await self._server.run(streams[0], streams[1], self._server.create_initialization_options())

        return await serve_asgi(request, app, headers=CORS_HEADERS)

    async def sse_message(self, request: web.Request) -> web.StreamResponse:
        return await serve_asgi(request, _refusing_invalid(self._sse.handle_post_message, require_method=True), headers=CORS_HEADERS)
