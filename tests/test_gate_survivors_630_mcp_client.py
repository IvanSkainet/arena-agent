"""Pin exact observables for every surviving mutant in arena/mcp_client/client.py (#630)."""
from __future__ import annotations

import ast
import inspect
import io
import json
import logging
import os
import queue
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from arena.mcp_client import client as mcp_mod


def _fake_proc(*, stdout_lines=None, poll_result=None, pid=4242):
    """Build an in-memory subprocess stand-in without touching subprocess.Popen."""
    stdin = io.StringIO()
    stdout = io.StringIO("".join(stdout_lines or []))
    wait_timeouts: list[float | None] = []
    terminated = False
    killed = False

    def poll():
        return poll_result

    def terminate():
        nonlocal terminated
        terminated = True

    def wait(timeout=None):
        wait_timeouts.append(timeout)
        return 0

    def kill():
        nonlocal killed
        killed = True

    return SimpleNamespace(
        stdin=stdin,
        stdout=stdout,
        stderr=io.StringIO(),
        pid=pid,
        poll=poll,
        terminate=terminate,
        wait=wait,
        kill=kill,
        wait_timeouts=wait_timeouts,
        get_terminated=lambda: terminated,
        get_killed=lambda: killed,
    )


def _join_reader(c: mcp_mod.McpStdioClient) -> None:
    assert c._reader_thread is not None
    c._reader_thread.join(timeout=5)
    assert not c._reader_thread.is_alive()


def test_logger_name_and_command_extension_strip_once():
    """Pin log channel name and single-extension suffix stripping."""
    assert isinstance(mcp_mod.log, logging.Logger)
    assert mcp_mod.log.name == "arena.mcp_client"
    assert mcp_mod._command_allowed("node.cmd") is True
    assert mcp_mod._command_allowed("node.bat.cmd") is False
    assert mcp_mod._command_allowed("python.cmd.exe") is False


def test_default_arguments_and_now_seam():
    """Pin documented defaults on client/manager methods and the _now() seam."""
    s_start = inspect.signature(mcp_mod.McpStdioClient.start)
    s_req = inspect.signature(mcp_mod.McpStdioClient.request)
    s_lt = inspect.signature(mcp_mod.McpStdioClient.list_tools)
    s_ct = inspect.signature(mcp_mod.McpStdioClient.call_tool)
    m_lt = inspect.signature(mcp_mod.McpClientManager.list_tools)
    m_ct = inspect.signature(mcp_mod.McpClientManager.call_tool)

    assert s_start.parameters["timeout"].default == 60
    assert s_req.parameters["timeout"].default == 120
    assert s_lt.parameters["timeout"].default == 30
    assert s_lt.parameters["refresh"].default is False
    assert s_ct.parameters["timeout"].default == 180
    assert m_lt.parameters["refresh"].default is False
    assert m_lt.parameters["timeout"].default == 30
    assert m_ct.parameters["timeout"].default == 180

    before = time.time()
    sample = mcp_mod._now()
    after = time.time()
    assert before <= sample <= after


def test_optional_none_type_annotations_preserved_for_pyright():
    """Annotations with `from __future__ import annotations` are type-only; pin `| None` in AST."""
    tree = ast.parse(Path(mcp_mod.__file__).read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.annotation, ast.BinOp):
            assert isinstance(node.annotation.op, ast.BitOr), ast.dump(node)
            assert isinstance(node.value, ast.Constant) and node.value.value is None, ast.dump(node)
            found.append(ast.unparse(node.target))
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.annotation, ast.Subscript)
            and isinstance(node.annotation.slice, ast.BinOp)
        ):
            assert isinstance(node.annotation.slice.op, ast.BitOr), ast.dump(node)
            found.append(ast.unparse(node.target))
    assert "self.proc" in found
    assert "self._stdout_q" in found
    assert "self._reader_thread" in found
    assert "self._tools" in found
    assert "_MANAGER" in found


