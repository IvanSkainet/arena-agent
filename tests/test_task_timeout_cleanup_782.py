"""A task that times out or is cancelled stays so, and its worker is killed, whatever the tree cleanup could do (#782)."""
from __future__ import annotations

import asyncio
import json
import sys
import types

import pytest

from arena import subagent_lifecycle
from arena.tasks import runner, worker_tree
from tests.test_worker_tree_782 import WORKER, Proc, Table, fake_psutil, leaves_first_worker_last


@pytest.fixture(name="proc")
def _proc(tmp_path, monkeypatch):
    return Proc(tmp_path, monkeypatch)


class _WorkerThatIgnoresItsLease:
    """An asyncio process handle whose process ends only when it is killed through the handle."""

    pid = WORKER

    def __init__(self, returncode=None):
        self.ended = asyncio.Event()
        self.kills = 0
        self.returncode = returncode
        self.stdin = types.SimpleNamespace(close=lambda: None)
        self.stdout = self.stderr = types.SimpleNamespace(read=self._until_ended)

    async def _until_ended(self):
        await self.ended.wait()
        return b""

    async def wait(self):
        await self.ended.wait()
        return -9

    def kill(self):
        if self.ended.is_set():
            raise ProcessLookupError
        self.kills += 1
        self.ended.set()


