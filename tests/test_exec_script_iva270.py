"""IVA-270: one guarded raw-script executor shared by HTTP and main MCP."""
from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from arena.app_keys import APP_CFG
from arena.exec.concurrency import ExecSlot, ThreadSafeExecSemaphore
from arena.exec.handlers import make_exec_handlers
from arena.exec.interpreters import _INTERPRETERS
from arena.exec.script_service import (
    ScriptExecutionContext,
    ScriptExecutionOutcome,
    ScriptRequest,
    execute_raw_script,
)
from arena.extension_bridge.policy import classify_tool_risk
from arena.handler_context import ExecHandlerContext
from arena.mcp import standalone_tools
from arena.mcp.tool_registry import MCP_TOOLS
from arena.mcp.tools import McpToolContext, make_mcp_tool_runtime

SCRIPT = "print('Привет from script')\n"


def _under_root(child: Path, root: Path) -> bool:
    try:
        child.relative_to(root)
        return True
    except ValueError:
        return False


def _cfg(root: Path, *, profile: str = "owner-shell") -> dict[str, Any]:
    return {
        "root": root,
        "profile": profile,
        "timeout": 60,
        "max_timeout": 90,
        "max_output": 10_000,
        "allow_any_cwd": False,
        "max_concurrent": 2,
        "active_exec": 0,
        "semaphore": ThreadSafeExecSemaphore(2),
    }


def _exec_context(runner, audits: list[dict], records: list[dict], *,
                  control=None, matched=None, blocked=None):
    return ExecHandlerContext(
        require_auth=lambda _request: None,
        record_request=lambda **kwargs: records.append(kwargs),
        cors_json_response=lambda payload, status=200: web.json_response(payload, status=status),
        audit=audits.append,
        blocked_reason=lambda _command: blocked,
        control_check=lambda: control,
        is_input_injection_cmd=lambda _command: matched,
        first_word=lambda command: command.split()[0] if command.split() else "",
        under_root=_under_root,
        decode_output=lambda data: data.decode("utf-8", "replace"),
        run_shell_command=runner,
        active_processes={},
        active_processes_snapshot=lambda **_kwargs: [],
        cautious_allow=set(),
        default_max_output=10_000,
    )


def _mcp_context(root: Path, cfg: dict, runner, audits: list[dict], records: list[dict], *,
                 control=None, matched=None, blocked=None) -> McpToolContext:
    def empty(*_args, **_kwargs):
        return {}

    return McpToolContext(
        version="iva270-test",
        bin_dir=root,
        bridge_dir=root,
        reports_dir=root,
        subprocess_kwargs=lambda: {},
        blocked_reason=lambda _command: blocked,
        first_word=lambda command: command.split()[0] if command.split() else "",
        cautious_allow=set(),
        under_root=_under_root,
        write_fact=empty,
        load_facts=lambda *_args, **_kwargs: [],
        recall_sync=empty,
        recall_digest_sync=empty,
        audit=audits.append,
        app_config=lambda: cfg,
        common_status=empty,
        build_plan=empty,
        file_watch_list_sync=empty,
        file_watch_add_sync=empty,
        file_watch_remove_sync=empty,
        react_sync=empty,
        reflect_sync=empty,
        utc_now=lambda: "2026-12-05T00:00:00+00:00",
        skills_list_sync_with_cache=empty,
        skills_run_sync=empty,
        play_beep_sync=empty,
        send_notification_sync=empty,
        control_check=lambda: control,
        is_input_injection_cmd=lambda _command: matched,
        record_request=lambda **kwargs: records.append(kwargs),
        run_shell_command=runner,
        decode_output=lambda data: data.decode("utf-8", "replace"),
    )