def test_pipe_assertions_require_both_proc_and_stream(monkeypatch):
    """Assert `self.proc and self.proc.stdout/stdin`, never `or`."""
    c = mcp_mod.McpStdioClient("python", [])
    c.proc = SimpleNamespace(stdout=None, stdin=None, poll=lambda: None)
    with pytest.raises(AssertionError):
        c._start_reader()

    monkeypatch.setattr(c, "alive", lambda: True)
    with pytest.raises(AssertionError):
        c._notify("notifications/initialized")
    with pytest.raises(AssertionError):
        c.request("ping")

    c.proc = SimpleNamespace(stdout=io.StringIO(""), stdin=io.StringIO(), poll=lambda: None)
    c2 = mcp_mod.McpStdioClient("python", [])

    class _FlipStdout:
        def __init__(self):
            self.calls = 0

        @property
        def stdout(self):
            self.calls += 1
            return io.StringIO("") if self.calls == 1 else None

    c2.proc = _FlipStdout()  # type: ignore[assignment]
    caught: list[BaseException] = []
    old_hook = threading.excepthook

    def _capture(args):
        caught.append(args.exc_value)

    monkeypatch.setattr(threading, "excepthook", _capture)
    try:
        c2._start_reader()
        _join_reader(c2)
    finally:
        monkeypatch.setattr(threading, "excepthook", old_hook)
    assert any(isinstance(exc, AssertionError) for exc in caught)


def test_reader_thread_identity_clean_run_and_line_bounds(monkeypatch, caplog):
    """Pin thread name/daemon, no spurious dropped logs, and exact _MAX_LINE_CHARS boundary."""
    monkeypatch.setattr(mcp_mod, "_MAX_LINE_CHARS", 20)
    at_limit = ("a" * 19) + "\n"
    over1 = ("b" * 20) + "\n"
    over2 = ("c" * 21) + "\n"
    over3 = ("d" * 22) + "\n"
    after = '{"id":1}\n'

    clean = mcp_mod.McpStdioClient("python", [])
    clean.proc = _fake_proc(stdout_lines=[at_limit])
    with caplog.at_level(logging.WARNING, logger="arena.mcp_client"):
        clean._start_reader()
        assert clean._reader_thread is not None
        assert clean._reader_thread.name == "arena-mcp-stdout-reader"
        assert clean._reader_thread.daemon is True
        _join_reader(clean)
    assert clean._stdout_q.get_nowait() == at_limit
    assert clean._stdout_q.get_nowait() is None
    assert not caplog.records

    caplog.clear()
    noisy = mcp_mod.McpStdioClient("python", [])
    noisy.proc = _fake_proc(stdout_lines=[at_limit, over1, over2, over3, after])
    with caplog.at_level(logging.WARNING, logger="arena.mcp_client"):
        noisy._start_reader()
        _join_reader(noisy)

    items = []
    while not noisy._stdout_q.empty():
        items.append(noisy._stdout_q.get_nowait())
    assert items == [at_limit, after, None]

    messages = [r.getMessage() for r in caplog.records]
    assert messages == [
        "mcp[python]: dropping oversized output line (21 chars > 20); the server is not speaking usable JSON-RPC",
        "mcp[python]: dropped 3 output line(s)",
    ]


def test_reader_thread_queue_overflow_counts_each_dropped_line(monkeypatch, caplog):
    """Queue overflow increments dropped once per evicted item and logs exact total."""
    monkeypatch.setattr(mcp_mod, "_MAX_LINE_CHARS", 1024)
    c = mcp_mod.McpStdioClient("python", [])
    c._stdout_q = queue.Queue(maxsize=2)
    c.proc = _fake_proc(stdout_lines=["L1\n", "L2\n", "L3\n", "L4\n", "L5\n"])
    with caplog.at_level(logging.WARNING, logger="arena.mcp_client"):
        c._start_reader()
        _join_reader(c)

    items = []
    while not c._stdout_q.empty():
        items.append(c._stdout_q.get_nowait())
    assert items == ["L5\n", None]
    assert [r.getMessage() for r in caplog.records] == [
        "mcp[python]: dropped 3 output line(s)",
    ]


def test_stop_checks_poll_and_wait_timeout():
    """Pin `proc is not None and proc.poll() is None` and exact `wait(timeout=5)`."""
    c_none = mcp_mod.McpStdioClient("python", [])
    c_none.stop()

    exited = _fake_proc(poll_result=0)
    c_exited = mcp_mod.McpStdioClient("python", [])
    c_exited.proc = exited
    c_exited.stop()
    assert exited.get_terminated() is False
    assert exited.wait_timeouts == []

    running = _fake_proc(poll_result=None)
    c_running = mcp_mod.McpStdioClient("python", [])
    c_running.proc = running
    c_running.stop()
    assert running.get_terminated() is True
    assert running.wait_timeouts == [5]


