"""MCP basic/exec tools."""
from __future__ import annotations

import os
import platform
from collections.abc import Callable
from typing import Any

from arena.exec.request_shape import unusable_shell_command
from arena.mcp.exec_answer import exec_answer
from arena.mcp.tool_utils import text_content
from arena.security_commands import command_allowlist_reason


def _run_exec(
    cmd: str,
    timeout: Any,
    run_sd: Callable[..., tuple[int, str, str]],
    run_cmd: Callable[..., tuple[int, str, str]] | None,
) -> dict[str, Any]:
    """Execute a validated command via cmd /d /s /c string on Windows or bash -lc on POSIX (#700)."""
    if platform.system() == "Windows":
        if run_cmd is not None:
            return text_content(exec_answer(run_cmd, cmd, timeout))
        return text_content(exec_answer(run_sd, ["cmd", "/c", cmd], timeout))
    return text_content(exec_answer(run_sd, ["bash", "-lc", cmd], timeout))


def handle_exec_tool(
    name: str,
    args: dict[str, Any],
    *,
    ctx: Any,
    run_sd: Callable[..., tuple[int, str, str]],
    run_cmd: Callable[..., tuple[int, str, str]] | None = None,
) -> dict[str, Any] | None:
    # v4.75.0: bare names (ping / echo / exec) removed.
    # The v4.69.0 deprecation window has expired. The
    # dispatcher now accepts only the namespaced exec.*
    # form. Chat-extension adapters that still send the
    # bare form will get a clean ``None`` return (the
    # dispatcher doesn't recognise the name) and the
    # bridge will report a no-such-tool error.
    if name == "exec.ping":
        return text_content("pong")
    if name == "exec.echo":
        return text_content(str(args.get("text", "")))
    if name != "exec.exec":
        return None

    # Missing, or present and unrunnable. #223: this handler wraps in
    # `cmd /c` on Windows, where everything after a newline is dropped
    # and the caller is told exit 0 -- a partial run reported as a whole
    # one, so it is refused instead.
    cmd = args.get("cmd", "")
    unusable = unusable_shell_command(cmd, when_empty="missing 'cmd' argument")
    if unusable:
        return {"isError": True, "content": [{"type": "text", "text": f"ERROR: {unusable}"}]}
    block = ctx.blocked_reason(cmd)
    if block:
        return {"isError": True, "content": [{"type": "text", "text": f"BLOCKED: {block}"}]}
    # The CLI profile lives in the app config. The environment fallback keeps
    # standalone MCP wiring compatible, but must not hide the configured
    # cautious profile from this handler.
    try:
        app_config = ctx.app_config()
    except Exception:
        app_config = {}
    configured_profile = app_config.get("profile") if isinstance(app_config, dict) else None
    profile = str(configured_profile or os.environ.get("ARENA_PROFILE", "owner-shell")).strip().lower()
    if profile == "cautious":
        fw = ctx.first_word(cmd)
        policy_reason = command_allowlist_reason(cmd, fw, ctx.cautious_allow)
        if policy_reason:
            return {"isError": True, "content": [{"type": "text", "text": f"BLOCKED: {policy_reason}"}]}
    return _run_exec(cmd, args.get("timeout", 60), run_sd, run_cmd)
