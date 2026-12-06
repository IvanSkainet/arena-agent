"""MCP basic/exec tools."""
from __future__ import annotations

import codecs
import os
import platform
from collections.abc import Callable
from typing import Any

from arena.exec.request_shape import unusable_shell_command
from arena.mcp.exec_answer import exec_answer
from arena.mcp.tool_utils import text_content, win_cmd_runner_for
from arena.security_commands import command_allowlist_reason


def _configured_profile(ctx: Any) -> str:
    """Resolve the active command execution profile from config with env fallback."""
    try:
        app_config = ctx.app_config()
    except Exception:  # pylint: disable=broad-exception-caught
        app_config = {}
    configured = app_config.get("profile") if isinstance(app_config, dict) else None
    return str(configured or os.environ.get("ARENA_PROFILE", "owner-shell")).strip().lower()


def _rejection_error(cmd: Any, ctx: Any) -> str | None:
    """Return an error/block message when `cmd` may not execute, else None."""
    unusable = unusable_shell_command(cmd, when_empty="missing 'cmd' argument")
    if unusable:
        return f"ERROR: {unusable}"
    block = ctx.blocked_reason(cmd)
    if block:
        return f"BLOCKED: {block}"
    if _configured_profile(ctx) == "cautious":
        policy_reason = command_allowlist_reason(cmd, ctx.first_word(cmd), ctx.cautious_allow)
        if policy_reason:
            return f"BLOCKED: {policy_reason}"
    return None


_ENCODING_PROBE = bytes(range(256))


def validated_encoding(raw: Any) -> tuple[str | None, str | None]:
    """Validate optional `encoding` parameter for `exec.exec` (#676)."""
    if raw is None:
        return None, None
    if not isinstance(raw, str) or not raw.strip():
        return None, "ERROR: 'encoding' must be a non-empty codec name"
    name = raw.strip()
    try:
        codecs.lookup(name)
    except LookupError:
        return None, f"ERROR: unknown 'encoding': {name}"
    except ValueError:
        # The lookup refuses a name with a NUL in it, or with half a surrogate pair, with `ValueError`, which is not a
        # `LookupError`. Written out with `ascii`: half a pair cannot be sent back as UTF-8.
        return None, f"ERROR: 'encoding' is not a codec name: {ascii(name)}"
    try:
        # `hex`, `rot13`, `idna`, `undefined` are codecs too, and fail on the output of a command
        # that has already run. Refused here, before it runs.
        _ENCODING_PROBE.decode(name, "replace")
    except (LookupError, UnicodeError):
        return None, f"ERROR: 'encoding' cannot decode command output: {name}"
    return name, None


def bind_encoding(
    runner: Callable[..., tuple[int, str, str]], encoding: str | None,
) -> Callable[..., tuple[int, str, str]]:
    """Forward optional `encoding` kwarg only when the caller explicitly requested one."""
    if encoding is None:
        return runner
    return lambda target, timeout=60: runner(target, timeout=timeout, encoding=encoding)


def on_windows() -> bool:
    """Whether a command line goes to `cmd.exe` here, and not to `bash`."""
    return platform.system() == "Windows"


def run_exec_command(
    cmd: object,
    timeout: Any,
    run_sd: Callable[..., tuple[int, str, str]],
    encoding: str | None = None,
) -> dict[str, Any]:
    """Execute a validated command via `cmd /d /s /c` on Windows or `bash -lc` on POSIX (#700)."""
    normalized = str(cmd).strip()
    if on_windows():
        win_cmd = win_cmd_runner_for(run_sd)
        if win_cmd is not None:
            return text_content(exec_answer(bind_encoding(win_cmd, encoding), normalized, timeout))
        return text_content(exec_answer(bind_encoding(run_sd, encoding), ["cmd", "/c", normalized], timeout))
    return text_content(exec_answer(bind_encoding(run_sd, encoding), ["bash", "-lc", normalized], timeout))


def handle_exec_tool(
    name: str, args: dict[str, Any], *, ctx: Any, run_sd: Callable[..., tuple[int, str, str]],
) -> dict[str, Any] | None:
    # v4.75.0: bare names (ping / echo / exec) removed; only namespaced exec.* is accepted.
    if name == "exec.ping":
        return text_content("pong")
    if name == "exec.echo":
        return text_content(str(args.get("text", "")))
    if name != "exec.exec":
        return None
    # #223/#700: validate single-line policy on the caller's command before spawning.
    cmd = args.get("cmd", "")
    error = _rejection_error(cmd, ctx)
    encoding, enc_error = validated_encoding(args.get("encoding"))
    first_error = error or enc_error
    if first_error:
        return {"isError": True, "content": [{"type": "text", "text": first_error}]}
    return run_exec_command(cmd, args.get("timeout", 60), run_sd, encoding)
