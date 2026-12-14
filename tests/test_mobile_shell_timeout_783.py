"""HTTP shell timeout contract, exercised via the authenticated aiohttp handler."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from arena.mobile import handlers, shell


def _context():
    return SimpleNamespace(
        require_auth=lambda request: None if request.headers.get("Authorization") == "Bearer test" else web.Response(status=401),
        record_request=lambda **kwargs: None,
        cors_json_response=lambda payload, status=200: web.json_response(payload, status=status),
        audit=lambda event: None,
        executor=None,
    )


def test_shell_timeout_reaches_adb_and_default_is_preserved(monkeypatch):
    calls = []
    monkeypatch.setattr(shell, "_profile", lambda: "cautious")
    monkeypatch.setattr(shell, "_dispatch", lambda serial, tokens, **kwargs: (
        calls.append((serial, tokens, kwargs["timeout"])) or {"ok": True}
    ))

    async def run():
        app = web.Application()
        app.router.add_post("/v1/mobile/{serial}/shell", handlers.make_mobile_handlers(_context()).shell)
        async with TestClient(TestServer(app)) as client:
            for body in ({"command": "getprop"}, {"command": "getprop", "timeout": 30},
                         {"command": "getprop", "timeout": 1}, {"command": "getprop", "timeout": 90}):
                response = await client.post("/v1/mobile/test/shell", json=body, headers={"Authorization": "Bearer test"})
                assert response.status == 200
                assert (await response.json())["ok"] is True
            assert [item[2] for item in calls] == [15, 30, 1, 90]
            denied = await client.post("/v1/mobile/test/shell", json={"command": "getprop", "timeout": 30})
            assert denied.status == 401
            blocked = await client.post("/v1/mobile/test/shell", json={"command": "getprop; id", "timeout": 30},
                                        headers={"Authorization": "Bearer test"})
            assert (await blocked.json())["ok"] is False
            assert len(calls) == 4

    asyncio.run(run())


@pytest.mark.parametrize("value", [None, 0, -1, 91, 1.5, True, "30", [], {}])
def test_invalid_timeout_rejected_before_shell_dispatch(monkeypatch, value):
    calls = []
    monkeypatch.setattr(shell, "restricted_shell", lambda *args, **kwargs: calls.append(args))

    async def run():
        app = web.Application()
        app.router.add_post("/v1/mobile/{serial}/shell", handlers.make_mobile_handlers(_context()).shell)
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/v1/mobile/test/shell", json={"command": "getprop", "timeout": value},
                                         headers={"Authorization": "Bearer test"})
            assert response.status == 400
            assert (await response.json())["ok"] is False
            assert calls == []

    asyncio.run(run())


def test_mcp_schema_matches_http_timeout_contract():
    from arena.mcp.tool_registry_mobile import MOBILE_MCP_TOOLS

    tool = next(item for item in MOBILE_MCP_TOOLS if item["name"] == "mobile.shell")
    timeout = tool["inputSchema"]["properties"]["timeout"]
    assert timeout["default"] == 15
    assert timeout["minimum"] == 1
    assert timeout["maximum"] == 90