def test_exec_script_is_dangerous_and_describes_the_correct_route() -> None:
    tools = {tool["name"]: tool for tool in MCP_TOOLS}
    assert "exec.script" in tools
    assert classify_tool_risk("exec.script") == "dangerous"
    assert "quotes" in tools["exec.script"]["description"]
    assert "multiline" in tools["exec.script"]["description"]
    assert "cmd.exe /c" in tools["exec.exec"]["description"]
    script_schema = tools["exec.script"]["inputSchema"]
    assert {"script", "interpreter"} <= set(script_schema["required"])
    assert set(script_schema["properties"]["interpreter"]["enum"]) == set(_INTERPRETERS)
    # The standalone server has no app-profile/control/cwd context. Do not
    # leak a new, unsupported raw-script tool into its tools/list catalogue.
    assert "exec.script" not in {tool["name"] for tool in standalone_tools.TOOLS}


def test_http_and_mcp_call_the_same_script_runner(tmp_path: Path, monkeypatch) -> None:
    from arena.exec import script_service

    monkeypatch.setattr(script_service, "_which_interpreter", lambda _command: "/fake/python")
    cfg = _cfg(tmp_path)
    calls: list[dict[str, Any]] = []
    audits: list[dict] = []
    records: list[dict] = []

    async def runner(**kwargs):
        staged = list((tmp_path / ".arena_script_tmp").glob("*"))
        assert len(staged) == 1
        calls.append({**kwargs, "staged_bytes": staged[0].read_bytes()})
        return {
            "ok": True,
            "request_id": kwargs["request_id"],
            "exit_code": 0,
            "duration_sec": 0.125,
            "cwd": str(kwargs["cwd"]),
            "stdout": "Привет from script\n",
            "stderr": "",
            "truncated": False,
            "stdout_bytes": 25,
            "stderr_bytes": 0,
            "timed_out": False,
            "error": None,
        }

    async def scenario() -> tuple[dict, dict]:
        app = web.Application()
        app[APP_CFG] = cfg
        http_handlers = make_exec_handlers(
            _exec_context(runner, audits, records))
        app.router.add_post("/script", http_handlers.script)
        async with TestClient(TestServer(app)) as client:
            response = await client.post(
                "/script",
                headers={"X-Arena-Interpreter": "python",
                         "X-Arena-Timeout": "17",
                         "X-Arena-Cwd": str(tmp_path),
                         "X-Arena-Request-Id": "http-script-270"},
                data=SCRIPT.encode("utf-8"),
            )
            http_status = response.status
            http_result = await response.json()

        runtime = make_mcp_tool_runtime(
            _mcp_context(tmp_path, cfg, runner, audits, records))
        mcp_rpc = await runtime.handle_rpc_async({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "exec.script", "arguments": {
                "script": SCRIPT, "interpreter": "python",
                "timeout": 17, "cwd": str(tmp_path),
            }},
        })
        assert http_status == 200
        assert mcp_rpc is not None
        return http_result, mcp_rpc["result"]

    http_result, mcp_result = asyncio.run(scenario())
    assert http_result["exit_code"] == 0
    assert http_result["stdout"] == "Привет from script\n"
    assert http_result["interpreter"] == "python"
    assert http_result["script_bytes"] == len(SCRIPT.encode("utf-8"))
    assert mcp_result["isError"] is False
    structured = mcp_result["structuredContent"]
    assert structured["exit"] == 0
    assert structured["stdout"] == "Привет from script\n"
    assert structured["stderr"] == ""
    assert structured["interpreter"] == "python"
    assert structured["timed_out"] is False
    assert structured["truncated"] is False
    # The text block keeps the result usable by clients predating structuredContent.
    assert json.loads(mcp_result["content"][0]["text"]) == structured
    assert len(calls) == 2
    for call in calls:
        assert call["timeout"] == 17
        assert call["cwd"] == tmp_path
        assert call["max_output"] == 10_000
        assert call["staged_bytes"] == SCRIPT.encode("utf-8")
        # `python` is `python3 {path}` on POSIX and `python {path}` on Windows,
        # where `python3` is not a command the runner can rely on (#745, #748).
        assert call["cmd"].split()[0] in {"python", "python3"}
        assert str(tmp_path / ".arena_script_tmp") in call["cmd"]
    assert not list((tmp_path / ".arena_script_tmp").glob("*"))
    assert [event["type"] for event in audits].count("exec_script_start") == 2
    assert [event["type"] for event in audits].count("exec_script_done") == 2


