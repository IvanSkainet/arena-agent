"""Last-resort task cleanup where psutil may not list a process tree, or is not installed (#782)."""
from __future__ import annotations

import asyncio
import logging
import os
import select
import shutil
import signal
import subprocess  # nosec B404 -- a real process tree is the thing under test
import sys
import types
from pathlib import Path

import pytest

from arena import subagent_lifecycle
from arena.tasks import runner, worker_tree

BRIDGE, WORKER, SHELL, LEAF_A, LEAF_B, SIBLING, STRANGER = 50, 100, 101, 102, 103, 200, 300
PARENTS = {BRIDGE: 1, WORKER: BRIDGE, SHELL: WORKER, LEAF_A: SHELL, LEAF_B: SHELL, SIBLING: BRIDGE, STRANGER: 1}
TREE = [WORKER, SHELL, LEAF_A, LEAF_B]
LOGGER = "arena.tasks.worker_tree"
HAS_PROC = Path("/proc/self/stat").exists()


class _Error(Exception):
    """Stands for psutil.Error."""


class _NoSuchProcess(_Error):
    """Stands for psutil.NoSuchProcess."""


class _AccessDenied(_Error):
    """Stands for psutil.AccessDenied."""


class _Table:
    """The process table as psutil shows it, and a record of what the cleanup did through psutil."""

    def __init__(self, **facts):
        self.parents = dict(facts.get("parents", PARENTS))
        self.children_denied = facts.get("children_denied", False)
        self.unkillable = facts.get("unkillable", ())
        self.wait_denied = facts.get("wait_denied", False)
        self.killed: list[int] = []
        self.waited: list[int] | None = None

    def process(self, pid):
        if pid not in self.parents:
            raise _NoSuchProcess(pid)
        return _Process(self, pid)

    def wait_procs(self, processes, timeout):
        assert timeout == 5
        self.waited = [process.pid for process in processes]
        if self.wait_denied:
            raise _AccessDenied(self.waited)

    def below(self, pid):
        direct = [child for child, parent in self.parents.items() if parent == pid]
        return direct + [found for child in direct for found in self.below(child)]


class _Process:
    def __init__(self, table, pid):
        self.table, self.pid = table, pid

    def children(self, recursive=False):
        assert recursive is True
        if self.table.children_denied:
            raise _AccessDenied(self.pid)
        return [_Process(self.table, pid) for pid in self.table.below(self.pid)]

    def kill(self):
        if self.pid in self.table.unkillable:
            raise _AccessDenied(self.pid)
        self.table.killed.append(self.pid)


class _Proc:
    """A stand-in for /proc in a temporary directory, and a record of the signals sent by number."""

    def __init__(self, root, monkeypatch):
        self.root, self.killed, self.on_kill = root, [], {}
        monkeypatch.setattr(worker_tree, "_PROC", root)
        monkeypatch.setattr(worker_tree, "_send_kill", self._send_kill)

    def add(self, pid, parent, tick="7"):
        (self.root / str(pid)).mkdir(exist_ok=True)
        filler = " ".join(["0"] * 17)
        # A process name may hold any bytes, a bracket and a space included.
        (self.root / str(pid) / "stat").write_bytes(f"{pid} (\u044f b) c) S {parent} {filler} {tick} 0\n".encode())

    def fill(self, parents=None):
        for pid, parent in (PARENTS if parents is None else parents).items():
            self.add(pid, parent)
        self.add(os.getpid(), BRIDGE)
        return self

    def _send_kill(self, pid):
        self.killed.append(pid)
        self.on_kill.get(pid, lambda: None)()


@pytest.fixture(name="psutil_table")
def _psutil_table(monkeypatch):
    def put(**facts):
        table = _Table(**facts)
        module = types.SimpleNamespace(
            Error=_Error, NoSuchProcess=_NoSuchProcess, AccessDenied=_AccessDenied,
            Process=table.process, wait_procs=table.wait_procs)
        monkeypatch.setitem(sys.modules, "psutil", module)
        return table

    return put


@pytest.fixture(name="proc")
def _proc(tmp_path, monkeypatch):
    return _Proc(tmp_path, monkeypatch)


@pytest.fixture(name="no_psutil")
def _no_psutil(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)


def _leaves_first_worker_last(killed):
    assert sorted(killed) == TREE
    assert killed[-1] == WORKER
    assert killed.index(SHELL) > max(killed.index(LEAF_A), killed.index(LEAF_B))


