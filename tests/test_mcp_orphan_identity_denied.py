"""Do not signal a process when its recorded identity cannot be verified."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from arena.mcp_client.client import McpClientManager


@pytest.mark.parametrize("failure", ["owner", "child"])
def test_reap_preserves_process_and_marker_when_identity_is_denied(tmp_path, monkeypatch, failure):
    terminated = []

    class Denied(Exception):
        pass

    class NoSuchProcess(Exception):
        pass

    class Process:
        def __init__(self, pid):
            self.pid = pid

        def create_time(self):
            if failure == "child":
                raise Denied("start identity is unavailable")
            return 1

        def terminate(self):
            terminated.append(self.pid)

        def wait(self, timeout):
            return 0

    def owner_alive(pid):
        if failure == "owner":
            raise Denied("owner identity is unavailable")
        return False

    fake = SimpleNamespace(Process=Process, NoSuchProcess=NoSuchProcess, pid_exists=owner_alive)
    monkeypatch.setitem(sys.modules, "psutil", fake)
    mgr = McpClientManager(config_path=tmp_path / "mcp.json")
    record = mgr._run_dir() / "example.json"
    record.write_text(json.dumps({"name": "example", "pid": 456789, "bridge_pid": 456788, "started": 1}))

    result = mgr.reap_orphans()

    assert terminated == []
    assert result["skipped"] == [456789]
    assert record.exists()


def test_reap_leaves_a_real_child_alive_if_start_identity_is_denied(tmp_path, monkeypatch):
    import multiprocessing
    import time

    import psutil

    child = multiprocessing.Process(target=time.sleep, args=(30,))
    child.start()
    try:
        real_process = psutil.Process(child.pid)

        class DeniedProcess:
            def create_time(self):
                raise psutil.AccessDenied(child.pid)

            def terminate(self):
                real_process.terminate()

            def wait(self, timeout):
                return real_process.wait(timeout=timeout)

        fake = SimpleNamespace(
            Process=lambda pid: DeniedProcess(),
            NoSuchProcess=psutil.NoSuchProcess,
            pid_exists=lambda pid: False,
        )
        monkeypatch.setitem(sys.modules, "psutil", fake)
        mgr = McpClientManager(config_path=tmp_path / "mcp.json")
        record = mgr._run_dir() / "example.json"
        record.write_text(json.dumps({"name": "example", "pid": child.pid, "bridge_pid": child.pid + 1, "started": 1}))

        result = mgr.reap_orphans()

        assert child.is_alive()
        assert result["skipped"] == [child.pid]
        assert record.exists()
    finally:
        child.terminate()
        child.join(timeout=10)
        assert not child.is_alive()


def test_reap_reports_child_as_skipped_when_terminate_fails(tmp_path, monkeypatch):
    attempted = []

    class Process:
        def __init__(self, pid):
            self.pid = pid

        def create_time(self):
            return 1

        def terminate(self):
            attempted.append(self.pid)
            raise PermissionError("cannot signal child")

        def wait(self, timeout):
            raise AssertionError("wait must not follow a failed terminate")

        def kill(self):
            raise AssertionError("kill must not follow a failed terminate")

    fake = SimpleNamespace(
        Process=Process,
        NoSuchProcess=type("NoSuchProcess", (Exception,), {}),
        pid_exists=lambda pid: False,
    )
    monkeypatch.setitem(sys.modules, "psutil", fake)
    mgr = McpClientManager(config_path=tmp_path / "mcp.json")
    record = mgr._run_dir() / "example.json"
    record.write_text(json.dumps({"name": "example", "pid": 456789, "bridge_pid": 456788, "started": 1}))

    result = mgr.reap_orphans()

    assert attempted == [456789]
    assert result["reaped"] == []
    assert result["skipped"] == [456789]


@pytest.mark.parametrize("started", [None, 0, -1, "NaN", "Infinity", "invalid"])
def test_reap_preserves_marker_for_unverifiable_recorded_start(tmp_path, monkeypatch, started):
    terminated = []

    class Process:
        def __init__(self, pid):
            self.pid = pid

        def create_time(self):
            return 1

        def terminate(self):
            terminated.append(self.pid)

        def wait(self, timeout):
            return 0

    fake = SimpleNamespace(Process=Process, NoSuchProcess=type("NoSuchProcess", (Exception,), {}),
                           pid_exists=lambda pid: False)
    monkeypatch.setitem(sys.modules, "psutil", fake)
    mgr = McpClientManager(config_path=tmp_path / "mcp.json")
    record = mgr._run_dir() / "example.json"
    record.write_text(json.dumps({"name": "example", "pid": 456789, "bridge_pid": 456788, "started": started}))

    result = mgr.reap_orphans()

    assert terminated == []
    assert result["skipped"] == [456789]
    assert record.exists()


@pytest.mark.parametrize("case", [(1, 1, True), (1, 0, False), (1, float("nan"), False)])
def test_start_time_boundary_and_actual_identity(tmp_path, monkeypatch, case):
    recorded, actual, reap = case
    terminated = []

    class Process:
        def __init__(self, pid):
            self.pid = pid

        def create_time(self):
            return actual

        def terminate(self):
            terminated.append(self.pid)

        def wait(self, timeout):
            return 0

    fake = SimpleNamespace(Process=Process, NoSuchProcess=type("NoSuchProcess", (Exception,), {}),
                           pid_exists=lambda pid: False)
    monkeypatch.setitem(sys.modules, "psutil", fake)
    mgr = McpClientManager(config_path=tmp_path / "mcp.json")
    record = mgr._run_dir() / "example.json"
    record.write_text(json.dumps({"name": "example", "pid": 456789, "bridge_pid": 456788, "started": recorded}))

    result = mgr.reap_orphans()
    assert bool(terminated) == reap
    assert result["reaped" if reap else "skipped"] == [456789]
    assert record.exists() is not reap


@pytest.mark.parametrize("failure", ["owner", "child"])
def test_denied_record_does_not_block_later_valid_orphan(tmp_path, monkeypatch, failure):
    terminated = []

    class Denied(Exception):
        pass

    class Process:
        def __init__(self, pid):
            self.pid = pid

        def create_time(self):
            if self.pid == 111 and failure == "child":
                raise Denied()
            return 1

        def terminate(self):
            terminated.append(self.pid)

        def wait(self, timeout):
            return 0

    def owner_alive(pid):
        if pid == 100 and failure == "owner":
            raise Denied()
        return False

    fake = SimpleNamespace(Process=Process, NoSuchProcess=type("NoSuchProcess", (Exception,), {}),
                           pid_exists=owner_alive)
    monkeypatch.setitem(sys.modules, "psutil", fake)
    mgr = McpClientManager(config_path=tmp_path / "mcp.json")
    for name, pid, owner in [("a", 111, 100), ("b", 222, 200)]:
        (mgr._run_dir() / f"{name}.json").write_text(json.dumps(
            {"name": name, "pid": pid, "bridge_pid": owner, "started": 1}
        ))

    result = mgr.reap_orphans()
    assert result["skipped"] == [111]
    assert result["reaped"] == [222]
    assert terminated == [222]
    assert (mgr._run_dir() / "a.json").exists()
    assert not (mgr._run_dir() / "b.json").exists()