def test_request_broken_pipe_deadlines_poll_interval_and_bad_json(monkeypatch):
    """Pin pipe-broken message, exact deadline<=0 vs 0.5, min(remaining, 0.5), and bad-JSON continue."""
    c_pipe = mcp_mod.McpStdioClient("python", [])
    proc_pipe = _fake_proc()

    def broken_write(_s):
        raise BrokenPipeError("gone")

    proc_pipe.stdin.write = broken_write  # type: ignore[method-assign]
    c_pipe.proc = proc_pipe
    with pytest.raises(mcp_mod.McpError) as exc_pipe:
        c_pipe.request("m")
    assert str(exc_pipe.value) == "server pipe broken: gone"

    # remaining == 0.0 must time out immediately with exact message.
    ticks_zero = iter([100.0, 110.0])
    monkeypatch.setattr(mcp_mod, "_now", lambda: next(ticks_zero))
    c_zero = mcp_mod.McpStdioClient("python", [])
    c_zero.proc = _fake_proc()
    c_zero._stdout_q.put_nowait('{"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n')
    with pytest.raises(mcp_mod.McpError) as exc_to:
        c_zero.request("m", timeout=10)
    assert str(exc_to.value) == "MCP 'm' timed out after 10s; server stopped"

    # remaining == 0.5 must NOT time out; poll timeout uses min(remaining, 0.5); invalid JSON continues.
    ticks_half = iter([200.0, 200.5, 200.5])
    monkeypatch.setattr(mcp_mod, "_now", lambda: next(ticks_half))
    c_half = mcp_mod.McpStdioClient("python", [])
    c_half.proc = _fake_proc()
    seen_get_timeouts: list[float | None] = []
    real_q = c_half._stdout_q
    real_q.put_nowait("{not-valid-json\n")
    real_q.put_nowait('{"jsonrpc":"2.0","id":1,"result":{"ok":true}}\n')

    class _SpyQueue:
        def get(self, timeout=None):
            seen_get_timeouts.append(timeout)
            return real_q.get(timeout=timeout)

    c_half._stdout_q = _SpyQueue()  # type: ignore[assignment]
    assert c_half.request("m", timeout=1.0)["result"] == {"ok": True}
    assert seen_get_timeouts == [0.5, 0.5]

    # When remaining = 2.0, get(timeout=min(2.0, 0.5)) must pass 0.5 (not 1.5).
    ticks_cap = iter([300.0, 300.0])
    monkeypatch.setattr(mcp_mod, "_now", lambda: next(ticks_cap))
    c_cap = mcp_mod.McpStdioClient("python", [])
    c_cap.proc = _fake_proc()
    cap_timeouts: list[float | None] = []
    cap_q = c_cap._stdout_q
    cap_q.put_nowait('{"jsonrpc":"2.0","id":1,"result":{}}\n')

    class _CapQueue:
        def get(self, timeout=None):
            cap_timeouts.append(timeout)
            return cap_q.get(timeout=timeout)

    c_cap._stdout_q = _CapQueue()  # type: ignore[assignment]
    c_cap.request("m", timeout=2.0)
    assert cap_timeouts == [0.5]


def test_call_tool_wire_payload_and_missing_is_error_default():
    """Pin tools/call argument keys, arguments handling, and default isError=False."""
    c = mcp_mod.McpStdioClient("python", [])
    proc = _fake_proc()
    c.proc = proc
    c._stdout_q.put_nowait(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"content": []}}) + "\n")
    c._stdout_q.put_nowait(json.dumps({"jsonrpc": "2.0", "id": 2, "result": {}}) + "\n")

    res_none = c.call_tool("echo", None)
    res_args = c.call_tool("echo", {"x": 7})
    sent = [json.loads(line) for line in proc.stdin.getvalue().splitlines()]

    assert sent[0]["params"] == {"name": "echo", "arguments": {}}
    assert sent[1]["params"] == {"name": "echo", "arguments": {"x": 7}}
    assert res_none["ok"] is True
    assert res_none["isError"] is False
    assert res_args["ok"] is True


