"""Shared policy and execution path for HTTP and MCP raw scripts."""
# Both transports feed this service bytes, interpreter, cwd, and timeout. It owns
# all script-specific gates and the one process runner; adapters only translate
# transport inputs and results. In particular, MCP must not call the HTTP route
# or grow a second policy implementation.
from __future__ import annotations

import codecs
import contextlib
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from arena.exec.concurrency import ExecSlot
from arena.exec.control_gate import control_injection_error
from arena.exec.interpreters import (
    _INTERPRETERS,
    _resolve_interpreter,
    _which_interpreter,
    interpreter_command,
    interpreter_path_arg,
    interpreter_runs_here,
)
from arena.exec.request_shape import OUTSIDE_ROOT, usable_cwd
from arena.exec.script_staging import stage_script

MAX_SCRIPT_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class ScriptExecutionContext:
    """Runtime dependencies used by the shared raw-script executor."""

    blocked_reason: Callable[[str], str | None]
    control_check: Callable[[], dict[str, Any] | None] | None
    is_input_injection_cmd: Callable[[str], str | None] | None
    under_root: Callable[[Path, Path], bool] | None
    audit: Callable[[dict[str, Any]], None]
    record_request: Callable[..., None]
    run_shell_command: Callable[..., Any]
    decode_output: Callable[[bytes], str]


@dataclass(frozen=True)
class ScriptExecutionOutcome:
    """Transport-neutral result: either a response body or runner result."""

    status: int
    body: dict[str, Any]
    result: dict[str, Any] | None = None
    interpreter: str | None = None


def _response_error(
    ctx: ScriptExecutionContext,
    request_id: str,
    message: str,
    status: int,
    *,
    interpreter: str | None = None,
) -> ScriptExecutionOutcome:
    ctx.record_request(is_error=True, count_request=False)
    return ScriptExecutionOutcome(
        status=status,
        body={"ok": False, "error": message, "request_id": request_id},
        interpreter=interpreter,
    )


def _script_file_bytes(body: bytes, interpreter: str, *, windows: bool) -> bytes:
    """Add the UTF-8 BOM PowerShell 5.1 needs to read UTF-8 source rather than ANSI."""
    if not windows or interpreter != "powershell":
        return body
    known_boms = (
        codecs.BOM_UTF8,
        codecs.BOM_UTF16_LE,
        codecs.BOM_UTF16_BE,
        codecs.BOM_UTF32_LE,
        codecs.BOM_UTF32_BE,
    )
    return body if body.startswith(known_boms) else codecs.BOM_UTF8 + body


def _timeout_for_request(raw_timeout: Any, cfg: dict[str, Any]) -> int:
    """Clamp a caller's timeout to the configured ceiling, like the HTTP route."""
    default_timeout = int(cfg["timeout"])
    try:
        return min(int(raw_timeout), int(cfg["max_timeout"]))
    except (TypeError, ValueError):
        return default_timeout


