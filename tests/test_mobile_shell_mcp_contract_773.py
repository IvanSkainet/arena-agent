"""Exercise MCP mobile.shell through the actual authenticated HTTP handler."""
from __future__ import annotations

import asyncio
import json
import secrets
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from aiohttp import web

from arena.mcp.tool_mobile import handle_mobile_tool
from arena.mobile import handlers, shell


def test_mcp_shell_reaches_handler_and_preserves_shell_restrictions(monkeypatch):
    checks = unittest.TestCase()
    calls = []
    monkeypatch.setattr(shell, "_profile", lambda: "cautious")
    monkeypatch.setattr(shell, "_dispatch", lambda serial, tokens, **kwargs: (
        calls.append((serial, tokens, kwargs["timeout"])) or {"ok": True, "stdout": "34"}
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
        state["runner"] = runner
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        state.update(runner=runner, port=site._server.sockets[0].getsockname()[1])

    def serve():
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(start())
            ready.set()
            loop.run_forever()
        finally:
            try:
                if "runner" in state:
                    loop.run_until_complete(state["runner"].cleanup())
            finally:
                loop.close()
                ready.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(serve)
        try:
            checks.assertTrue(ready.wait(5), "test server did not start")
            if "port" not in state:
                future.result(timeout=5)
            bridge = SimpleNamespace(app_config=lambda: {"port": state["port"], "token": token})

            def call(command, timeout=None):
                response = handle_mobile_tool("mobile.shell", {"serial": "phone", "cmd": command, "timeout": timeout}, ctx=bridge)
                return json.loads(response["content"][0]["text"])

            result = call("getprop ro.build.version.sdk")
            checks.assertIs(result["ok"], True)
            checks.assertEqual(calls, [("phone", ["getprop", "ro.build.version.sdk"], 15)])
            custom = call("getprop", 30)
            checks.assertIs(custom["ok"], True)
            checks.assertEqual(calls[-1], ("phone", ["getprop"], 30))
            blocked = call("getprop; rm -rf /sdcard")
            checks.assertIs(blocked["ok"], False)
            checks.assertEqual(len(calls), 2)
        finally:
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:  # Startup failure already closed the loop.
                pass
            future.result(timeout=5)
