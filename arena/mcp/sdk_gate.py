"""Loads the MCP SDK when the first MCP request needs it, and refuses with the reason when it cannot (#732)."""
# The SDK is an extra. A bridge without it, or with a release whose API is different, still starts and
# serves everything else; only `/mcp`, `/sse` and `/messages` answer 503 and say what to install.
from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from aiohttp import web

from arena import hostplatform, sdk_conflict
from arena.handler_context import McpHandlerContext
from arena.web_utils import CORS_HEADERS

# The same pins as the `mcp` extra in pyproject.toml and as requirements.txt; a test holds them together.
SDK_REQUIREMENTS = ("mcp==2.3.0", "python-multipart>=0.0.32")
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
    """The command that installs the SDK on this host; it installs nothing when that would break another tool."""
    if hostplatform.is_termux():
        return TERMUX_INSTALL_COMMAND
    # The interpreter by its path: `python` on PATH is often another one (`py -3.14`, a venv). The script when
    # the install has it, because `-m arena.sdk_conflict` only finds the package from the install directory.
    script = Path(sdk_conflict.__file__).resolve().parents[1] / "scripts" / "mcp_sdk_conflict.py"
    how = f'"{script}"' if script.is_file() else "-m arena.sdk_conflict"
    pins = " ".join(f'"{pin}"' for pin in SDK_REQUIREMENTS)
    return f'"{sys.executable}" {how} --install {pins}'


def unavailable(exc: BaseException) -> dict[str, Any]:
    """The JSON-RPC refusal for a bridge whose interpreter cannot load the SDK."""
    found = installed_sdk_version()
    install = install_command()
    held_by = sdk_conflict.conflicts(SDK_REQUIREMENTS[0].partition("==")[2])
    what = "the MCP SDK is not installed" if found is None else f"the installed MCP SDK {found} cannot be used"
    if held_by:
        how = (
            f"Another tool in the interpreter that runs the bridge does not allow it ({'; '.join(held_by)}), and "
            "installing it there would break that tool. Give the bridge an interpreter of its own (a venv) or remove "
            "the other tool; until then this command installs nothing and says why"
        )
    else:
        how = "Run this command, then restart the bridge"
    message = f"MCP over HTTP is off: {what}. This bridge needs {SDK_REQUIREMENTS[0]}. {how}: {install}"
    data = {
        "needs": SDK_REQUIREMENTS[0], "found": found, "reason": f"{type(exc).__name__}: {exc}",
        "install": install, "conflicts": held_by,
    }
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
            # In a thread as well: it reads the metadata of every installed distribution.
            refusal = await asyncio.get_running_loop().run_in_executor(None, unavailable, exc)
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