@pytest.fixture(name="no_grace")
def _no_grace(monkeypatch):
    monkeypatch.setattr(runner, "_REPORT_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(runner, "_LEASE_GRACE_SECONDS", 0.01)


async def _outcome(task, worker):
    """How a call of the runner on a worker ended; a call that does not end is reported, not waited for."""
    done, _pending = await asyncio.wait([task], timeout=20)
    if not done:
        task.cancel()
        return "hung", worker.kills
    error = task.exception() if not task.cancelled() else asyncio.CancelledError()
    return type(error).__name__, worker.kills


async def _timed_out_task():
    worker = _WorkerThatIgnoresItsLease()
    return await _outcome(asyncio.ensure_future(runner._task_process_output(worker, 0)), worker)


@pytest.mark.usefixtures("no_grace")
def test_a_timeout_stays_a_timeout_and_the_worker_is_killed_where_nothing_can_be_listed(proc, monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert asyncio.run(_timed_out_task()) == ("TimeoutError", 1)
    assert proc.killed == []


@pytest.mark.usefixtures("no_grace")
def test_a_timeout_stays_a_timeout_where_psutil_denies_the_enumeration(proc, monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil(Table(children_denied=True, created_denied=True)))
    proc.fill()
    assert asyncio.run(_timed_out_task()) == ("TimeoutError", 1)
    leaves_first_worker_last(proc.killed)


def test_killing_by_the_handle_a_worker_that_already_ended_is_not_an_error():
    async def scenario():
        worker = _WorkerThatIgnoresItsLease()
        worker.ended.set()
        runner._kill_by_handle(worker)
        return worker.kills

    assert asyncio.run(scenario()) == 0


@pytest.mark.usefixtures("no_grace")
def test_a_cancelled_task_is_cleaned_up_like_a_timed_out_one_and_stays_cancelled(proc, monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)

    async def scenario():
        worker = _WorkerThatIgnoresItsLease()
        task = asyncio.ensure_future(runner._task_process_output(worker, 3600))
        await asyncio.sleep(0)
        task.cancel()
        return await _outcome(task, worker)

    assert asyncio.run(scenario()) == ("CancelledError", 1)
    assert proc.killed == []


def _failing_identity(pid):
    raise RuntimeError(f"identity of {pid} failed")


def _failing_cleanup(pid, _identity=None):
    raise RuntimeError(f"cleanup of {pid} failed")


@pytest.mark.usefixtures("no_grace", "proc")
def test_the_worker_is_killed_by_its_handle_even_when_the_tree_cleanup_fails(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    monkeypatch.setattr(runner, "kill_worker_tree", _failing_cleanup)
    assert asyncio.run(_timed_out_task()) == ("RuntimeError", 1)


@pytest.mark.usefixtures("no_grace")
def test_the_cleanup_gets_the_identity_that_was_read_when_the_worker_started(proc, monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    proc.fill()
    asked = []
    monkeypatch.setattr(runner, "kill_worker_tree", lambda pid, identity: asked.append((pid, identity)))
    monkeypatch.setattr(runner, "_REPORT_GRACE_SECONDS", 0.2)

    async def scenario():
        worker = _WorkerThatIgnoresItsLease()
        task = asyncio.ensure_future(runner._task_process_output(worker, 0))
        await asyncio.sleep(0)
        proc.add(WORKER, 1, tick="9")  # Read after the start, this would be the identity of a stranger.
        return await _outcome(task, worker)

    assert asyncio.run(scenario()) == ("TimeoutError", 1)
    assert asked == [(WORKER, ("tick", "7"))]


def test_a_failing_identity_read_still_closes_the_lease_of_the_worker(monkeypatch):
    worker = _WorkerThatIgnoresItsLease()
    closed = []
    worker.stdin = types.SimpleNamespace(close=lambda: closed.append("lease"))
    monkeypatch.setattr(runner, "worker_identity", _failing_identity)
    with pytest.raises(RuntimeError, match=f"identity of {WORKER} failed"):
        asyncio.run(runner._task_process_output(worker, 0))
    assert closed == ["lease"]


def test_a_worker_that_was_reaped_is_not_looked_for_by_its_number(monkeypatch):
    asked = []
    monkeypatch.setattr(runner, "kill_worker_tree", lambda pid, identity: asked.append(pid))
    worker = _WorkerThatIgnoresItsLease(returncode=0)
    runner._stop_worker(worker, ("tick", "7"))
    assert (asked, worker.kills) == ([], 1)


class _SubagentWorker:
    """What subagent_lifecycle holds for its worker: a pid and a kill."""

    pid = WORKER

    def __init__(self, reaped=None):
        self.kills = 0
        self.reaped = reaped

    def poll(self):
        return self.reaped

    def kill(self):
        self.kills += 1


def test_the_subagent_worker_is_killed_by_its_handle_after_the_tree_cleanup(monkeypatch):
    asked = []
    monkeypatch.setattr(runner, "kill_worker_tree", lambda pid, identity: asked.append((pid, identity)))
    worker = _SubagentWorker()
    subagent_lifecycle._stop_unresponsive_worker(worker, ("tick", "7"))
    assert (asked, worker.kills) == ([(WORKER, ("tick", "7"))], 1)


def test_the_subagent_worker_is_killed_by_its_handle_even_when_the_tree_cleanup_fails(monkeypatch):
    monkeypatch.setattr(runner, "kill_worker_tree", _failing_cleanup)
    worker = _SubagentWorker()
    with pytest.raises(RuntimeError, match=f"cleanup of {WORKER} failed"):
        subagent_lifecycle._stop_unresponsive_worker(worker, ("tick", "7"))
    assert worker.kills == 1


def test_a_subagent_worker_that_was_reaped_is_not_looked_for_by_its_number(monkeypatch):
    asked = []
    monkeypatch.setattr(runner, "kill_worker_tree", lambda pid, identity: asked.append(pid))
    worker = _SubagentWorker(reaped=0)
    subagent_lifecycle._stop_unresponsive_worker(worker, ("tick", "7"))
    assert (asked, worker.kills) == ([], 1)


def _subagent_directory(directory):
    """A subagent directory whose command ends by itself in 5 s, so nothing of it outlives a test for long."""
    # Double quotes read the same in a POSIX shell and in cmd.exe; the path of the interpreter may hold a space.
    command = f'"{sys.executable}" -c "import time; time.sleep(5)"'
    meta = {"id": "w", "name": "w", "cmd": command, "cwd": str(directory), "timeout": 60, "max_out": 5}
    (directory / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return directory


def test_a_subagent_worker_is_identified_right_after_its_start_and_the_cleanup_gets_that_identity(tmp_path, monkeypatch):
    answers = iter([("tick", "read right after the start"), ("tick", "read later")])
    handed = []

    def cleanup(pid, identity):
        handed.append(identity)
        worker_tree.kill_worker_tree(pid, worker_tree.worker_identity(pid))  # The real worker, and what it started.

    monkeypatch.setattr(subagent_lifecycle, "worker_identity", lambda _pid: next(answers))
    monkeypatch.setattr(subagent_lifecycle, "_patience", lambda _meta: 0.3)
    monkeypatch.setattr(runner, "kill_worker_tree", cleanup)
    summary = subagent_lifecycle.run(_subagent_directory(tmp_path))
    assert (handed, summary["status"], summary["exit"]) == ([("tick", "read right after the start")], "timeout", 124)


def test_a_failing_identity_read_does_not_leave_the_subagent_worker_running(tmp_path, monkeypatch):
    monkeypatch.setattr(subagent_lifecycle, "worker_identity", _failing_identity)
    directory, workers = _subagent_directory(tmp_path), []
    with pytest.raises(RuntimeError, match="identity of [0-9]+ failed"):
        subagent_lifecycle.run(directory, workers)
    assert [worker.poll() is None for worker in workers] == [False]  # Registered, killed and reaped.
