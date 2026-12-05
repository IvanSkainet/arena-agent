"""Handlers for exec/process endpoints.

v3.94.0: Migrated to @authed / err_json / parse_json_body helpers
from arena.handler_helpers. Auth preludes and error-response
scaffolding centralized; exec handler keeps its own request
accounting (duration + is_exec) via ``auto_record=False``.

v4.2.0: Added POST /v1/exec/script — raw script body execution
so agents don't have to double-JSON-encode multi-line scripts or
upload-then-exec them as a temp file dance. Interpreter picked
via ``X-Arena-Interpreter`` header (default: bash on POSIX,
powershell on Windows). Body-shape decision: text/plain body =
script, JSON body = preserve legacy /v1/exec compat.

v4.3.0: Added POST /v1/exec/stream — chunked NDJSON streaming
endpoint that emits one JSON event per line
(``start`` → ``stdout``/``stderr`` chunks → ``exit``) as soon as
bytes arrive from the child process. Same auth / blocklist /
control-lease / profile / cwd / semaphore / audit gates as
/v1/exec so agents can watch ``pytest`` or ``docker pull`` live
instead of blocking on the full response.
"""
from __future__ import annotations

import json
import os
import signal
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from aiohttp import web

from arena.app_keys import APP_CFG
from arena.exec.client_lifecycle import (
    ClientDisconnected,
    await_while_client_connected,
    client_disconnect_response,
    forward_stream_events,
    record_client_disconnect,
)
from arena.exec.concurrency import ExecSlot, too_many_concurrent
from arena.exec.interpreters import (  # pylint: disable=unused-import
    _INTERPRETERS,  # noqa: F401 -- public compatibility re-export
    _resolve_interpreter,  # noqa: F401 -- public compatibility re-export
    _which_interpreter,  # noqa: F401 -- public compatibility re-export
)
from arena.exec.ndjson_stream import (
    close_command_stream,
    prepared_ndjson_response,
    record_stream_outcome,
)
from arena.exec.request_gate import accept_exec_request
from arena.exec.request_shape import OUTSIDE_ROOT
from arena.exec.runner import run_shell_command_stream
from arena.exec.script_service import ScriptExecutionContext, ScriptRequest, execute_raw_script
from arena.handler_context import ExecHandlerContext
from arena.handler_helpers import authed, err_json, parse_json_body


@dataclass(frozen=True)
class ExecHandlers:
    ps: Callable[..., Any]
    exec: Callable[..., Any]
    kill: Callable[..., Any]
    # v4.2.0: raw-script endpoint.
    script: Callable[..., Any]
    # v4.3.0: NDJSON streaming endpoint.
    stream: Callable[..., Any]


def _cwd_refusal(ctx: Any, message: str, request_id: str) -> web.Response:
    """The 400 or 403 for a `cwd` the request may not have."""
    # 403 when the sandbox says no, 400 when the path itself is unusable --
    # written once because all three exec entry points answer it the same way,
    # and because the status is a decision, not a detail of each handler.
    ctx.record_request(is_error=True, count_request=False)
    status = 403 if message.startswith(OUTSIDE_ROOT) else 400
    return err_json(ctx, message, status=status, request_id=request_id)