def test_mcp_streamable_http_exec_script_uses_async_structured_path(
    tmp_path: Path, monkeypatch,
) -> None:
    from arena.app_keys import APP_MCP_SESSIONS
    from arena.exec import script_service
    from arena.handler_context import McpHandlerContext
    from arena.mcp.handlers import make_mcp_handlers

    monkeypatch.setattr(script_service, "_which_interpreter", lambda _command: "/fake/python")
    cfg = _cfg(tmp_path)
    audits: list[dict] = []
    records: list[dict] = []

    async def runner(**kwargs):
        return {
            "ok": True,
            "request_id": kwargs["request_id"],
            "exit_code": 0,
            "duration_sec": 0.01,
            "cwd": str(kwargs["cwd"]),
            "stdout": "mcp http result\n",
            "stderr": "",
            "truncated": False,
            "stdout_bytes": 17,
            "stderr_bytes": 0,
            "timed_out": False,
            "error": None,
        }

    runtime = make_mcp_tool_runtime(
        _mcp_context(tmp_path, cfg, runner, audits, records))
    with ThreadPoolExecutor(max_workers=1) as executor:
        handlers = make_mcp_handlers(McpHandlerContext(
            require_auth=lambda _request: None,
            record_request=lambda **kwargs: records.append(kwargs),
            cors_json_response=lambda payload, status=200: web.json_response(payload, status=status),
            handle_rpc=runtime.handle_rpc,
            log_error=lambda *_args, **_kwargs: None,
            executor=executor,
            handle_rpc_async=runtime.handle_rpc_async,
        ))
        app = web.Application()
        app[APP_MCP_SESSIONS] = {}
        app.router.add_post("/mcp", handlers.mcp_post)

        async def scenario() -> dict:
            async with TestClient(TestServer(app)) as client:
                response = await client.post("/mcp", json={
                    "jsonrpc": "2.0", "id": 31, "method": "tools/call",
                    "params": {"name": "exec.script", "arguments": {
                        "script": SCRIPT, "interpreter": "python",
                        "cwd": str(tmp_path), "timeout": 8,
                    }},
                })
                assert response.status == 200
                payload = await response.json()
                assert payload["id"] == 31
                return payload["result"]

        result = asyncio.run(scenario())

    assert result["isError"] is False
    assert result["structuredContent"]["exit"] == 0
    assert result["structuredContent"]["stdout"] == "mcp http result\n"
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    assert cfg["active_exec"] == 0
    assert not list((tmp_path / ".arena_script_tmp").glob("*"))


def test_sync_mcp_dispatch_uses_the_established_handler_context(
    tmp_path: Path, monkeypatch,
) -> None:
    from arena.exec import script_service

    monkeypatch.setattr(script_service, "_which_interpreter", lambda _command: "/fake/python")
    cfg = _cfg(tmp_path)
    audits: list[dict] = []
    records: list[dict] = []

    async def runner(**kwargs):
        return {
            "ok": True,
            "request_id": kwargs["request_id"],
            "exit_code": 0,
            "duration_sec": 0.01,
            "cwd": str(kwargs["cwd"]),
            "stdout": "sync result\n",
            "stderr": "",
            "truncated": False,
            "stdout_bytes": 12,
            "stderr_bytes": 0,
            "timed_out": False,
            "error": None,
        }

    runtime = make_mcp_tool_runtime(
        _mcp_context(tmp_path, cfg, runner, audits, records))
    response = runtime.handle_rpc({
        "jsonrpc": "2.0", "id": 32, "method": "tools/call",
        "params": {"name": "exec.script", "arguments": {
            "script": SCRIPT, "interpreter": "python", "cwd": str(tmp_path),
        }},
    })

    assert response is not None
    result = response["result"]
    assert result["isError"] is False, result
    assert result["structuredContent"]["stdout"] == "sync result\n"
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    assert cfg["active_exec"] == 0
    assert not list((tmp_path / ".arena_script_tmp").glob("*"))


