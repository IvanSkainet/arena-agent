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
from dataclasses import dataclass, replace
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
class ScriptExecutionContext:  # pylint: disable=too-many-instance-attributes
    """Runtime dependencies used by the shared raw-script executor."""
    # Eight callables, and every one of them is a dependency the executor cannot
    # reach itself: splitting them into two bundles would only move the import
    # list from one place to two (#748 review, Codacy R0902).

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


@dataclass(frozen=True)
class ScriptRequest:
    """One raw-script call, as the transport saw it."""

    body: bytes
    interpreter_name: object
    timeout_value: Any
    cwd_value: object
    request_id: str
    client: str


@dataclass(frozen=True)
class _RunPlan:
    """What the gates settled: where the script runs, and under which ceilings."""

    root: Path
    cwd: Path
    timeout: int
    max_output: int


class _ScriptRun:
    """One gated raw-script execution: the request, its context, and what the gates settled."""

    def __init__(self, request: ScriptRequest, ctx: ScriptExecutionContext,
                 cfg: dict[str, Any], count_request_on_execution: bool) -> None:
        """Take the request and the policy context; nothing is decided yet."""
        self.request = request
        self.ctx = ctx
        self.cfg = cfg
        self.count = count_request_on_execution
        self.plan: _RunPlan | None = None
        self.interp_key = ""
        self.interp_cfg: dict[str, Any] = {}

    async def outcome(self) -> ScriptExecutionOutcome:
        """Refuse, or run once inside the shared exec slot."""
        refusal = self._gates()
        if refusal is not None:
            return refusal
        return await self._slotted()

    def _gates(self) -> ScriptExecutionOutcome | None:
        """Every refusal the HTTP route and the MCP tool share, in the order they apply."""
        for gate in (self._gate_body, self._gate_profile, self._gate_control):
            refusal = gate()
            if refusal is not None:
                return refusal
        return self._plan_run()

    def _gate_body(self) -> ScriptExecutionOutcome | None:
        """Refuse a body that is not bytes, is empty, or is over the size cap."""
        if not isinstance(self.request.body, bytes):
            return self._refuse("script body must be bytes", 400)
        if not self.request.body:
            return self._refuse("empty script body", 400)
        if len(self.request.body) > MAX_SCRIPT_BYTES:
            return self._refuse(
                f"script body too large: {len(self.request.body)} bytes; cap is {MAX_SCRIPT_BYTES}",
                413,
            )
        return None

    def _gate_profile(self) -> ScriptExecutionOutcome | None:
        """Resolve the interpreter, then refuse a raw script under the cautious profile."""
        pair = self._interpreter_pair()
        if isinstance(pair, ScriptExecutionOutcome):
            return pair
        self.interp_key, self.interp_cfg = pair
        interp_key = self.interp_key
        profile = str(self.cfg.get("profile") or os.environ.get("ARENA_PROFILE", "owner-shell"))
        if profile.strip().lower() != "cautious":
            return None
        reason = "raw scripts require owner-shell; cautious cannot inspect script semantics"
        self._audit({"type": "exec_script_blocked", "request_id": self.request.request_id,
                     "interpreter": interp_key, "reason": reason, "client": self.request.client})
        return self._refuse(reason, 403, interp_key)

    def _interpreter_pair(self) -> tuple[str, dict[str, Any]] | ScriptExecutionOutcome:
        """Resolve the interpreter name and prove this host can run it."""
        supplied_name = str(self.request.interpreter_name or "").strip()
        resolved = _resolve_interpreter(supplied_name)
        if resolved is None:
            return self._refuse(
                f"unsupported interpreter {supplied_name!r}. Supported: "
                + ", ".join(sorted(_INTERPRETERS.keys())),
                400,
            )
        interp_key, interp_cfg = resolved
        if not interpreter_runs_here(interp_cfg):
            return self._refuse(
                f"interpreter {interp_key!r} not available on this OS", 400, interp_key)
        if not _which_interpreter(interpreter_command(interp_cfg)):
            return self._refuse(
                f"interpreter {interp_key!r} not installed / not on PATH", 400, interp_key)
        return interp_key, interp_cfg

    def _gate_control(self) -> ScriptExecutionOutcome | None:
        """Apply the control policy to the script text, exactly as to a command line."""
        if self.ctx.control_check is None or self.ctx.is_input_injection_cmd is None:
            return self._refuse(
                "raw-script execution refused: control policy context is unavailable",
                503, self.interp_key,
            )
        control_error = control_injection_error(
            command=self.ctx.decode_output(self.request.body),
            request_id=self.request.request_id,
            control_check=self.ctx.control_check,
            injection_matcher=self.ctx.is_input_injection_cmd,
        )
        if control_error is None:
            return None
        self._audit({
            "type": "exec_script_blocked_control",
            "request_id": self.request.request_id,
            "reason": control_error.get("error"),
            "matched": control_error["matched"],
            "client": self.request.client,
            "interpreter": self.interp_key,
        })
        self.ctx.record_request(is_error=True, count_request=False)
        return ScriptExecutionOutcome(status=403, body=control_error,
                                      interpreter=self.interp_key)

    def _plan_run(self) -> ScriptExecutionOutcome | None:
        """Read the ceilings, then resolve `cwd` under the bridge root policy."""
        configured = self._runtime_config()
        if isinstance(configured, ScriptExecutionOutcome):
            return configured
        root, timeout, max_output = configured
        cwd = self._resolve_cwd(root)
        if isinstance(cwd, ScriptExecutionOutcome):
            return cwd
        self.plan = _RunPlan(root=root, cwd=cwd, timeout=timeout, max_output=max_output)
        return None

    def _runtime_config(self) -> tuple[Path, int, int] | ScriptExecutionOutcome:
        """Read the root, the timeout and the output cap; 503 when the runtime is not wired."""
        try:
            root = Path(self.cfg["root"])
            timeout = _timeout_for_request(self.request.timeout_value, self.cfg)
            max_output = int(self.cfg["max_output"])
            if "semaphore" not in self.cfg or self.cfg["semaphore"] is None:
                raise KeyError("semaphore")
        except (KeyError, TypeError, ValueError) as exc:
            self._audit({"type": "exec_script_error", "request_id": self.request.request_id,
                         "interpreter": self.interp_key, "error": repr(exc)})
            self.ctx.record_request(is_error=True, count_request=False)
            return ScriptExecutionOutcome(
                status=503,
                body={"ok": False, "request_id": self.request.request_id,
                      "error": "script execution runtime is not configured"},
                interpreter=self.interp_key,
            )
        return root, timeout, max_output

    def _resolve_cwd(self, root: Path) -> Path | ScriptExecutionOutcome:
        """Resolve `cwd` under the root policy, answering 400 or 403 when it may not run."""
        cwd_text = str(self.request.cwd_value or "").strip()
        allow_any = self.cfg.get("allow_any_cwd", False)
        boundary = None if allow_any else self.ctx.under_root
        if boundary is None and not allow_any:
            return self._refuse(
                "raw-script execution refused: cwd policy is unavailable",
                503, self.interp_key,
            )
        cwd, cwd_error = usable_cwd(cwd_text, root, under_root=boundary)
        if cwd_error:
            status = 403 if cwd_error.startswith(OUTSIDE_ROOT) else 400
            return self._refuse(cwd_error, status, self.interp_key)
        assert cwd is not None
        return cwd

    async def _slotted(self) -> ScriptExecutionOutcome:
        """Run once inside the shared exec slot, and always give the slot and the file back."""
        assert self.plan is not None
        slot = ExecSlot(self.cfg)
        if not await slot.try_acquire():
            return self._refuse("too many concurrent exec requests", 429, self.interp_key)
        tmp_path: str | None = None
        try:
            # Staged inside the guard: a cancellation between the write and the
            # runner must still leave no file behind (it used to, and the test
            # for the MCP cancellation path caught it).
            tmp_path = stage_script(self.plan.root, self.request.request_id,
                                    str(self.interp_cfg["suffix"]))
            return await self._stage_and_run(tmp_path)
        except Exception as exc:  # noqa: BLE001 -- audit and translate runner/staging failures
            return self._failed(exc)
        finally:
            slot.release()
            if tmp_path is not None:
                self._remove_staged(tmp_path)

    async def _stage_and_run(self, tmp_path: str) -> ScriptExecutionOutcome:
        """Write the body into the staged file, pass the command gate, and run it once."""
        assert self.plan is not None
        request_id = self.request.request_id
        Path(tmp_path).write_bytes(
            _script_file_bytes(self.request.body, self.interp_key, windows=os.name == "nt"))
        # The staged file keeps mkstemp's 0o600. The interpreter reads it as an
        # argument (`sh <path>`, `python <path>`), so no execute bit is needed, and
        # AGENTS.md's file-mode discipline asks for 0o600 on tempfile paths. Only
        # the containing `.arena_script_tmp` directory is 0o700 (`stage_script`).
        full_cmd = interpreter_command(self.interp_cfg).format(
            path=interpreter_path_arg(self.interp_cfg, tmp_path))
        blocked = self.ctx.blocked_reason(full_cmd)
        if blocked:
            self._audit({"type": "exec_script_blocked", "request_id": request_id,
                         "interpreter": self.interp_key, "reason": blocked,
                         "client": self.request.client})
            self.ctx.record_request(is_error=True, count_request=False)
            return ScriptExecutionOutcome(
                status=403,
                body={"ok": False, "error": blocked, "request_id": request_id},
                interpreter=self.interp_key,
            )
        return await self._run(full_cmd)

    async def _run(self, full_cmd: str) -> ScriptExecutionOutcome:
        """Hand the staged command to the runner and turn its result into an outcome."""
        assert self.plan is not None
        self._audit({"type": "exec_script_start", "request_id": self.request.request_id,
                     "interpreter": self.interp_key, "bytes": len(self.request.body),
                     "cwd": str(self.plan.cwd), "timeout": self.plan.timeout,
                     "client": self.request.client})
        result = await self.ctx.run_shell_command(
            request_id=self.request.request_id,
            cmd=full_cmd,
            cwd=self.plan.cwd,
            env=os.environ.copy(),
            timeout=self.plan.timeout,
            max_output=self.plan.max_output,
            decode_output_fn=self.ctx.decode_output,
        )
        self._audit(_done_event(self.request.request_id, self.interp_key, result))
        self.ctx.record_request(
            duration=result.get("duration_sec", 0.0),
            is_exec=True,
            is_error=not result.get("ok"),
            count_request=self.count,
        )
        return ScriptExecutionOutcome(
            status=408 if result.get("timed_out") else 200,
            body={}, result=dict(result), interpreter=self.interp_key,
        )

    def _failed(self, exc: Exception) -> ScriptExecutionOutcome:
        """Audit and translate a runner or staging failure into a 500."""
        self._audit({"type": "exec_script_error", "request_id": self.request.request_id,
                     "interpreter": self.interp_key, "error": repr(exc)})
        self.ctx.record_request(duration=0.0, is_exec=True, is_error=True, count_request=self.count)
        return ScriptExecutionOutcome(
            status=500,
            body={"ok": False, "request_id": self.request.request_id,
                  "error": "Internal error", "duration_sec": 0.0,
                  "interpreter": self.interp_key},
            interpreter=self.interp_key,
        )

    def _remove_staged(self, tmp_path: str) -> None:
        """Delete the staged script, auditing a failure that is not "already gone"."""
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            return
        except OSError as unlink_error:
            with contextlib.suppress(Exception):
                self._audit({"type": "exec_script_cleanup_failed",
                             "request_id": self.request.request_id, "path": tmp_path,
                             "error": repr(unlink_error)})

    def _audit(self, event: dict[str, Any]) -> None:
        """Record one audit event under the shared key name."""
        self.ctx.audit(event)

    def _refuse(self, message: str, status: int,
                interp_key: str | None = None) -> ScriptExecutionOutcome:
        """A refusal that also records the error counter."""
        return _response_error(self.ctx, self.request.request_id, message, status,
                               interpreter=interp_key)


