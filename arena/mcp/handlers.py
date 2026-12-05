"""Handlers for MCP Streamable HTTP, SSE and WebSocket transports."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import aiohttp
from aiohttp import web

from arena.app_keys import APP_MCP_SESSIONS
from arena.exec.client_lifecycle import ClientDisconnected, await_while_client_connected
from arena.handler_context import McpHandlerContext
from arena.handler_helpers import authed
from arena.mcp import sse_sessions
from arena.mcp.runtime import now_ms, sid


@dataclass(frozen=True)
class McpHandlers:
    mcp_post: Callable[..., Any]
    mcp_delete: Callable[..., Any]
    sse: Callable[..., Any]
    sse_messages: Callable[..., Any]
    ws: Callable[..., Any]
    mcp_servers: Callable[..., Any]
    mcp_custom_remove: Callable[..., Any]


def make_mcp_handlers(ctx: McpHandlerContext) -> McpHandlers:
    def _is_script_call(msg: dict[str, Any]) -> bool:
        params = msg.get("params") or {}
        return (msg.get("method") == "tools/call"
                and isinstance(params, dict)
                and params.get("name") == "exec.script")

    def _timeout_answer(msg: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg.get("id"),
                "error": {"code": -32000,
                          "message": "MCP tools/call timed out in bridge transport"}}

    async def _call_tool(request: web.Request, msg: dict[str, Any], *,
                         watch_client: bool) -> dict[str, Any] | None:
        """One `tools/call`: scripts on this loop, everything else in the pool."""
        if _is_script_call(msg) and ctx.handle_rpc_async is not None:
            assert ctx.handle_rpc_async is not None
            call = ctx.handle_rpc_async(msg)
            # Only the in-band transports watch the POST: an SSE reply travels on
            # the stream, so cancelling the script when its POST closes would lose
            # a result the client is still waiting for (Sourcery, #748).
            if watch_client:
                call = await_while_client_connected(request, call)
            return await asyncio.wait_for(call, timeout=210)
        loop = asyncio.get_running_loop()
        return await asyncio.wait_for(
            loop.run_in_executor(ctx.executor, ctx.handle_rpc, msg),
            timeout=210,
        )

    async def _dispatch(request: web.Request, msg: dict[str, Any], *,
                        watch_client: bool = True) -> dict[str, Any] | None:
        """Dispatch one JSON-RPC message and answer a transport failure in its own form."""
        try:
            return await _call_tool(request, msg, watch_client=watch_client)
        except asyncio.TimeoutError:
            return _timeout_answer(msg)

    async def _deliver(state: dict[str, Any], request: web.Request,
                       msg: dict[str, Any]) -> None:
        """Dispatch for an SSE session and publish the reply on its stream."""
        try:
            resp = await _dispatch(request, msg, watch_client=False)
        except ClientDisconnected:
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 -- keep transport errors in JSON-RPC form
            ctx.log_error("[MCP SSE] dispatch failed: %s", exc)
            resp = {"jsonrpc": "2.0", "id": msg.get("id"),
                    "error": {"code": -32603, "message": "Internal error"}}
        # Notifications have no id and must not produce a server message.
        if resp is not None and "id" in msg and not sse_sessions.publish(state, resp):
            ctx.log_error("[MCP SSE] reply dropped: the reader is %s replies behind",
                          sse_sessions.REPLY_BACKLOG)

    @authed(ctx)
    async def handle_mcp_post(request: web.Request) -> web.Response:
        """MCP Streamable HTTP — main endpoint."""
        try:
            msg = await request.json()
        except Exception:
            ctx.record_request(is_error=True, count_request=False)
            return ctx.cors_json_response({"jsonrpc": "2.0", "error": {"code": -32700, "message": "Parse error"}}, status=400)

        # New session on initialize. Keep initialize/list-style calls cheap,
        # but never run a blocking tools/call on the aiohttp event loop: an
        # external MCP server can hang, and the bridge must remain responsive.
        method = msg.get("method")
        if method == "initialize":
            session = sid()
            request.app[APP_MCP_SESSIONS][session] = {"created": now_ms()}
            resp = ctx.handle_rpc(msg)
            return web.json_response(resp, headers={
                "Mcp-Session-Id": session,
                "Access-Control-Allow-Origin": "*",
            })

        if method == "tools/call":
            try:
                resp = await _dispatch(request, msg)
            except ClientDisconnected:
                return web.Response(status=499, headers={"Access-Control-Allow-Origin": "*"})
        else:
            resp = ctx.handle_rpc(msg)
        if resp is None:
            return web.Response(status=204, headers={"Access-Control-Allow-Origin": "*"})
        return web.json_response(resp, headers={"Access-Control-Allow-Origin": "*"})

    @authed(ctx)
    async def handle_mcp_delete(request: web.Request) -> web.Response:
        """Close MCP session."""
        r = ctx.require_auth(request)
        if r:
            return r
        try:
            sess = request.headers.get("Mcp-Session-Id", "")
            state = request.app[APP_MCP_SESSIONS].pop(sess, None)
            if isinstance(state, dict):
                # A deleted session must not keep executing: an `exec.script` still
                # running would apply its side effects with nobody to answer
                # (Sourcery and CodeRabbit, #748). Cancelling the dispatch cancels
                # the child it is waiting for.
                stopped = sse_sessions.cancel_inflight(state)
                if stopped:
                    ctx.log_error("[MCP SSE] %d dispatch(es) cancelled with the session", stopped)
                sse_sessions.push_closed(state)
            return web.Response(status=204, headers={"Access-Control-Allow-Origin": "*"})
        except Exception as e:
            return ctx.cors_json_response({"ok": False, "error": str(e)}, status=500)

    # SSE: keep the response stream open and route every JSON-RPC response
    # through its session queue as an `event: message` frame.
    async def handle_sse(request: web.Request) -> web.StreamResponse:
        """SSE transport — expose the POST endpoint and stream server replies."""
        session = sid()
        sessions = request.app[APP_MCP_SESSIONS]
        state = sse_sessions.new_state(now_ms())
        sessions[session] = state

        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "Access-Control-Allow-Origin": request.headers.get("Origin", "*"),
                "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Mcp-Session-Id, Last-Event-ID, Authorization",
                "Access-Control-Expose-Headers": "Mcp-Session-Id",
            },
        )
        try:
            await resp.prepare(request)
            await resp.write(
                f"event: endpoint\ndata: /messages?session_id={session}\n\n".encode("utf-8"))
            queue = sse_sessions.queue_of(state)
            assert queue is not None
            while True:
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    if sessions.get(session) is not state:
                        break
                    await resp.write(b": keepalive\n\n")
                    continue
                if sse_sessions.is_closed(message):
                    break
                payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
                await resp.write(f"event: message\ndata: {payload}\n\n".encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if sessions.get(session) is state:
                sessions.pop(session, None)

        return resp

    @authed(ctx)
    async def handle_sse_messages(request: web.Request) -> web.Response:
        """Dispatch one request and publish its JSON-RPC response on the SSE stream."""
        try:
            msg = await request.json()
        except Exception:
            ctx.record_request(is_error=True, count_request=False)
            return ctx.cors_json_response(
                {"jsonrpc": "2.0", "id": None,
                 "error": {"code": -32700, "message": "Parse error"}},
                status=400,
            )
        if not isinstance(msg, dict):
            return ctx.cors_json_response(
                {"jsonrpc": "2.0", "id": None,
                 "error": {"code": -32600, "message": "Invalid Request"}},
                status=400,
            )

        session_id = request.query.get("session_id") or request.headers.get("Mcp-Session-Id", "")
        sessions = request.app[APP_MCP_SESSIONS]
        state = sessions.get(session_id)
        queue = state.get("sse_queue") if isinstance(state, dict) else None
        if not isinstance(queue, asyncio.Queue):
            return ctx.cors_json_response(
                {"jsonrpc": "2.0", "id": msg.get("id"),
                 "error": {"code": -32001, "message": "Unknown or inactive SSE session"}},
                status=404,
            )

        # The POST is accepted and the reply travels on the open stream, so a
        # client that closes this connection does not cancel the work it asked
        # for; the task is tracked so deleting the session does stop it.
        task = asyncio.ensure_future(_deliver(state, request, msg))
        sse_sessions.track(state, task)
        task.add_done_callback(lambda finished: sse_sessions.untrack(state, finished))
        return web.Response(status=202, headers={"Access-Control-Allow-Origin": "*"})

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
                try:
                    data = json.loads(msg.data)
                    method = data.get("method", "")

                    # Subscribe/unsubscribe extension.
                    if method == "subscribe":
                        await ws.send_json({"jsonrpc": "2.0", "id": data.get("id"),
                                            "result": {"subscribed": (data.get("params") or {}).get("topic", "default")}})
                        continue
                    if method == "unsubscribe":
                        await ws.send_json({"jsonrpc": "2.0", "id": data.get("id"),
                                            "result": {"unsubscribed": True}})
                        continue

                    if method == "tools/call":
                        resp = await _dispatch(request, data)
                    else:
                        resp = ctx.handle_rpc(data)
                    if resp is not None:
                        await ws.send_json(resp)
                except ClientDisconnected:
                    break
                except Exception as e:
                    await ws.send_json({"jsonrpc": "2.0", "error": {"code": -32603, "message": str(e)}})

            elif msg.type == aiohttp.WSMsgType.ERROR:
                ctx.log_error("[WS] Connection error: %s", ws.exception())
                break
            elif msg.type == aiohttp.WSMsgType.CLOSE:
                break

        return ws

    @authed(ctx)
    async def handle_v1_mcp_servers(_request: web.Request) -> web.Response:
        """GET /v1/mcp/servers -- registered external MCP servers + status.

        Powers the Dashboard MCP tab. Lives in the MCP handler layer
        (v4.100.0 relocation out of the system layer) next to the MCP
        transports, because MCP-server monitoring is an MCP concern."""
        from arena.mcp_client import get_manager

        def _gather() -> dict:
            mgr = get_manager()
            servers = mgr.servers()
            out = []
            for name, cfg in sorted(servers.items()):
                st = mgr.status(name)
                entry = {
                    "name": name,
                    "command": cfg.get("command", ""),
                    "args": cfg.get("args", []),
                    "running": st["running"],
                    "tools": [],
                }
                if st["running"]:
                    try:
                        entry["tools"] = [t.get("name", "") for t in mgr.list_tools(name)]
                    except Exception:
                        entry["tools"] = []
                out.append(entry)
            # Agent-authored custom tools are part of the same MCP surface.
            from arena.mcp import custom_tools as _ct
            ctools = []
            for spec in _ct.list_tools():
                schema = spec.get("inputSchema") or {}
                steps = spec.get("steps")
                if isinstance(steps, list) and steps:
                    wraps = "composite: " + ", ".join(
                        f"{s.get('id')}->{s.get('tool')}" for s in steps)
                    step_list = [{"id": s.get("id"), "tool": s.get("tool")}
                                 for s in steps]
                else:
                    wraps = (spec.get("call") or {}).get("tool", "")
                    step_list = []
                ctools.append({
                    "name": spec.get("name", ""),
                    "description": spec.get("description", ""),
                    "risk": spec.get("risk", "medium"),
                    "wraps": wraps,
                    "steps": step_list,
                    "params": list((schema.get("properties") or {}).keys()),
                    "required": schema.get("required", []),
                })
            return {"ok": True, "count": len(out), "servers": out,
                    "custom_tools": ctools}

        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(ctx.executor, _gather)
        return ctx.cors_json_response(result)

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

    return McpHandlers(
        mcp_post=handle_mcp_post,
        mcp_delete=handle_mcp_delete,
        sse=handle_sse,
        sse_messages=handle_sse_messages,
        ws=handle_ws,
        mcp_servers=handle_v1_mcp_servers,
        mcp_custom_remove=handle_v1_mcp_custom_remove,
    )
