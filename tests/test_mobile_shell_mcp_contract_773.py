"""Exercise MCP mobile.shell through the actual authenticated HTTP handler."""
from __future__ import annotations

import asyncio
import json
import secrets
import threading
from types import SimpleNamespace

from aiohttp import web

from arena.mcp.tool_mobile import handle_mobile_tool
from arena.mobile import handlers, shell


def test_mcp_shell_reaches_handler_and_preserves_shell_restrictions(monkeypatch):
    calls = []
    monkeypatch.setattr(shell, "_profile", lambda: "cautious")
    monkeypatch.setattr(shell, "_dispatch", lambda serial, tokens, **kwargs: (
        calls.append((serial, tokens)) or {"ok": True, "stdout": "34"}
    ))
    token = secrets.token_urlsafe(24)
    ctx = SimpleNamespace(
        require_auth=lambda request: None if request.headers.get("Authorization") == f"Bearer {token}" else web.Response(status=401),
        record_request=lambda **kwargs: None,
        cors_json_response=lambda payload, status=200: web.json_response(payload, status=status),
        audit=lambda event: None,
        executor=None,
    )
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    state = {}

    async def start():
        app = web.Application()
        app.router.add_post("/v1/mobile/{serial}/shell", handlers.make_mobile_handlers(ctx).shell)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        state.update(runner=runner, port=site._server.sockets[0].getsockname()[1])

    def serve():
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(start())
        except Exception as exc:
            state["error"] = exc
            ready.set()
            return
        ready.set()
        loop.run_forever()
        loop.run_until_complete(state["runner"].cleanup())
        loop.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        assert ready.wait(5)  # nosec B101 -- pytest assertion
        if "error" in state:
            raise state["error"]
        bridge = SimpleNamespace(app_config=lambda: {"port": state["port"], "token": token})

        def call(command):
            response = handle_mobile_tool("mobile.shell", {"serial": "phone", "cmd": command}, ctx=bridge)
            return json.loads(response["content"][0]["text"])

        result = call("getprop ro.build.version.sdk")
        assert result["ok"] is True  # nosec B101 -- pytest assertion
        assert calls == [("phone", ["getprop", "ro.build.version.sdk"])]  # nosec B101 -- pytest assertion
        blocked = call("getprop; rm -rf /sdcard")
        assert blocked["ok"] is False  # nosec B101 -- pytest assertion
        assert len(calls) == 1  # nosec B101 -- pytest assertion
    finally:
        if loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        assert not thread.is_alive()  # nosec B101 -- pytest assertion
