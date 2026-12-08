"""Last-resort task cleanup where psutil may not list a process tree, or is not installed (#782)."""
from __future__ import annotations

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

from arena.tasks import worker_tree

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


class _TimeoutExpired(_Error):
    """Stands for psutil.TimeoutExpired."""


class Table:
    """The process table as psutil shows it, and a record of what the cleanup did through psutil."""

    def __init__(self, **facts):
        """Take the parent links and what psutil refuses: children_denied, created_denied, unkillable, wait_errors."""
        self.parents = dict(facts.get("parents", PARENTS))
        self.created: dict[int, float] = {}
        self.created_denied = facts.get("created_denied", False)
        self.children_denied = facts.get("children_denied", False)
        self.unkillable = facts.get("unkillable", ())
        self.wait_errors = facts.get("wait_errors", {})
        self.killed: list[int] = []
        self.waited: dict[int, float] = {}

    def process(self, pid):
        if pid not in self.parents:
            raise _NoSuchProcess(pid)
        return _Process(self, pid)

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

    def create_time(self):
        if self.table.created_denied:
            raise _AccessDenied(self.pid)
        return self.table.created.get(self.pid, 7.0)

    def kill(self):
        if self.pid in self.table.unkillable:
            raise _AccessDenied(self.pid)
        self.table.killed.append(self.pid)

    def wait(self, timeout):
        self.table.waited[self.pid] = timeout
        if self.pid in self.table.wait_errors:
            raise self.table.wait_errors[self.pid](self.pid)


class Proc:
    """A stand-in for /proc in a temporary directory, and a record of the signals sent by number."""

    def __init__(self, root, monkeypatch):
        """Point the cleanup at the directory, and record its signals instead of sending them."""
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


def fake_psutil(table):
    """A module object that stands for psutil over the given table."""
    return types.SimpleNamespace(
        Error=_Error, NoSuchProcess=_NoSuchProcess, AccessDenied=_AccessDenied,
        TimeoutExpired=_TimeoutExpired, Process=table.process)


@pytest.fixture(name="psutil_table")
def _psutil_table(monkeypatch):
    def put(**facts):
        table = Table(**facts)
        monkeypatch.setitem(sys.modules, "psutil", fake_psutil(table))
        return table

    return put


@pytest.fixture(name="proc")
def _proc(tmp_path, monkeypatch):
    return Proc(tmp_path, monkeypatch)


@pytest.fixture(name="no_psutil")
def _no_psutil(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)


def leaves_first_worker_last(killed):
    assert sorted(killed) == TREE
    assert killed[-1] == WORKER
    assert killed.index(SHELL) > max(killed.index(LEAF_A), killed.index(LEAF_B))


def test_psutil_lists_the_tree_and_proc_is_not_asked(psutil_table, proc):
    table = psutil_table()
    proc.fill()
    worker_tree.kill_worker_tree(WORKER)
    leaves_first_worker_last(table.killed)
    assert sorted(table.waited) == [SHELL, LEAF_A, LEAF_B]
    assert proc.killed == []


def test_a_process_psutil_may_not_kill_does_not_stop_the_rest(psutil_table, caplog):
    table = psutil_table(unkillable=(LEAF_A,))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        worker_tree.kill_worker_tree(WORKER)
    assert sorted(table.killed) == [WORKER, SHELL, LEAF_B]
    assert [record.getMessage() for record in caplog.records] == [f"Task cleanup: pid {LEAF_A} was not killed (_AccessDenied)"]


def test_the_killed_descendants_share_one_bounded_wait(psutil_table, monkeypatch):
    table = psutil_table()
    readings = iter([100.0, 102.0, 104.0, 106.0])
    monkeypatch.setattr(worker_tree, "_now", lambda: next(readings))
    worker_tree.kill_worker_tree(WORKER)
    assert list(table.waited.items()) == [(SHELL, 3.0), (LEAF_A, 1.0), (LEAF_B, 0.0)]


def test_a_descendant_that_may_not_be_waited_for_does_not_cut_the_others_short(psutil_table, caplog):
    table = psutil_table(wait_errors={SHELL: _AccessDenied, LEAF_A: _TimeoutExpired})
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        worker_tree.kill_worker_tree(WORKER)
    leaves_first_worker_last(table.killed)
    assert sorted(table.waited) == [SHELL, LEAF_A, LEAF_B]
    assert [record.getMessage() for record in caplog.records] == [f"Task cleanup: pid {SHELL} could not be waited for (_AccessDenied)"]


def test_a_worker_psutil_does_not_know_is_not_looked_for_in_proc(psutil_table, proc):
    table = psutil_table(parents={BRIDGE: 1})
    proc.fill()
    worker_tree.kill_worker_tree(WORKER)
    assert table.killed == []
    assert table.waited == {}
    assert proc.killed == []