def test_manager_default_paths_run_dir_and_load_config(tmp_path, monkeypatch):
    """Pin default mcp/mcp.json path, _run_dir mkdir kwargs, and exact _load_config fallback."""
    monkeypatch.setattr(mcp_mod, "agent_home", lambda: tmp_path)
    mgr_default = mcp_mod.McpClientManager()
    assert mgr_default.config_path == tmp_path / "mcp" / "mcp.json"

    nested = mcp_mod.McpClientManager(config_path=tmp_path / "a" / "b" / "mcp.json")
    assert nested._run_dir() == tmp_path / "a" / "b" / "run"
    assert (tmp_path / "a" / "b" / "run").is_dir()

    seen_mkdir: list[tuple[bool, bool]] = []

    class _SpyPath:
        def mkdir(self, *, parents: bool = False, exist_ok: bool = False) -> None:
            seen_mkdir.append((parents, exist_ok))

    monkeypatch.setattr(nested, "_run_path", lambda: _SpyPath())
    nested._run_dir()
    assert seen_mkdir == [(True, True)]

    missing_mgr = mcp_mod.McpClientManager(config_path=tmp_path / "missing.json")
    assert missing_mgr._load_config() == {"mcpServers": {}}
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    assert mcp_mod.McpClientManager(config_path=bad)._load_config() == {"mcpServers": {}}
    arr = tmp_path / "arr.json"
    arr.write_text("[1, 2]", encoding="utf-8")
    assert mcp_mod.McpClientManager(config_path=arr)._load_config() == {"mcpServers": {}}


def test_record_pidfile_guard_and_exact_schema(tmp_path, monkeypatch):
    """Pin pidfile skipping without pid and exact JSON schema written in utf-8."""
    mgr = mcp_mod.McpClientManager(config_path=tmp_path / "mcp.json")
    c_no_proc = mcp_mod.McpStdioClient("python", [])
    mgr._record_pidfile("srv", c_no_proc)
    assert not (tmp_path / "run" / "srv.json").exists()

    c_zero_pid = mcp_mod.McpStdioClient("python", [])
    c_zero_pid.proc = SimpleNamespace(pid=0)  # type: ignore[assignment]
    mgr._record_pidfile("srv", c_zero_pid)
    assert not (tmp_path / "run" / "srv.json").exists()

    monkeypatch.setattr(mcp_mod, "_now", lambda: 1234.5)
    c_live = mcp_mod.McpStdioClient("python", [])
    c_live.proc = SimpleNamespace(pid=5555)  # type: ignore[assignment]
    mgr._record_pidfile("srv", c_live)
    pidfile = tmp_path / "run" / "srv.json"
    assert pidfile.exists()
    data = json.loads(pidfile.read_text(encoding="utf-8"))
    assert data == {
        "name": "srv",
        "pid": 5555,
        "bridge_pid": os.getpid(),
        "started": 1234.5,
        "command": "python",
    }


class _FakeNoSuchProcess(Exception):
    pass


class _FakeReapProc:
    def __init__(self, pid: int, create_t: float, terminated: list[int], wait_calls: list[tuple[int, float | None]]):
        self.pid = pid
        self._create_t = create_t
        self._terminated = terminated
        self._wait_calls = wait_calls

    def create_time(self) -> float:
        return self._create_t

    def terminate(self) -> None:
        self._terminated.append(self.pid)

    def wait(self, timeout=None) -> int:
        self._wait_calls.append((self.pid, timeout))
        return 0


def _fake_psutil_for_reap():
    wait_calls: list[tuple[int, float | None]] = []
    terminated: list[int] = []
    create_times = {
        1006: 100_000,
        1007: 100_000,
        1008: 186_401,  # |186401 - 100000| = 86401 -> skip
        1009: 86_401,   # |86401 - 0| = 86401 -> skip (started or 0, NOT or 1!)
        1010: 186_400,  # |186400 - 100000| = 86400 -> exact boundary -> reap!
        1011: 100_100,  # |100100 - 100000| = 100 -> reap!
    }
    proc_map = {pid: _FakeReapProc(pid, ts, terminated, wait_calls) for pid, ts in create_times.items()}

    def fake_process(pid: int):
        if pid in (1003, 1004):
            raise _FakeNoSuchProcess(pid)
        if pid == 1005:
            raise RuntimeError("access denied")
        return proc_map[pid]

    fake_psutil = SimpleNamespace(
        NoSuchProcess=_FakeNoSuchProcess,
        Process=fake_process,
        pid_exists=lambda pid: pid == 7777,
    )
    return fake_psutil, terminated, wait_calls


