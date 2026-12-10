"""Loads the MCP SDK when the first MCP request needs it, and refuses with the reason when it cannot (#732)."""
# The SDK is an extra. A bridge without it, or with a release whose API is different, still starts and
# serves everything else; only `/mcp`, `/sse` and `/messages` answer 503 and say what to install.
from __future__ import annotations

import asyncio
import importlib
import importlib.metadata
import os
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
# the installer does both. `install_command` names it by its absolute path so the command runs from any directory;
# this relative form stays as the fallback when the script is not where the package says it is. Both forms
# start with ARENA_LITE=0: a shell that still exports ARENA_LITE=1 would make the installer skip the SDK again.
SDK_MODULE = "arena.mcp.sdk_server"

Serve = Callable[[web.Request], Awaitable[web.StreamResponse]]


def installed_sdk_version() -> str | None:
    """The version of the `mcp` distribution, read from its metadata without importing it."""
    try:
        return importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:
        return None


def _posix_word(text: str) -> str:
    """`text` as one word of a POSIX shell, whatever characters it holds."""
    # Inside double quotes the shell still expands `$`, a backtick and a backslash: a checkout named
    # `arena$demo` would name another directory. Single quotes pass everything but the single quote itself.
    return "'" + text.replace("'", "'\\''") + "'"


def _word(text: str) -> str:
    """`text` as one word of the shell that runs the command on this host: cmd.exe knows double quotes only."""
    return f'"{text}"' if os.name == "nt" else _posix_word(text)


def install_command() -> str:
    """The command that installs the SDK on this host; it installs nothing when that would break another tool."""
    bridge = Path(sdk_conflict.__file__).resolve().parents[1]
    scripts = bridge / "scripts"
    if hostplatform.is_termux():
        # Absolute: the script is wherever the install put it, and the agent that reads the refusal runs
        # from wherever it is. The checkout travels too — the installer's own default is $HOME/arena-bridge,
        # which is not where a custom install lives.
        termux = scripts / "install_termux.sh"
        # The interpreter travels as well. The installer's default is the `python3` on PATH; a bridge that
        # runs from a venv, or from another Python, is not that one, and the SDK would land beside it.
        python = _posix_word(sys.executable)
        if not termux.is_file():
            # An install without the script beside the package (a wheel): the reader runs it from a checkout.
            return f"ARENA_LITE=0 ARENA_MCP_PYTHON={python} bash scripts/install_termux.sh"
        where = f"ARENA_BRIDGE_DIR={_posix_word(str(bridge))} ARENA_MCP_PYTHON={python}"
        return f"ARENA_LITE=0 {where} bash {_posix_word(str(termux))}"
    # The interpreter by its path: `python` on PATH is often another one (`py -3.14`, a venv). The script when
    # the install has it, because `-m arena.sdk_conflict` only finds the package from the install directory.
    script = scripts / "mcp_sdk_conflict.py"
    how = _word(str(script)) if script.is_file() else "-m arena.sdk_conflict"
    pins = " ".join(f'"{pin}"' for pin in SDK_REQUIREMENTS)
    # A quoted absolute path runs in cmd.exe, which is what the tests and `shell=True` use. PowerShell reads
    # a leading quoted word as an expression: the refusal says to prefix the command with `&` there.
    return f"{_word(sys.executable)} {how} --install {pins}"


def _powershell(command: str) -> str:
    """What the refusal says about PowerShell for this command."""
    # cmd.exe runs a quoted absolute path as it is; PowerShell takes a leading quoted word for an expression,
    # hence `&`. Inside double quotes PowerShell also expands `$name` and reads a backtick as an escape:
    # `C:\Users\A$demo\python.exe` would reach it as `C:\Users\A\python.exe`. Such a command is for cmd.exe only.
    if "$" in command or "`" in command:
        return "not in PowerShell, which would change the $ or ` in its paths"
    return "in PowerShell, prefix it with &"


def _shell(command: str, *, conflict: bool) -> str:
    """On Windows, the words that say where the command of the refusal runs; nothing elsewhere."""
    # Both answers end with the command, so both say where it runs.
    if os.name != "nt":
        return ""
    return f", run in cmd.exe ({_powershell(command)})," if conflict else f" in cmd.exe ({_powershell(command)})"


def _what_to_do(held_by: list[str], command: str) -> str:
    """The sentence of the refusal that the command follows."""
    if not held_by:
        return f"Run this command{_shell(command, conflict=False)}, then restart the bridge"
    return (
        f"Another tool in the interpreter that runs the bridge does not allow it ({'; '.join(held_by)}), and "
        "installing it there would break that tool. Give the bridge an interpreter of its own (a venv) or remove "
        f"the other tool; until then this command{_shell(command, conflict=True)} installs nothing and says why"
    )


def unavailable(exc: BaseException) -> dict[str, Any]:
    """The JSON-RPC refusal for a bridge whose interpreter cannot load the SDK."""
    found = installed_sdk_version()
    install = install_command()
    held_by = sdk_conflict.conflicts(SDK_REQUIREMENTS[0].partition("==")[2])
    what = "the MCP SDK is not installed" if found is None else f"the installed MCP SDK {found} cannot be used"
    how = _what_to_do(held_by, install)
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
        # Every failure of an optional SDK is the refusal, not a 500; cancellation is a BaseException and
        # still propagates. In a thread as well: `unavailable` reads the metadata of every distribution.
        except Exception as exc:  # pylint: disable=broad-except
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
