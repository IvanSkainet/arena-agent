"""Loads the MCP SDK when the first MCP request needs it, and refuses with the reason when it cannot (#732)."""
# The SDK is an extra. A bridge without it, or with a release whose API is different, still starts and
# serves everything else; only `/mcp`, `/sse` and `/messages` answer 503 and say what to install.
from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from arena import hostplatform
from arena.handler_context import McpHandlerContext
from arena.web_utils import CORS_HEADERS

# The same pins as the `mcp` extra in pyproject.toml and as requirements.txt; a test holds them together.
SDK_REQUIREMENTS = ("mcp==2.3.0", "python-multipart>=0.0.32")
INSTALL_COMMAND = "python -m pip install " + " ".join(f'"{pin}"' for pin in SDK_REQUIREMENTS)
# In Termux a plain `pip install` of the SDK has no Rust to compile two dependencies with and checks no hashes;
# the installer does both.
TERMUX_INSTALL_COMMAND = "bash scripts/install_termux.sh"
SDK_MODULE = "arena.mcp.sdk_server"

Serve = Callable[[web.Request], Awaitable[web.StreamResponse]]


def installed_sdk_version() -> str | None:
    """The version of the `mcp` distribution, read from its metadata without importing it."""
    try:
        return importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        return None


def install_command() -> str:
    """The command that installs the SDK on this host."""
    return TERMUX_INSTALL_COMMAND if hostplatform.is_termux() else INSTALL_COMMAND


def unavailable(exc: BaseException) -> dict[str, Any]:
    """The JSON-RPC refusal for a bridge whose interpreter cannot load the SDK."""
    found = installed_sdk_version()
    install = install_command()
    what = "the MCP SDK is not installed" if found is None else f"the installed MCP SDK {found} cannot be used"
    message = (
        f"MCP over HTTP is off: {what}. This bridge needs {SDK_REQUIREMENTS[0]}. Install it into the "
        f"interpreter that runs the bridge, then restart the bridge: {install}"
    )
    data = {"needs": SDK_REQUIREMENTS[0], "found": found, "reason": f"{type(exc).__name__}: {exc}", "install": install}
    return {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": message, "data": data}}


class SdkGate:
    def __init__(self, ctx: McpHandlerContext) -> None:
        """Hold the context until the first MCP request asks for the SDK."""
        self._ctx = ctx
        self._loading: asyncio.Future[tuple[Any, dict[str, Any] | None]] | None = None

    async def _load(self) -> tuple[Any, dict[str, Any] | None]:
        try:
            # In a thread: importing the SDK and pydantic takes about half a second, and the loop must keep answering.
            module = await asyncio.get_running_loop().run_in_executor(None, importlib.import_module, SDK_MODULE)
            return module.SdkMcp(self._ctx), None
        except (ImportError, AttributeError, TypeError) as exc:
            refusal = unavailable(exc)
            self._ctx.log_error("[MCP] %s (%s)", refusal["error"]["message"], refusal["error"]["data"]["reason"])
            return None, refusal

    async def serve(self, request: web.Request, pick: Callable[[Any], Serve]) -> web.StreamResponse:
        """Answer with the SDK transport that `pick` selects, or with 503 when the SDK cannot be loaded."""
        if self._loading is None:
            self._loading = asyncio.ensure_future(self._load())
        # Shielded: a client that hangs up during the first load must not cancel it for everyone else.
        sdk, refusal = await asyncio.shield(self._loading)
        if sdk is None:
            return web.json_response(refusal, status=503, headers=CORS_HEADERS)
        return await pick(sdk)(request)