def make_exec_handlers(ctx: ExecHandlerContext) -> ExecHandlers:
    @authed(ctx)
    async def handle_v1_ps(_request: web.Request) -> web.Response:
        ps_list = ctx.active_processes_snapshot(max_cmd_len=200)
        return ctx.cors_json_response({"ok": True, "processes": ps_list, "count": len(ps_list)})

    @authed(ctx, auto_record=False)
    async def handle_v1_exec(request: web.Request) -> web.Response:
        cfg = request.app[APP_CFG]

        # The same gate the streaming endpoint uses. Keeping a second copy
        # here meant a guard added to one endpoint silently missed the
        # other (cubic), which is the exact shape of #93.
        accepted, refusal = await accept_exec_request(
            ctx, request, cfg, event_type="exec_blocked")
        if refusal is not None:
            return refusal
        assert accepted is not None  # the gate returns exactly one of the two

        request_id = accepted.request_id
        cmd = accepted.cmd
        cwd = accepted.cwd
        timeout, max_output, env = (
            accepted.timeout, accepted.max_output, accepted.env)

        slot = ExecSlot(cfg)
        if not await slot.try_acquire():
            return too_many_concurrent(ctx, request_id)

        try:
            # Inside the guard from the first statement after the acquire:
            # anything that raises between taking the permit and the
            # `finally` strands it for the life of the process (cubic,
            # CodeRabbit). `ctx.audit` writes to disk, so it qualifies.
            ctx.audit({"type": "exec_start", "request_id": request_id, "cmd": cmd, "cwd": str(cwd),
                       "timeout": timeout, "client": request.remote or "127.0.0.1"})
            result = await await_while_client_connected(
                request,
                ctx.run_shell_command(
                    request_id=request_id,
                    cmd=cmd,
                    cwd=cwd,
                    env=env,
                    timeout=timeout,
                    max_output=max_output,
                    decode_output_fn=ctx.decode_output,
                ),
            )
            event_type = "exec_timeout" if result.get("timed_out") else "exec_done"
            ctx.audit({"type": event_type, "request_id": request_id, "cmd": cmd,
                       "exit_code": result.get("exit_code"),
                       "duration": result.get("duration_sec"),
                       "truncated": result.get("truncated"),
                       "stdout_bytes": result.get("stdout_bytes"),
                       "stderr_bytes": result.get("stderr_bytes")})
            ctx.record_request(duration=result.get("duration_sec", 0.0),
                               is_exec=True, is_error=not result.get("ok"))
            response = dict(result)
            response.pop("timed_out", None)
            return ctx.cors_json_response(response, status=408 if result.get("timed_out") else 200)
        except ClientDisconnected:
            return client_disconnect_response(
                ctx, request, event_type="exec_client_disconnected",
                request_id=request_id, cmd=cmd,
            )
        except Exception as e:
            duration = 0.0
            ctx.audit({"type": "exec_error", "request_id": request_id, "cmd": cmd,
                       "duration": duration, "error": repr(e)})
            ctx.record_request(duration=duration, is_exec=True, is_error=True)
            return ctx.cors_json_response(
                {"ok": False, "request_id": request_id,
                 "error": "Internal error", "duration_sec": duration},
                status=500,
            )
        finally:
            slot.release()

    # v4.2.0 raw-script endpoint. Policy, staging, cleanup and process
    # execution are shared with MCP in `script_service`.
    @authed(ctx, auto_record=False)
    async def handle_v1_exec_script(request: web.Request) -> web.Response:
        cfg = request.app[APP_CFG]
        request_id = str(request.headers.get("X-Arena-Request-Id") or uuid.uuid4())
        body = await request.read()
        interpreter_name = request.headers.get("X-Arena-Interpreter", "").strip()
        timeout_value = request.headers.get("X-Arena-Timeout", cfg["timeout"])
        cwd_value = request.headers.get("X-Arena-Cwd", "")
        script_context = ScriptExecutionContext(
            blocked_reason=ctx.blocked_reason,
            control_check=ctx.control_check,
            is_input_injection_cmd=ctx.is_input_injection_cmd,
            under_root=ctx.under_root,
            audit=ctx.audit,
            record_request=ctx.record_request,
            run_shell_command=ctx.run_shell_command,
            decode_output=ctx.decode_output,
        )
        try:
            outcome = await await_while_client_connected(
                request,
                execute_raw_script(
                    request=ScriptRequest(
                        body=body,
                        interpreter_name=interpreter_name,
                        timeout_value=timeout_value,
                        cwd_value=cwd_value,
                        request_id=request_id,
                        client=request.remote or "127.0.0.1",
                    ),
                    cfg=cfg,
                    ctx=script_context,
                    count_request_on_execution=True,
                ),
            )
            if outcome.result is None:
                return ctx.cors_json_response(outcome.body, status=outcome.status)
            response = dict(outcome.result)
            response.pop("timed_out", None)
            response["interpreter"] = outcome.interpreter
            response["script_bytes"] = len(body)
            return ctx.cors_json_response(response, status=outcome.status)
        except ClientDisconnected:
            return client_disconnect_response(
                ctx, request, event_type="exec_script_client_disconnected",
                request_id=request_id, interpreter=interpreter_name,
            )

    # v4.3.0 NDJSON streaming endpoint. Same auth + gates as /v1/exec, but
    # emits one JSON event per line as bytes arrive from the child process
    # so agents can watch long-running commands (pytest, docker pull, npm
    # build, ...) live instead of blocking on the full response.
    @authed(ctx, auto_record=False)
    async def handle_v1_exec_stream(request: web.Request) -> web.StreamResponse:
        cfg = request.app[APP_CFG]

        accepted, refusal = await accept_exec_request(
            ctx, request, cfg, event_type="exec_stream_blocked")
        if refusal is not None:
            return refusal
        assert accepted is not None  # exactly one of the two is set
        request_id = accepted.request_id
        cmd = accepted.cmd
        cwd = accepted.cwd
        timeout = accepted.timeout
        max_output = accepted.max_output
        env = accepted.env

        # Before `prepare`, deliberately: once the 200 and its headers are
        # on the wire a refusal can only be an error line inside a stream
        # the client already believes succeeded.
        slot = ExecSlot(cfg)
        if not await slot.try_acquire():
            return too_many_concurrent(ctx, request_id)

        # `prepare` is I/O and can fail; so can the audit write. Both sit
        # after the acquire, and before this guard existed either one
        # raising left the permit held for the life of the process
        # (cubic). Measured: five failed `prepare` calls took a
        # capacity-three bridge to zero and /v1/exec answered 429.
        exit_event: dict | None = None
        stream = None
        # Named before the guard: `prepare` failing means the `except` and
        # `finally` below run without them, and a NameError there would
        # replace the real error with a misleading one.
        response: web.StreamResponse | None = None
        emit = None
        try:
            stream_response = await prepared_ndjson_response(request, request_id)
            response = stream_response

            async def _emit(event: dict) -> None:
                # Closes over the non-optional local, so no assert is
                # needed to satisfy the type -- and an assert here would
                # be caught by the `except Exception` below, which Sonar
                # reads as a bug (S5915) and is right to.
                line = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
                await stream_response.write(line)

            emit = _emit

            ctx.audit({"type": "exec_stream_start", "request_id": request_id, "cmd": cmd,
                       "cwd": str(cwd), "timeout": timeout,
                       "client": request.remote or "127.0.0.1"})
            # Keep the first write inside the lifecycle guard: an immediate
            # reset must still release the semaphore and active_exec count.
            await _emit({"type": "meta", "request_id": request_id,
                         "cmd": cmd, "cwd": str(cwd), "timeout": timeout})
            stream = run_shell_command_stream(
                request_id=request_id,
                cmd=cmd,
                cwd=cwd,
                env=env,
                timeout=timeout,
                max_output=max_output,
            )
            exit_event = await forward_stream_events(
                request, stream, emit=_emit, decode_output=ctx.decode_output,
                request_id=request_id,
            )

            record_stream_outcome(ctx, exit_event, request_id=request_id, cmd=cmd)
        except ClientDisconnected:
            record_client_disconnect(
                ctx, request, event_type="exec_stream_client_disconnected",
                request_id=request_id, cmd=cmd,
            )
        except Exception as e:  # noqa: BLE001
            ctx.audit({"type": "exec_stream_error", "request_id": request_id,
                       "cmd": cmd, "error": repr(e)})
            ctx.record_request(duration=0.0, is_exec=True, is_error=True)
            # Best-effort tail-event so the client sees a terminal marker
            # even after an internal error.
            if emit is not None:
                try:
                    await emit({"type": "error", "request_id": request_id,
                                "error": "Internal error"})
                except Exception:
                    pass
        finally:
            await close_command_stream(stream, slot)
            if response is not None:
                try:
                    await response.write_eof()
                except Exception:
                    pass
        if response is None:
            # `prepare` never succeeded, so nothing was written and the
            # handler owes the caller an ordinary error response.
            return err_json(ctx, "Internal error", status=500,
                            request_id=request_id)
        return response

    @authed(ctx, auto_record=False)
    async def handle_v1_kill(request: web.Request) -> web.Response:
        data, jerr = await parse_json_body(request, ctx)
        if jerr is not None:
            ctx.record_request(is_error=True, count_request=False)
            return jerr
        assert data is not None  # the guard above already proved this
        target_id = data.get("request_id")
        # One lookup, not `in` followed by indexing: an MCP worker can finish
        # and remove this process between those operations.
        info = (ctx.active_processes.get(target_id)
                if isinstance(target_id, str) and target_id else None)
        if info is None:
            ctx.record_request(is_error=True, count_request=False)
            return err_json(ctx, "process not found", status=404)
        try:
            os.kill(info["pid"], signal.SIGTERM if os.name != "nt" else signal.CTRL_BREAK_EVENT)
        except Exception:
            pass
        ctx.audit({"type": "process_killed", "target_request_id": target_id,
                   "client": request.remote or "127.0.0.1"})
        ctx.record_request()
        return ctx.cors_json_response({"ok": True, "killed": target_id})

    return ExecHandlers(
        ps=handle_v1_ps,
        exec=handle_v1_exec,
        kill=handle_v1_kill,
        script=handle_v1_exec_script,
        stream=handle_v1_exec_stream,
    )