def test_psutil_lists_the_tree_and_proc_is_not_asked(psutil_table, proc):
    table = psutil_table()
    proc.fill()
    worker_tree.kill_worker_tree(WORKER)
    _leaves_first_worker_last(table.killed)
    assert table.waited is not None
    assert sorted(table.waited) == [SHELL, LEAF_A, LEAF_B]
    assert proc.killed == []


def test_a_process_psutil_may_not_kill_does_not_stop_the_rest(psutil_table, caplog):
    table = psutil_table(unkillable=(LEAF_A,))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        worker_tree.kill_worker_tree(WORKER)
    assert sorted(table.killed) == [WORKER, SHELL, LEAF_B]
    assert [record.getMessage() for record in caplog.records] == [f"Task cleanup: pid {LEAF_A} was not killed (_AccessDenied)"]


def test_a_wait_that_psutil_refuses_is_logged_after_the_kills(psutil_table, caplog):
    table = psutil_table(wait_denied=True)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        worker_tree.kill_worker_tree(WORKER)
    _leaves_first_worker_last(table.killed)
    assert [record.getMessage() for record in caplog.records] == ["Task cleanup: waiting for the killed processes failed (_AccessDenied)"]


def test_a_worker_psutil_does_not_know_is_not_looked_for_in_proc(psutil_table, proc):
    table = psutil_table(parents={BRIDGE: 1})
    proc.fill()
    worker_tree.kill_worker_tree(WORKER)
    assert table.killed == []
    assert table.waited == []
    assert proc.killed == []


def test_denied_enumeration_falls_back_to_the_parent_links_in_proc(psutil_table, proc):
    table = psutil_table(children_denied=True)
    proc.fill()
    worker_tree.kill_worker_tree(WORKER)
    _leaves_first_worker_last(proc.killed)
    assert table.killed == []


@pytest.mark.usefixtures("no_psutil")
def test_without_psutil_the_parent_links_in_proc_are_used(proc):
    proc.fill()
    worker_tree.kill_worker_tree(WORKER)
    _leaves_first_worker_last(proc.killed)
    assert not {BRIDGE, SIBLING, STRANGER, 1, os.getpid()} & set(proc.killed)


@pytest.mark.usefixtures("no_psutil")
def test_a_number_that_now_belongs_to_another_process_is_not_signalled(proc):
    proc.fill()
    proc.on_kill[LEAF_B] = lambda: proc.add(LEAF_A, 1, tick="9")
    proc.on_kill[LEAF_A] = lambda: proc.add(LEAF_B, 1, tick="9")
    worker_tree.kill_worker_tree(WORKER)
    assert len(proc.killed) == 3
    assert len({LEAF_A, LEAF_B} & set(proc.killed)) == 1
    assert proc.killed[-2:] == [SHELL, WORKER]


@pytest.mark.usefixtures("no_psutil")
def test_a_process_that_ended_after_the_listing_is_not_signalled(proc):
    proc.fill()
    proc.on_kill[LEAF_B] = lambda: shutil.rmtree(proc.root / str(SHELL))
    proc.on_kill[LEAF_A] = proc.on_kill[LEAF_B]
    worker_tree.kill_worker_tree(WORKER)
    assert sorted(proc.killed) == [WORKER, LEAF_A, LEAF_B]


@pytest.mark.usefixtures("no_psutil")
def test_what_is_filed_under_a_number_reused_during_the_listing_is_left_alone(proc, monkeypatch):
    leaf_of = {110: 111, 120: 121}
    proc.fill({BRIDGE: 1, WORKER: BRIDGE, 110: WORKER, 111: 110, 120: WORKER, 121: 120})
    read = worker_tree._stat
    reads: list[int] = []
    reused: list[int] = []

    def stat(pid):
        reads.append(pid)
        if pid in leaf_of and reads.count(pid) == 2 and not reused:
            # Listed as the worker's child; by the time its children are collected the number belongs
            # to a process that started later, and what is filed under it is that process's child.
            reused.append(pid)
            proc.add(pid, 1, tick="9")
        return read(pid)

    monkeypatch.setattr(worker_tree, "_stat", stat)
    worker_tree.kill_worker_tree(WORKER)
    kept = next(pid for pid in leaf_of if pid not in reused)
    assert len(reused) == 1
    assert proc.killed == [leaf_of[kept], kept, WORKER]


def _raiser(error):
    def call():
        raise error

    return call


