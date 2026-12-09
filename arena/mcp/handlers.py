"""Handlers for MCP Streamable HTTP, SSE and WebSocket transports."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import aiohttp
from aiohttp import web

from arena.handler_context import McpHandlerContext
from arena.handler_helpers import authed
from arena.mcp.sdk_gate import SdkGate


@dataclass(frozen=True)
class McpHandlers:
    mcp_post: Callable[..., Any]
    mcp_delete: Callable[..., Any]
    sse: Callable[..., Any]
    sse_messages: Callable[..., Any]
    ws: Callable[..., Any]
    mcp_servers: Callable[..., Any]
    mcp_custom_remove: Callable[..., Any]


def _ws_extension_reply(data: dict) -> dict | None:
    """The answer to the subscribe/unsubscribe extension, or None for an ordinary JSON-RPC message."""
    method = data.get("method", "")
    if method == "subscribe":
        return {"jsonrpc": "2.0", "id": data.get("id"),
                "result": {"subscribed": (data.get("params") or {}).get("topic", "default")}}
    if method == "unsubscribe":
        return {"jsonrpc": "2.0", "id": data.get("id"),
                "result": {"unsubscribed": True}}
    return None


async def _ws_reply(ctx: McpHandlerContext, data: dict) -> dict | None:
    """What one decoded message is answered with; None when nothing is to be sent."""
    reply = _ws_extension_reply(data)
    if reply is not None:
        return reply
    if data.get("method", "") != "tools/call":
        return ctx.handle_rpc(data)
    loop = asyncio.get_running_loop()
    return await asyncio.wait_for(
        loop.run_in_executor(ctx.executor, ctx.handle_rpc, data),
        timeout=210,
    )


async def _ws_answer(ctx: McpHandlerContext, ws: web.WebSocketResponse, text: str) -> None:
    """Answer one text frame; a frame that cannot be handled gets an error and the connection stays open."""
    try:
        resp = await _ws_reply(ctx, json.loads(text))
        if resp is not None:
            await ws.send_json(resp)
    except Exception as e:
        await ws.send_json({"jsonrpc": "2.0", "error": {"code": -32603, "message": str(e)}})


def _ws_handler(ctx: McpHandlerContext) -> Callable[..., Any]:
    async def handle_ws(request: web.Request) -> web.WebSocketResponse:
        """WebSocket MCP transport — full-duplex JSON-RPC."""
        r = ctx.require_auth(request)
        if r:
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({"jsonrpc": "2.0", "error": {"code": -32001, "message": "unauthorized"}})
            await ws.close()
            return ws
        ctx.record_request()
        ws = web.WebSocketResponse()
        await ws.prepare(request)

        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                await _ws_answer(ctx, ws, msg.data)
            elif msg.type == aiohttp.WSMsgType.ERROR:
                ctx.log_error("[WS] Connection error: %s", ws.exception())
                break
            elif msg.type == aiohttp.WSMsgType.CLOSE:
                break

        return ws

    return handle_ws


def _server_entry(mgr: Any, name: str, cfg: dict) -> dict:
    """One registered external MCP server; its tools are asked for only while it runs."""
    running = mgr.status(name)["running"]
    tools: list[str] = []
    if running:
        try:
            tools = [t.get("name", "") for t in mgr.list_tools(name)]
        except Exception:
            tools = []
    return {
        "name": name,
        "command": cfg.get("command", ""),
        "args": cfg.get("args", []),
        "running": running,
        "tools": tools,
    }


def _custom_tool_steps(spec: dict) -> tuple[str, list[dict]]:
    """What a custom tool wraps, as text and as a list of steps (empty unless it is a composite)."""
    steps = spec.get("steps")
    if isinstance(steps, list) and steps:
        wraps = "composite: " + ", ".join(
            f"{s.get('id')}->{s.get('tool')}" for s in steps)
        return wraps, [{"id": s.get("id"), "tool": s.get("tool")} for s in steps]
    return (spec.get("call") or {}).get("tool", ""), []


def _custom_tool_entry(spec: dict) -> dict:
    """One agent-authored custom tool, as the Dashboard shows it."""
    schema = spec.get("inputSchema") or {}
    wraps, step_list = _custom_tool_steps(spec)
    return {
        "name": spec.get("name", ""),
        "description": spec.get("description", ""),
        "risk": spec.get("risk", "medium"),
        "wraps": wraps,
        "steps": step_list,
        "params": list((schema.get("properties") or {}).keys()),
        "required": schema.get("required", []),
    }


def _mcp_servers_handler(ctx: McpHandlerContext) -> Callable[..., Any]:
    @authed(ctx)
    async def handle_v1_mcp_servers(request: web.Request) -> web.Response:
        """GET /v1/mcp/servers -- registered external MCP servers + status.

        Powers the Dashboard MCP tab. Lives in the MCP handler layer
        (v4.100.0 relocation out of the system layer) next to the MCP
        transports, because MCP-server monitoring is an MCP concern."""
        from arena.mcp_client import get_manager

        def _gather() -> dict:
            mgr = get_manager()
            out = [_server_entry(mgr, name, cfg) for name, cfg in sorted(mgr.servers().items())]
            # Agent-authored custom tools are part of the same MCP surface.
            from arena.mcp import custom_tools as _ct
            ctools = [_custom_tool_entry(spec) for spec in _ct.list_tools()]
            return {"ok": True, "count": len(out), "servers": out,
                    "custom_tools": ctools}

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(ctx.executor, _gather)
        return ctx.cors_json_response(result)

    return handle_v1_mcp_servers


def _custom_remove_handler(ctx: McpHandlerContext) -> Callable[..., Any]:
    @authed(ctx)
    async def handle_v1_mcp_custom_remove(request: web.Request) -> web.Response:
        """POST /v1/mcp/custom/remove -- revoke an agent-authored custom tool.

        Operator action (token-authed, no approval gate). MCP layer
        (v4.100.0 relocation)."""
        from arena.mcp import custom_tools as _ct
        try:
            body = await request.json()
        except Exception:
            body = {}
        name = str((body or {}).get("name", "") or "").strip()
        if not name:
            return ctx.cors_json_response({"ok": False, "error": "missing 'name'"}, status=400)
        res = _ct.remove_tool(name)
        return ctx.cors_json_response(res, status=200 if res.get("ok") else 404)

    return handle_v1_mcp_custom_remove


def make_mcp_handlers(ctx: McpHandlerContext) -> McpHandlers:
    gate = SdkGate(ctx)

    @authed(ctx)
    async def handle_mcp_post(request: web.Request) -> web.StreamResponse:
        """MCP Streamable HTTP — main endpoint, served by the SDK."""
        return await gate.serve(request, lambda sdk: sdk.streamable)

    @authed(ctx)
    async def handle_mcp_delete(request: web.Request) -> web.StreamResponse:
        """Close an MCP Streamable HTTP session, served by the SDK."""
        return await gate.serve(request, lambda sdk: sdk.streamable_delete)

    @authed(ctx)
    async def handle_sse(request: web.Request) -> web.StreamResponse:
        """Legacy SSE transport: the event stream, served by the SDK."""
        return await gate.serve(request, lambda sdk: sdk.sse_stream)

    @authed(ctx)
    async def handle_sse_messages(request: web.Request) -> web.StreamResponse:
        """Legacy SSE transport: client messages, served by the SDK."""
        return await gate.serve(request, lambda sdk: sdk.sse_message)

    return McpHandlers(
        mcp_post=handle_mcp_post,
        mcp_delete=handle_mcp_delete,
        sse=handle_sse,
        sse_messages=handle_sse_messages,
        ws=_ws_handler(ctx),
        mcp_servers=_mcp_servers_handler(ctx),
        mcp_custom_remove=_custom_remove_handler(ctx),
    )