def test_mcp_script_structured_timeout_and_refusal_shapes() -> None:
    from arena.mcp.tool_exec import _script_result

    timed_out = _script_result(ScriptExecutionOutcome(
        status=408,
        body={},
        result={"ok": False, "request_id": "timeout-270", "exit_code": -1,
                "stdout": "partial", "stderr": "", "timed_out": True,
                "truncated": False, "error": "timeout after 3s"},
        interpreter="python",
    ))
    assert timed_out["structuredContent"]["exit"] is None
    assert timed_out["structuredContent"]["stdout"] == "partial"
    assert timed_out["structuredContent"]["timed_out"] is True
    assert timed_out["structuredContent"]["error"] == "timeout after 3s"
    assert json.loads(timed_out["content"][0]["text"]) == timed_out["structuredContent"]

    refused = _script_result(ScriptExecutionOutcome(
        status=403,
        body={"error": "raw script blocked", "request_id": "refused-270"},
        interpreter="python",
    ))
    assert refused["isError"] is True
    assert refused["structuredContent"]["exit"] is None
    assert refused["structuredContent"]["stdout"] == ""
    assert refused["structuredContent"]["stderr"] == ""
    assert refused["structuredContent"]["error"] == "raw script blocked"


def test_raw_script_policy_gates_refuse_before_running(tmp_path: Path, monkeypatch) -> None:
    from arena.exec import script_service

    monkeypatch.setattr(script_service, "_which_interpreter", lambda _command: "/fake/python")
    base_cfg = _cfg(tmp_path)
    body = b"xdotool key A\n"
    events: list[dict] = []
    records: list[dict] = []
    runs: list[dict] = []

    async def never_run(**kwargs):
        runs.append(kwargs)
        raise AssertionError("a refused script reached the runner")

    def context(*, control=None, matched=None, blocked=None):
        return ScriptExecutionContext(
            blocked_reason=lambda _cmd: blocked,
            control_check=lambda: control,
            is_input_injection_cmd=lambda _cmd: matched,
            under_root=_under_root,
            audit=events.append,
            record_request=lambda **kwargs: records.append(kwargs),
            run_shell_command=never_run,
            decode_output=lambda data: data.decode("utf-8", "replace"),
        )

    async def run(cfg, *, cwd="", control=None, matched=None, blocked=None):
        return await execute_raw_script(
            request=ScriptRequest(
                body=body,
                interpreter_name="python",
                timeout_value=10,
                cwd_value=cwd,
                request_id="policy-270",
                client="mcp",
            ),
            cfg=cfg,
            ctx=context(control=control, matched=matched, blocked=blocked),
            count_request_on_execution=False,
        )

    cautious = dict(base_cfg, profile="cautious")
    refused_profile = asyncio.run(run(cautious))
    assert refused_profile.status == 403
    assert "cautious" in refused_profile.body["error"]

    paused = {"ok": False, "error": "control_paused", "status": "paused"}
    refused_control = asyncio.run(run(
        base_cfg, control=paused, matched="xdotool key"))
    assert refused_control.status == 403
    assert refused_control.body["matched"] == "xdotool key"

    refused_cwd = asyncio.run(run(base_cfg, cwd=str(tmp_path.parent)))
    assert refused_cwd.status == 403
    assert "under root" in refused_cwd.body["error"]

    refused_blocklist = asyncio.run(run(base_cfg, blocked="blocked interpreter"))
    assert refused_blocklist.status == 403
    assert refused_blocklist.body["error"] == "blocked interpreter"

    assert not runs
    assert base_cfg["active_exec"] == 0
    assert any(event["type"] == "exec_script_blocked_control" for event in events)
    assert not list((tmp_path / ".arena_script_tmp").glob("*"))