@pytest.mark.usefixtures("no_psutil")
def test_a_refused_signal_is_logged_and_a_lost_race_is_not(proc, caplog):
    proc.fill()
    proc.on_kill[LEAF_A] = _raiser(PermissionError(1, "Operation not permitted"))
    proc.on_kill[LEAF_B] = _raiser(ProcessLookupError(3, "No such process"))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        worker_tree.kill_worker_tree(WORKER)
    _leaves_first_worker_last(proc.killed)
    assert [record.getMessage() for record in caplog.records] == [f"Task cleanup: pid {LEAF_A} was not killed (PermissionError)"]


@pytest.mark.usefixtures("no_psutil")
def test_where_nothing_can_list_the_tree_it_says_so_and_signals_nothing(proc, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert worker_tree.kill_worker_tree(WORKER) is None
    assert proc.killed == []
    said = [record.getMessage() for record in caplog.records]
    assert said == [f"Task cleanup: what worker pid {WORKER} started cannot be listed here and was not killed"]


@pytest.mark.usefixtures("no_psutil")
def test_a_worker_that_is_gone_from_proc_is_nobody_to_signal(proc, caplog):
    proc.fill({BRIDGE: 1, SHELL: WORKER})
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        worker_tree.kill_worker_tree(WORKER)
    assert proc.killed == []
    assert caplog.records == []


@pytest.mark.usefixtures("no_psutil")
def test_parent_links_that_form_a_ring_end_and_unreadable_entries_are_skipped(proc):
    proc.fill({WORKER: SHELL, SHELL: WORKER, LEAF_A: SHELL})
    (proc.root / "self").mkdir()
    (proc.root / str(LEAF_B)).mkdir()
    (proc.root / str(LEAF_B) / "stat").write_text("not a stat line", encoding="ascii")
    (proc.root / str(STRANGER)).mkdir()
    (proc.root / str(STRANGER) / "stat").write_text(f"{STRANGER} (x) S {WORKER}", encoding="ascii")
    worker_tree.kill_worker_tree(WORKER)
    assert sorted(proc.killed) == [WORKER, SHELL, LEAF_A]
    assert proc.killed[-1] == WORKER


class _Unlistable:
    """A /proc whose entries can be read and whose listing fails."""

    def __init__(self, root):
        self.root = root

    def __truediv__(self, name):
        return self.root / name

    def __fspath__(self):
        return str(self.root / "no such directory")


@pytest.mark.usefixtures("no_psutil")
def test_a_proc_that_cannot_be_listed_is_reported_and_nothing_is_signalled(proc, monkeypatch, caplog):
    proc.fill()
    monkeypatch.setattr(worker_tree, "_PROC", _Unlistable(proc.root))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        worker_tree.kill_worker_tree(WORKER)
    assert proc.killed == []
    said = [record.getMessage() for record in caplog.records]
    assert said == [f"Task cleanup: what worker pid {WORKER} started cannot be listed here and was not killed"]


def test_an_installation_of_psutil_that_is_broken_is_not_taken_for_an_absent_one(monkeypatch):
    class Broken:
        def find_spec(self, name, path=None, target=None):
            del path, target
            if name == "psutil":
                raise ModuleNotFoundError("No module named '_psutil_linux'", name="_psutil_linux")

    monkeypatch.delitem(sys.modules, "psutil", raising=False)
    monkeypatch.setattr(sys, "meta_path", [Broken(), *sys.meta_path])
    with pytest.raises(ModuleNotFoundError, match="_psutil_linux"):
        worker_tree.kill_worker_tree(WORKER)


@pytest.mark.skipif(not HAS_PROC, reason="this platform has no /proc/<pid>/stat")
def test_the_fields_read_from_a_real_stat_line_are_the_parent_and_the_start_tick():
    own = worker_tree._stat(os.getpid())
    parent = worker_tree._stat(os.getppid())
    assert own is not None and parent is not None
    assert own[0] == os.getppid()
    assert int(own[1]) >= int(parent[1]) > 0
    assert worker_tree._stat(os.getpid()) == own


# The shell reports after it has started both children, so the listing cannot run ahead of them.
# Nothing in the tree ends on SIGTERM: an ignored signal stays ignored in the children.
WORKER_THAT_IGNORES_ITS_LEASE = """
import signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
keep = int(sys.argv[1])
subprocess.Popen("sleep 120 & sleep 121 & echo started; wait", shell=True, start_new_session=True, pass_fds=(keep,))
time.sleep(600)
"""


@pytest.mark.skipif(not HAS_PROC or shutil.which("sh") is None, reason="needs /proc and a POSIX shell")
@pytest.mark.usefixtures("no_psutil")
def test_a_real_tree_in_its_own_session_is_gone_after_the_cleanup_without_psutil():
    read_end, keep = os.pipe()
    argv = [sys.executable, "-c", WORKER_THAT_IGNORES_ITS_LEASE, str(keep)]
    try:
        with subprocess.Popen(argv, stdout=subprocess.PIPE, pass_fds=(keep,)) as worker:  # nosec B603 # nosemgrep: dangerous-subprocess-use-audit
            os.close(keep)
            try:
                assert worker.stdout is not None
                assert worker.stdout.readline() == b"started\n"
                worker_tree.kill_worker_tree(worker.pid)
                assert worker.wait(timeout=30) == -signal.SIGKILL
                # Every process of the tree holds the write end: end-of-file means that none is left.
                assert select.select([read_end], [], [], 30)[0] == [read_end]
                assert os.read(read_end, 1) == b""
            finally:
                worker.kill()
    finally:
        os.close(read_end)


class _WorkerThatIgnoresItsLease:
    """An asyncio process handle whose process ends only when it is killed through the handle."""

    pid = WORKER

    def __init__(self):
        self.ended = asyncio.Event()
        self.kills = 0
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


async def _timed_out_task():
    worker = _WorkerThatIgnoresItsLease()
    try:
        await runner._task_process_output(worker, 0)
    except asyncio.TimeoutError:
        return "timeout", worker.kills
    return "returned", worker.kills


@pytest.mark.usefixtures("no_grace", "no_psutil")
def test_a_timeout_stays_a_timeout_and_the_worker_is_killed_where_nothing_can_be_listed(proc):
    assert asyncio.run(_timed_out_task()) == ("timeout", 1)
    assert proc.killed == []


@pytest.mark.usefixtures("no_grace")
def test_a_timeout_stays_a_timeout_where_psutil_denies_the_enumeration(psutil_table, proc):
    psutil_table(children_denied=True)
    proc.fill()
    assert asyncio.run(_timed_out_task()) == ("timeout", 1)
    _leaves_first_worker_last(proc.killed)


def test_killing_by_the_handle_a_worker_that_already_ended_is_not_an_error():
    async def scenario():
        worker = _WorkerThatIgnoresItsLease()
        worker.ended.set()
        runner._kill_by_handle(worker)
        return worker.kills

    assert asyncio.run(scenario()) == 0


@pytest.mark.usefixtures("no_grace", "no_psutil")
def test_a_cancelled_task_is_cleaned_up_like_a_timed_out_one_and_stays_cancelled(proc):
    async def scenario():
        worker = _WorkerThatIgnoresItsLease()
        task = asyncio.ensure_future(runner._task_process_output(worker, 3600))
        await asyncio.sleep(0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return "cancelled", worker.kills
        return "returned", worker.kills

    assert asyncio.run(scenario()) == ("cancelled", 1)
    assert proc.killed == []


def _failing_cleanup(pid):
    raise RuntimeError(f"cleanup of {pid} failed")


@pytest.mark.usefixtures("no_grace")
def test_the_worker_is_killed_by_its_handle_even_when_the_tree_cleanup_fails(monkeypatch):
    monkeypatch.setattr(runner, "kill_worker_tree", _failing_cleanup)

    async def scenario():
        worker = _WorkerThatIgnoresItsLease()
        with pytest.raises(RuntimeError, match=f"cleanup of {WORKER} failed"):
            await runner._task_process_output(worker, 0)
        return worker.kills

    assert asyncio.run(scenario()) == 1


class _SubagentWorker:
    """What subagent_lifecycle holds for its worker: a pid and a kill."""

    pid = WORKER

    def __init__(self):
        self.kills = 0

    def kill(self):
        self.kills += 1


def test_the_subagent_worker_is_killed_by_its_handle_after_the_tree_cleanup(monkeypatch):
    asked = []
    monkeypatch.setattr(runner, "kill_worker_tree", asked.append)
    worker = _SubagentWorker()
    subagent_lifecycle._stop_unresponsive_worker(worker)
    assert (asked, worker.kills) == ([WORKER], 1)


def test_the_subagent_worker_is_killed_by_its_handle_even_when_the_tree_cleanup_fails(monkeypatch):
    monkeypatch.setattr(runner, "kill_worker_tree", _failing_cleanup)
    worker = _SubagentWorker()
    with pytest.raises(RuntimeError, match=f"cleanup of {WORKER} failed"):
        subagent_lifecycle._stop_unresponsive_worker(worker)
    assert worker.kills == 1