def _done_event(request_id: str, interp_key: str, result: dict[str, Any]) -> dict[str, Any]:
    """The audit event for a finished run, named for how it ended."""
    return {
        "type": "exec_script_timeout" if result.get("timed_out") else "exec_script_done",
        "request_id": request_id,
        "interpreter": interp_key,
        "exit_code": result.get("exit_code"),
        "duration": result.get("duration_sec"),
        "truncated": result.get("truncated"),
        "stdout_bytes": result.get("stdout_bytes"),
        "stderr_bytes": result.get("stderr_bytes"),
    }


async def execute_raw_script(
    *,
    request: ScriptRequest,
    cfg: dict[str, Any],
    ctx: ScriptExecutionContext,
    count_request_on_execution: bool,
) -> ScriptExecutionOutcome:
    """Apply the HTTP script gates, stage one file, and run it once; counts depend on the caller."""
    request = replace(
        request,
        request_id=str(request.request_id or uuid.uuid4()),
        client=request.client or "127.0.0.1",
    )
    return await _ScriptRun(request, ctx, cfg, count_request_on_execution).outcome()


__all__ = [
    "MAX_SCRIPT_BYTES",
    "ScriptRequest",
    "ScriptExecutionContext",
    "ScriptExecutionOutcome",
    "execute_raw_script",
]