def test_denied_enumeration_falls_back_to_the_parent_links_in_proc(psutil_table, proc):
    table = psutil_table(children_denied=True)
    proc.fill()
    worker_tree.kill_worker_tree(WORKER)
    leaves_first_worker_last(proc.killed)
    assert table.killed == []


@pytest.mark.usefixtures("no_psutil")
def test_without_psutil_the_parent_links_in_proc_are_used(proc):
    proc.fill()
    worker_tree.kill_worker_tree(WORKER)
    leaves_first_worker_last(proc.killed)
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


def _replaced_when_read_again(proc, monkeypatch, replaced):
    """The listing reads every process once; the first of `replaced` to be read after that is then another entry."""
    read = worker_tree._stat
    reads: list[int] = []
    done: list[int] = []

    def stat(pid):
        reads.append(pid)
        read_again = reads.count(pid) == 2 and pid in replaced
        if read_again and not done:
            done.append(pid)
            proc.add(pid, 1, tick=replaced[pid])
        return read(pid)

    monkeypatch.setattr(worker_tree, "_stat", stat)
    return done


@pytest.mark.usefixtures("no_psutil")
def test_what_is_filed_under_a_number_reused_during_the_listing_is_left_alone(proc, monkeypatch):
    # Listed as the worker's child; by the time the tree is built the number belongs to a process that
    # started later, and what the listing filed under the number is that process's child.
    leaf_of = {110: 111, 120: 121}
    proc.fill({BRIDGE: 1, WORKER: BRIDGE, 110: WORKER, 111: 110, 120: WORKER, 121: 120})
    reused = _replaced_when_read_again(proc, monkeypatch, {110: "9", 120: "9"})
    worker_tree.kill_worker_tree(WORKER)
    kept = next(pid for pid in leaf_of if pid not in reused)
    assert len(reused) == 1
    assert proc.killed == [leaf_of[kept], kept, WORKER]


@pytest.mark.usefixtures("no_psutil")
def test_a_process_read_below_a_number_that_then_passed_to_a_child_of_the_worker_is_left_alone(proc, monkeypatch):
    # The listing read 111 below a stranger numbered 110. The stranger ended, 111 was handed to another
    # parent, and a child of the worker got the number 110 before the listing came to it. The listing
    # then shows worker, 110, 111, and 111 is the same process as when it was read.
    proc.fill({BRIDGE: 1, WORKER: BRIDGE, 110: WORKER, 111: 110})
    handed_over = _replaced_when_read_again(proc, monkeypatch, {111: "7"})
    worker_tree.kill_worker_tree(WORKER)
    assert handed_over == [111]
    assert proc.killed == [110, WORKER]


def test_the_identity_is_the_creation_time_where_psutil_tells_it_and_the_start_tick_where_it_does_not(psutil_table, proc):
    proc.fill()
    table = psutil_table()
    assert worker_tree.worker_identity(WORKER) == ("created", 7.0)
    table.created_denied = True
    assert worker_tree.worker_identity(WORKER) == ("tick", "7")
    assert worker_tree.worker_identity(999) is None


@pytest.mark.usefixtures("no_psutil")
def test_a_worker_number_that_passed_to_another_process_is_not_the_worker(proc, caplog):
    proc.fill()
    identity = worker_tree.worker_identity(WORKER)
    worker_tree.kill_worker_tree(WORKER, identity)
    leaves_first_worker_last(proc.killed)
    del proc.killed[:]
    proc.add(WORKER, 1, tick="9")  # The worker was reaped; the number, and what is filed under it, is a stranger's.
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        worker_tree.kill_worker_tree(WORKER, identity)
    assert proc.killed == []
    assert [record.getMessage() for record in caplog.records] == [
        f"Task cleanup: worker pid {WORKER} has ended and the number is no longer its own; nothing was killed by number"]


def test_psutil_is_not_asked_to_kill_under_a_worker_number_that_passed_to_another_process(psutil_table, proc):
    table = psutil_table()
    identity = worker_tree.worker_identity(WORKER)
    table.created[WORKER] = 9.0
    worker_tree.kill_worker_tree(WORKER, identity)
    assert (table.killed, table.waited, proc.killed) == ([], {}, [])
    table.created[WORKER] = 7.0
    worker_tree.kill_worker_tree(WORKER, identity)
    leaves_first_worker_last(table.killed)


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
    leaves_first_worker_last(proc.killed)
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
                identity = worker_tree.worker_identity(worker.pid)
                assert identity is not None and identity == worker_tree.worker_identity(worker.pid)
                worker_tree.kill_worker_tree(worker.pid, identity)
                assert worker.wait(timeout=30) == -signal.SIGKILL
                # Every process of the tree holds the write end: end-of-file means that none is left.
                assert select.select([read_end], [], [], 30)[0] == [read_end]
                assert os.read(read_end, 1) == b""
            finally:
                worker.kill()
    finally:
        os.close(read_end)
