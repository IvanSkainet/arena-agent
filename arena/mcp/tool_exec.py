"""MCP basic/exec tools."""
from __future__ import annotations

import asyncio
import codecs
import json
import os
import platform
import uuid
from collections.abc import Callable
from typing import Any

from arena.exec.request_shape import unusable_shell_command
from arena.exec.script_service import (
    ScriptExecutionContext,
    ScriptExecutionOutcome,
    ScriptRequest,
    execute_raw_script,
)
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


def shell_argv(normalized: str) -> list[str]:
    """The argv that runs one command line in the shell of this platform (#700)."""
    # One function so a test that asserts on the argv cannot drift from the
    # runner that builds it, which is how the standalone check of #313 was
    # written for POSIX only and went red on `windows-latest`.
    if platform.system() == "Windows":
        return ["cmd", "/c", normalized]
    return ["bash", "-lc", normalized]


def run_exec_command(
    cmd: object,
    timeout: Any,
    run_sd: Callable[..., tuple[int, str, str]],
    encoding: str | None = None,
) -> dict[str, Any]:
    """Run a validated command through the shared Windows or POSIX shell route (#700)."""
    normalized = str(cmd).strip()
    if platform.system() == "Windows":
        win_cmd = win_cmd_runner_for(run_sd)
        if win_cmd is not None:
            return text_content(exec_answer(bind_encoding(win_cmd, encoding), normalized, timeout))
    return text_content(exec_answer(bind_encoding(run_sd, encoding), shell_argv(normalized), timeout))


def _script_call(args: Any) -> tuple[bytes, str, Any, str] | str:
    """Validate the typed MCP input before it reaches the shared service."""
    if not isinstance(args, dict):
        return "ERROR: arguments must be an object"
    script = args.get("script")
    if not isinstance(script, str):
        return "ERROR: missing or invalid 'script' argument"
    if not script:
        return "ERROR: empty script body"
    interpreter = args.get("interpreter")
    if not isinstance(interpreter, str):
        return "ERROR: missing or invalid 'interpreter' argument"
    cwd = args.get("cwd", "")
    if not isinstance(cwd, str):
        return "ERROR: 'cwd' must be a string"
    try:
        body = script.encode("utf-8")
    except UnicodeEncodeError:
        return "ERROR: 'script' must contain valid Unicode text"
    return body, interpreter, args.get("timeout"), cwd


def _script_error_result(
    error: str,
    *,
    interpreter: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Return typed script fields plus a JSON text fallback for legacy clients."""
    data: dict[str, Any] = {
        "exit": None,
        "stdout": "",
        "stderr": "",
        "timed_out": False,
        "truncated": False,
        "interpreter": interpreter,
        "request_id": request_id,
        "error": error,
    }
    return {
        "isError": True,
        "structuredContent": data,
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
    }


def _script_result(outcome: ScriptExecutionOutcome) -> dict[str, Any]:
    """Return machine-readable script fields and a legacy JSON text fallback."""
    if outcome.result is None:
        error = outcome.body.get("error") or outcome.body.get("message") or str(outcome.body)
        return _script_error_result(
            str(error), interpreter=outcome.interpreter,
            request_id=outcome.body.get("request_id"),
        )

    result = outcome.result
    timed_out = bool(result.get("timed_out"))
    data: dict[str, Any] = {
        "exit": None if timed_out else result.get("exit_code"),
        "stdout": str(result.get("stdout") or ""),
        "stderr": str(result.get("stderr") or ""),
        "timed_out": timed_out,
        "truncated": bool(result.get("truncated")),
        "interpreter": outcome.interpreter,
        "request_id": result.get("request_id"),
    }
    if result.get("error"):
        data["error"] = str(result["error"])
    return {
        "isError": not bool(result.get("ok")),
        "structuredContent": data,
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
    }


def _script_config(ctx: Any) -> dict[str, Any]:
    """Read the live HTTP execution policy/config used by MCP's script tool."""
    try:
        config = ctx.app_config()
    except Exception:  # noqa: BLE001 -- a missing runtime config must fail closed below
        return {}
    return config if isinstance(config, dict) else {}


async def handle_exec_script_tool_async(
    name: str,
    args: Any,
    *,
    ctx: Any,
    script_context: ScriptExecutionContext,
) -> dict[str, Any] | None:
    """Async MCP adapter used by transports so cancellation kills the process tree."""
    if name != "exec.script":
        return None
    parsed = _script_call(args)
    if isinstance(parsed, str):
        return _script_error_result(parsed)
    body, interpreter, timeout, cwd = parsed
    outcome = await execute_raw_script(
        request=ScriptRequest(
            body=body,
            interpreter_name=interpreter,
            timeout_value=timeout,
            cwd_value=cwd,
            request_id=str(uuid.uuid4()),
            client="mcp",
        ),
        cfg=_script_config(ctx),
        ctx=script_context,
        count_request_on_execution=False,
    )
    return _script_result(outcome)


def handle_exec_script_tool(
    name: str,
    args: Any,
    *,
    ctx: Any,
) -> dict[str, Any] | None:
    """Sync dispatcher adapter using its established ``*, ctx`` contract."""
    if name != "exec.script":
        return None
    script_context = getattr(ctx, "script_context", None)
    if not isinstance(script_context, ScriptExecutionContext):
        return _script_error_result(
            "ERROR: exec.script runtime context is unavailable")
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(handle_exec_script_tool_async(
            name, args, ctx=ctx, script_context=script_context))
    return _script_error_result(
        "ERROR: exec.script requires the async MCP transport dispatcher")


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