def test_mcp_cancellation_releases_slot_and_staged_script(tmp_path: Path, monkeypatch) -> None:
    from arena.exec import script_service

    monkeypatch.setattr(script_service, "_which_interpreter", lambda _command: "/fake/python")
    cfg = _cfg(tmp_path)
    started = asyncio.Event()
    stopped = asyncio.Event()
    audits: list[dict] = []
    records: list[dict] = []

    async def blocking_runner(**_kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    runtime = make_mcp_tool_runtime(
        _mcp_context(tmp_path, cfg, blocking_runner, audits, records))

    async def scenario():
        task = asyncio.create_task(runtime.handle_rpc_async({
            "jsonrpc": "2.0", "id": 9, "method": "tools/call",
            "params": {"name": "exec.script", "arguments": {
                "script": SCRIPT, "interpreter": "python", "cwd": str(tmp_path),
            }},
        }))
        await asyncio.wait_for(started.wait(), timeout=10)
        assert cfg["active_exec"] == 1
        assert list((tmp_path / ".arena_script_tmp").glob("*"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert stopped.is_set()
    assert cfg["active_exec"] == 0
    assert cfg["semaphore"]._value == 2
    assert not list((tmp_path / ".arena_script_tmp").glob("*"))


def test_exec_capacity_is_safe_across_event_loops() -> None:
    cfg = {"semaphore": ThreadSafeExecSemaphore(1), "active_exec": 0}
    first = ExecSlot(cfg)
    second = ExecSlot(cfg)
    assert asyncio.run(first.try_acquire()) is True
    assert asyncio.run(second.try_acquire()) is False
    assert cfg["active_exec"] == 1
    first.release()
    assert asyncio.run(second.try_acquire()) is True
    second.release()
    assert cfg["active_exec"] == 0


def test_exec_capacity_is_atomic_for_concurrent_mcp_workers() -> None:
    capacity = 3
    cfg = {"semaphore": ThreadSafeExecSemaphore(capacity), "active_exec": 0}
    barrier = threading.Barrier(8)
    held: list[ExecSlot] = []
    held_lock = threading.Lock()

    def contend() -> bool:
        slot = ExecSlot(cfg)
        barrier.wait(timeout=5)
        acquired = asyncio.run(slot.try_acquire())
        if acquired:
            with held_lock:
                held.append(slot)
        return acquired

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _index: contend(), range(8)))

    assert sum(results) == capacity
    assert cfg["active_exec"] == capacity
    for slot in held:
        slot.release()
    assert cfg["active_exec"] == 0
    assert cfg["semaphore"]._value == capacity


def test_windows_powershell_bom_and_cmd_interpreter(monkeypatch) -> None:
    from arena.exec import interpreters, script_service

    source = "Write-Output 'Привет'".encode("utf-8")
    assert script_service._script_file_bytes(source, "powershell", windows=True).startswith(b"\xef\xbb\xbf")
    assert script_service._script_file_bytes(b"\xef\xbb\xbf" + source, "powershell", windows=True) == b"\xef\xbb\xbf" + source
    assert script_service._script_file_bytes(source, "pwsh", windows=True) == source

    monkeypatch.setattr(interpreters, "_on_windows", lambda: True)
    resolved = interpreters._resolve_interpreter("cmd")
    assert resolved is not None
    key, config = resolved
    assert key == "cmd"
    assert interpreters.interpreter_runs_here(config)
    assert interpreters.interpreter_command(config).startswith("cmd.exe /d /s /c call ")
    assert config["suffix"] == ".cmd"