def test_reap_orphans_continue_branches_pid_reuse_window_and_fallback_name(tmp_path, monkeypatch):
    """Cover every continue branch, exact 86400 boundary, and name/started fallbacks in reap_orphans."""
    mgr = mcp_mod.McpClientManager(config_path=tmp_path / "mcp.json")
    run_dir = mgr._run_dir()

    def write_pf(filename: str, payload: dict) -> Path:
        pf = run_dir / filename
        pf.write_text(json.dumps(payload), encoding="utf-8")
        return pf

    write_pf("01_bad_json.json", {})
    (run_dir / "01_bad_json.json").write_text("{", encoding="utf-8")
    write_pf("02_non_int.json", {"pid": "x"})
    write_pf("03_gone.json", {"name": "gone_real", "pid": 1003, "bridge_pid": 9001, "started": 100})
    write_pf("gone_real.json", {"pid": 1006, "bridge_pid": os.getpid(), "started": 100_000})
    write_pf("04_stem_fallback.json", {"name": "", "pid": 1004, "bridge_pid": 9001, "started": 100})
    write_pf("05_proc_err.json", {"pid": 1005, "bridge_pid": 9001, "started": 100})
    write_pf("06_own_bridge.json", {"pid": 1006, "bridge_pid": os.getpid(), "started": 100_000})
    write_pf("07_other_live.json", {"pid": 1007, "bridge_pid": 7777, "started": 100_000})
    write_pf("08_reuse_over.json", {"pid": 1008, "bridge_pid": 9001, "started": 100_000})
    write_pf("09_reuse_none_over.json", {"pid": 1009, "bridge_pid": 9001, "started": None})
    write_pf("10_reuse_edge_ok.json", {"pid": 1010, "bridge_pid": 9001, "started": 100_000})
    write_pf("11_reuse_close_ok.json", {"pid": 1011, "bridge_pid": 9001, "started": 100_000})

    fake_psutil, terminated, wait_calls = _fake_psutil_for_reap()
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)

    res = mgr.reap_orphans()
    assert res == {"ok": True, "reaped": [1010, 1011], "skipped": [1005, 1008, 1009]}
    assert terminated == [1010, 1011]
    assert wait_calls == [(1010, 5), (1011, 5)]
    assert (run_dir / "03_gone.json").exists()
    assert not (run_dir / "gone_real.json").exists()
    assert not (run_dir / "04_stem_fallback.json").exists()
    assert (run_dir / "06_own_bridge.json").exists()
    assert (run_dir / "07_other_live.json").exists()


def test_get_client_forwarding_and_unregistered_message(tmp_path, monkeypatch):
    """Pin exact unregistered message and forwarding of command/args/env/cwd."""
    conf = tmp_path / "mcp.json"
    conf.write_text(json.dumps({
        "mcpServers": {
            "full": {"command": "python", "args": ["-u"], "env": {"K": "V"}, "cwd": str(tmp_path)},
            "empty_cmd": {"args": ["-x"]},
        }
    }), encoding="utf-8")

    mgr = mcp_mod.McpClientManager(config_path=conf)
    with pytest.raises(mcp_mod.McpError) as exc_missing:
        mgr.get_client("missing")
    assert str(exc_missing.value) == (
        f"MCP server 'missing' is not registered in {conf}. "
        "Install it first (marketplace install / mcp.json)."
    )

    seen_init: list[tuple[str, list[str] | None, dict[str, str] | None, str | None]] = []

    class _FakeClient:
        def __init__(self, command, args=None, env=None, cwd=None):
            seen_init.append((command, args, env, cwd))
            self.command = command
            self.proc = SimpleNamespace(pid=2026)

        def alive(self) -> bool:
            return True

        def start(self):
            return {}

    monkeypatch.setattr(mcp_mod, "McpStdioClient", _FakeClient)
    c = mgr.get_client("full")
    assert c.command == "python"
    assert seen_init == [("python", ["-u"], {"K": "V"}, str(tmp_path))]

    mgr.get_client("empty_cmd")
    assert seen_init[-1] == ("", ["-x"], {}, None)


def test_get_manager_singleton_and_atexit_stop_all(monkeypatch):
    """Pin _MANAGER initial None state, lazy creation, and _atexit_stop_all guard."""
    stopped: list[str] = []

    class _FakeManager:
        def stop_all(self):
            stopped.append("stopped")

    monkeypatch.setattr(mcp_mod, "_MANAGER", None)
    mcp_mod._atexit_stop_all()
    assert stopped == []

    monkeypatch.setattr(mcp_mod, "McpClientManager", _FakeManager)
    m1 = mcp_mod.get_manager()
    m2 = mcp_mod.get_manager()
    assert isinstance(m1, _FakeManager)
    assert m1 is m2

    mcp_mod._atexit_stop_all()
    assert stopped == ["stopped"]
