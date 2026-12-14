"""Task identity remains optional when Android denies psutil access (#771)."""
from __future__ import annotations

import asyncio
import json
import shlex
import sys
import types

import pytest

from arena.tasks import queue, runner
from tests.test_tasks_runner import _ctx


class AccessDenied(Exception):
    """A process identity is not readable."""


def _denied_psutil(monkeypatch):
    class Process:
        def __init__(self, pid=None):
            self.pid = pid

        def create_time(self):
            raise AccessDenied("process start time unavailable")

    monkeypatch.setitem(sys.modules, "psutil", types.SimpleNamespace(Process=Process, AccessDenied=AccessDenied, Error=AccessDenied))


def test_denied_identity_does_not_prevent_task_execution(tmp_path, monkeypatch):
    _denied_psutil(monkeypatch)
    runtime = runner.make_task_runner_runtime(_ctx(tmp_path))
    runtime.ensure_dirs()
    argv = [sys.executable, "-c", "print('task finished')"]
    command = f'"{sys.executable}" -c "print(\'task finished\')"' if sys.platform == "win32" else shlex.join(argv)
    task = tmp_path / "inbox" / "denied.json"
    task.write_text(json.dumps({"cmd": command, "cwd": str(tmp_path), "timeout": 10}), encoding="utf-8")
    assert asyncio.run(runtime.run_one(task)) is True
    result = json.loads((tmp_path / "done" / task.name).read_text(encoding="utf-8"))
    assert result["exit_code"] == 0
    assert result["owner_created_at"] is None
    assert result["stdout"].strip() == "task finished"
    assert not (tmp_path / "running" / task.name).exists()


def test_blocked_task_still_reaches_policy_when_identity_denied(tmp_path, monkeypatch):
    _denied_psutil(monkeypatch)
    runtime = runner.make_task_runner_runtime(_ctx(tmp_path, blocked_reason=lambda cmd: "denied by policy"))
    runtime.ensure_dirs()
    task = tmp_path / "inbox" / "blocked.json"
    task.write_text(json.dumps({"cmd": "never run", "cwd": str(tmp_path)}), encoding="utf-8")
    assert asyncio.run(runtime.run_one(task)) is True
    result = json.loads((tmp_path / "failed" / task.name).read_text(encoding="utf-8"))
    assert result["exit_code"] == -1
    assert "denied by policy" in result["stderr"]
    assert queue._owner_is_alive({"owner_created_at": None}, 123, lambda pid: True) is True


def test_unexpected_psutil_error_is_not_silently_hidden(monkeypatch):
    class Process:
        def create_time(self):
            raise RuntimeError("unexpected psutil error")

    monkeypatch.setitem(sys.modules, "psutil", types.SimpleNamespace(Process=Process, AccessDenied=AccessDenied))
    with pytest.raises(RuntimeError, match="unexpected psutil error"):
        runner._owner_creation_time()