async def execute_raw_script(
    *,
    body: bytes,
    interpreter_name: object,
    timeout_value: Any,
    cwd_value: object,
    request_id: str,
    client: str,
    cfg: dict[str, Any],
    ctx: ScriptExecutionContext,
    count_request_on_execution: bool,
) -> ScriptExecutionOutcome:
    """Apply the HTTP script gates, stage one file, and run it once; counts depend on the caller."""
    request_id = str(request_id or uuid.uuid4())
    client = client or "127.0.0.1"

    if not isinstance(body, bytes):
        return _response_error(ctx, request_id, "script body must be bytes", 400)
    if not body:
        return _response_error(ctx, request_id, "empty script body", 400)
    if len(body) > MAX_SCRIPT_BYTES:
        return _response_error(
            ctx, request_id,
            f"script body too large: {len(body)} bytes; cap is {MAX_SCRIPT_BYTES}",
            413,
        )

    supplied_name = str(interpreter_name or "").strip()
    resolved = _resolve_interpreter(supplied_name)
    if resolved is None:
        return _response_error(
            ctx, request_id,
            f"unsupported interpreter {supplied_name!r}. Supported: "
            + ", ".join(sorted(_INTERPRETERS.keys())),
            400,
        )
    interp_key, interp_cfg = resolved

    if not interpreter_runs_here(interp_cfg):
        return _response_error(
            ctx, request_id,
            f"interpreter {interp_key!r} not available on this OS", 400,
            interpreter=interp_key,
        )
    if not _which_interpreter(interpreter_command(interp_cfg)):
        return _response_error(
            ctx, request_id,
            f"interpreter {interp_key!r} not installed / not on PATH", 400,
            interpreter=interp_key,
        )

    profile = str(cfg.get("profile") or os.environ.get("ARENA_PROFILE", "owner-shell"))
    if profile.strip().lower() == "cautious":
        reason = "raw scripts require owner-shell; cautious cannot inspect script semantics"
        ctx.audit({"type": "exec_script_blocked", "request_id": request_id,
                   "interpreter": interp_key, "reason": reason, "client": client})
        return _response_error(ctx, request_id, reason, 403, interpreter=interp_key)

    if ctx.control_check is None or ctx.is_input_injection_cmd is None:
        return _response_error(
            ctx, request_id,
            "raw-script execution refused: control policy context is unavailable",
            503, interpreter=interp_key,
        )
    control_error = control_injection_error(
        command=ctx.decode_output(body),
        request_id=request_id,
        control_check=ctx.control_check,
        injection_matcher=ctx.is_input_injection_cmd,
    )
    if control_error is not None:
        ctx.audit({
            "type": "exec_script_blocked_control",
            "request_id": request_id,
            "reason": control_error.get("error"),
            "matched": control_error["matched"],
            "client": client,
            "interpreter": interp_key,
        })
        ctx.record_request(is_error=True, count_request=False)
        return ScriptExecutionOutcome(status=403, body=control_error, interpreter=interp_key)

    try:
        root = Path(cfg["root"])
        timeout = _timeout_for_request(timeout_value, cfg)
        max_output = int(cfg["max_output"])
        if "semaphore" not in cfg or cfg["semaphore"] is None:
            raise KeyError("semaphore")
    except (KeyError, TypeError, ValueError) as exc:
        ctx.audit({"type": "exec_script_error", "request_id": request_id,
                   "interpreter": interp_key, "error": repr(exc)})
        ctx.record_request(is_error=True, count_request=False)
        return ScriptExecutionOutcome(
            status=503,
            body={
                "ok": False,
                "request_id": request_id,
                "error": "script execution runtime is not configured",
            },
            interpreter=interp_key,
        )

    cwd_text = str(cwd_value or "").strip()
    boundary = None if cfg.get("allow_any_cwd", False) else ctx.under_root
    if boundary is None and not cfg.get("allow_any_cwd", False):
        return _response_error(
            ctx, request_id, "raw-script execution refused: cwd policy is unavailable",
            503, interpreter=interp_key,
        )
    cwd, cwd_error = usable_cwd(cwd_text, root, under_root=boundary)
    if cwd_error:
        status = 403 if cwd_error.startswith(OUTSIDE_ROOT) else 400
        return _response_error(ctx, request_id, cwd_error, status, interpreter=interp_key)
    assert cwd is not None

    slot = ExecSlot(cfg)
    if not await slot.try_acquire():
        return _response_error(
            ctx, request_id, "too many concurrent exec requests", 429,
            interpreter=interp_key,
        )

    tmp_path: str | None = None
    try:
        tmp_path = stage_script(root, request_id, str(interp_cfg["suffix"]))
        staged_body = _script_file_bytes(body, interp_key, windows=os.name == "nt")
        Path(tmp_path).write_bytes(staged_body)
        # The staged file keeps mkstemp's 0o600. The interpreter reads it as an
        # argument (`sh <path>`, `python <path>`), so no execute bit is needed,
        # and AGENTS.md's file-mode discipline asks for 0o600 on tempfile paths.
        # Only the containing `.arena_script_tmp` directory is 0o700, which is
        # where `stage_script` sets it.

        full_cmd = interpreter_command(interp_cfg).format(
            path=interpreter_path_arg(interp_cfg, tmp_path))
        reason = ctx.blocked_reason(full_cmd)
        if reason:
            ctx.audit({"type": "exec_script_blocked", "request_id": request_id,
                       "interpreter": interp_key, "reason": reason, "client": client})
            ctx.record_request(is_error=True, count_request=False)
            return ScriptExecutionOutcome(
                status=403,
                body={"ok": False, "error": reason, "request_id": request_id},
                interpreter=interp_key,
            )

        env = os.environ.copy()
        ctx.audit({"type": "exec_script_start", "request_id": request_id,
                   "interpreter": interp_key, "bytes": len(body),
                   "cwd": str(cwd), "timeout": timeout, "client": client})
        result = await ctx.run_shell_command(
            request_id=request_id,
            cmd=full_cmd,
            cwd=cwd,
            env=env,
            timeout=timeout,
            max_output=max_output,
            decode_output_fn=ctx.decode_output,
        )
        event_type = "exec_script_timeout" if result.get("timed_out") else "exec_script_done"
        ctx.audit({"type": event_type, "request_id": request_id,
                   "interpreter": interp_key,
                   "exit_code": result.get("exit_code"),
                   "duration": result.get("duration_sec"),
                   "truncated": result.get("truncated"),
                   "stdout_bytes": result.get("stdout_bytes"),
                   "stderr_bytes": result.get("stderr_bytes")})
        ctx.record_request(
            duration=result.get("duration_sec", 0.0),
            is_exec=True,
            is_error=not result.get("ok"),
            count_request=count_request_on_execution,
        )
        return ScriptExecutionOutcome(
            status=408 if result.get("timed_out") else 200,
            body={}, result=dict(result), interpreter=interp_key,
        )
    except Exception as exc:  # noqa: BLE001 -- audit and translate runner/staging failures
        ctx.audit({"type": "exec_script_error", "request_id": request_id,
                   "interpreter": interp_key, "error": repr(exc)})
        ctx.record_request(
            duration=0.0, is_exec=True, is_error=True,
            count_request=count_request_on_execution,
        )
        return ScriptExecutionOutcome(
            status=500,
            body={
                "ok": False,
                "request_id": request_id,
                "error": "Internal error",
                "duration_sec": 0.0,
                "interpreter": interp_key,
            },
            interpreter=interp_key,
        )
    finally:
        slot.release()
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass
            except OSError as unlink_error:
                with contextlib.suppress(Exception):
                    ctx.audit({"type": "exec_script_cleanup_failed",
                               "request_id": request_id, "path": tmp_path,
                               "error": repr(unlink_error)})


__all__ = [
    "MAX_SCRIPT_BYTES",
    "ScriptExecutionContext",
    "ScriptExecutionOutcome",
    "execute_raw_script",
]
