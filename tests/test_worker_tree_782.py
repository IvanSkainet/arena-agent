"""Last-resort task cleanup where psutil may not list a process tree, or is not installed (#782)."""

from __future__ import annotations

import contextlib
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

from arena import process_identity
from arena.tasks import worker_tree

# The bridge of these tests is the test process itself: a worker has an identity only as its child.
# The other numbers are above the largest pid Linux hands out (4194304), so none of them is a real process.
BRIDGE = os.getpid()
WORKER, SHELL, LEAF_A, LEAF_B, SIBLING, STRANGER, NOBODY = (5_000_000 + n for n in (100, 101, 102, 103, 200, 300, 999))
PARENTS = {BRIDGE: 1, WORKER: BRIDGE, SHELL: WORKER, LEAF_A: SHELL, LEAF_B: SHELL, SIBLING: BRIDGE, STRANGER: 1}
TREE = [WORKER, SHELL, LEAF_A, LEAF_B]
LOGGER = "arena.tasks.worker_tree"
HAS_PROC = Path("/proc/sys/kernel/random/boot_id").exists()  # what the /proc fallback reads (#787)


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
        """Take the parent links and what psutil refuses: children_denied, created_denied, kill_errors, wait_errors."""
        self.parents = dict(facts.get("parents", PARENTS))
        self.refused = {
            "children_denied": False,
            "created_denied": False,
            "kill_errors": {},
            "wait_errors": {},
            **facts,
        }
        self.created: dict[int, float] = {}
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
        if self.table.refused["children_denied"]:
            raise _AccessDenied(self.pid)
        return [_Process(self.table, pid) for pid in self.table.below(self.pid)]

    def ppid(self):
        return self.table.parents[self.pid]

    def create_time(self):
        if self.table.refused["created_denied"]:
            raise _AccessDenied(self.pid)
        return self.table.created.get(self.pid, 7.0)

    def kill(self):
        if self.pid in self.table.refused["kill_errors"]:
            raise self.table.refused["kill_errors"][self.pid](self.pid)
        self.table.killed.append(self.pid)

    def wait(self, timeout):
        self.table.waited[self.pid] = timeout
        if self.pid in self.table.refused["wait_errors"]:
            raise self.table.refused["wait_errors"][self.pid](self.pid)


class Proc:
    """A stand-in for /proc in a temporary directory, and a record of the signals sent by number."""

    def __init__(self, root, monkeypatch):
        """Point the cleanup at the directory, and record its signals instead of sending them."""
        self.root, self.killed, self.on_kill = root, [], {}
        monkeypatch.setattr(process_identity, "_PROC", root)
        # A stand-in stands for the /proc of Linux and Android wherever the test runs (Windows too).
        monkeypatch.setattr(process_identity, "_PROC_IS_PROCESS_TABLE", True)
        monkeypatch.setattr(worker_tree, "_send_kill", self._send_kill)

    def add(self, pid, parent, tick="7"):
        (self.root / str(pid)).mkdir(exist_ok=True)
        filler = " ".join(["0"] * 17)
        # A process name may hold any bytes, a bracket and a space included.
        (self.root / str(pid) / "stat").write_bytes(f"{pid} (\u044f b) c) S {parent} {filler} {tick} 0\n".encode())

    def fill(self, parents=None):
        for pid, parent in (PARENTS if parents is None else parents).items():
            self.add(pid, parent)
        return self

    def _send_kill(self, pid):
        self.killed.append(pid)
        self.on_kill.get(pid, lambda: None)()


def fake_psutil(table):
    """A module object that stands for psutil over the given table."""
    return types.SimpleNamespace(
        Error=_Error,
        NoSuchProcess=_NoSuchProcess,
        AccessDenied=_AccessDenied,
        TimeoutExpired=_TimeoutExpired,
        Process=table.process,
    )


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


def _clean_up(identity=None):
    """Run the cleanup as a caller does: with the identity that was read while the worker was its child."""
    worker_tree.kill_worker_tree(WORKER, identity or worker_tree.worker_identity(WORKER))


def leaves_first_worker_last(killed):
    assert sorted(killed) == TREE
    assert killed[-1] == WORKER
    assert killed.index(SHELL) > max(killed.index(LEAF_A), killed.index(LEAF_B))


def test_psutil_lists_the_tree_and_proc_is_not_asked(psutil_table, proc):
    table = psutil_table()
    proc.fill()
    _clean_up()
    leaves_first_worker_last(table.killed)
    assert sorted(table.waited) == [SHELL, LEAF_A, LEAF_B]
    assert proc.killed == []


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (_AccessDenied, [f"Task cleanup: pid {LEAF_A} was not killed (_AccessDenied)"]),
        (_NoSuchProcess, []),  # It ended since psutil listed it: there is nothing to report.
    ],
)
def test_a_process_psutil_did_not_kill_does_not_stop_the_rest(psutil_table, caplog, error, said):
    table = psutil_table(kill_errors={LEAF_A: error})
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _clean_up()
    assert sorted(table.killed) == [WORKER, SHELL, LEAF_B]
    assert [record.getMessage() for record in caplog.records] == said


def test_the_killed_descendants_share_one_bounded_wait(psutil_table, monkeypatch):
    table = psutil_table()
    readings = iter([100.0, 102.0, 104.0, 106.0])
    monkeypatch.setattr(worker_tree, "_now", lambda: next(readings))
    _clean_up()
    assert list(table.waited.items()) == [(SHELL, 3.0), (LEAF_A, 1.0), (LEAF_B, 0.0)]


def test_a_descendant_that_may_not_be_waited_for_does_not_cut_the_others_short(psutil_table, caplog):
    table = psutil_table(wait_errors={SHELL: _AccessDenied, LEAF_A: _TimeoutExpired})
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _clean_up()
    leaves_first_worker_last(table.killed)
    assert sorted(table.waited) == [SHELL, LEAF_A, LEAF_B]
    assert [record.getMessage() for record in caplog.records] == [
        f"Task cleanup: pid {SHELL} could not be waited for (_AccessDenied)"
    ]


def test_a_worker_psutil_does_not_know_is_not_looked_for_in_proc(psutil_table, proc):
    table = psutil_table(parents={BRIDGE: 1})
    proc.fill()
    _clean_up()
    assert table.killed == []
    assert table.waited == {}
    assert proc.killed == []


def test_denied_enumeration_falls_back_to_the_parent_links_in_proc(psutil_table, proc):
    table = psutil_table(children_denied=True)
    proc.fill()
    _clean_up()
    leaves_first_worker_last(proc.killed)
    assert table.killed == []


@pytest.mark.usefixtures("no_psutil")
def test_without_psutil_the_parent_links_in_proc_are_used(proc):
    proc.fill()
    _clean_up()
    leaves_first_worker_last(proc.killed)
    assert not {BRIDGE, SIBLING, STRANGER, 1, os.getpid()} & set(proc.killed)


@pytest.mark.usefixtures("no_psutil")
def test_a_number_that_now_belongs_to_another_process_is_not_signalled(proc):
    proc.fill()
    proc.on_kill[LEAF_B] = lambda: proc.add(LEAF_A, 1, tick="9")
    proc.on_kill[LEAF_A] = lambda: proc.add(LEAF_B, 1, tick="9")
    _clean_up()
    assert len(proc.killed) == 3
    assert len({LEAF_A, LEAF_B} & set(proc.killed)) == 1
    assert proc.killed[-2:] == [SHELL, WORKER]


@pytest.mark.usefixtures("no_psutil")
def test_a_process_that_ended_after_the_listing_is_not_signalled(proc):
    proc.fill()
    proc.on_kill[LEAF_B] = lambda: shutil.rmtree(proc.root / str(SHELL))
    proc.on_kill[LEAF_A] = proc.on_kill[LEAF_B]
    _clean_up()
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
    one, leaf_of_one, two, leaf_of_two = (WORKER + n for n in (10, 11, 20, 21))
    leaf_of = {one: leaf_of_one, two: leaf_of_two}
    proc.fill({BRIDGE: 1, WORKER: BRIDGE, one: WORKER, leaf_of_one: one, two: WORKER, leaf_of_two: two})
    reused = _replaced_when_read_again(proc, monkeypatch, {one: "9", two: "9"})
    _clean_up()
    kept = next(pid for pid in leaf_of if pid not in reused)
    assert len(reused) == 1
    assert proc.killed == [leaf_of[kept], kept, WORKER]


@pytest.mark.usefixtures("no_psutil")
def test_a_process_read_below_a_number_that_then_passed_to_a_child_of_the_worker_is_left_alone(proc, monkeypatch):
    # The listing read `orphan` below a stranger that had the number `child`. The stranger ended, the orphan
    # was handed to another parent, and a child of the worker got that number before the listing came to it.
    # The listing then shows worker, child, orphan, and the orphan is the same process as when it was read.
    child, orphan = WORKER + 10, WORKER + 11
    proc.fill({BRIDGE: 1, WORKER: BRIDGE, child: WORKER, orphan: child})
    handed_over = _replaced_when_read_again(proc, monkeypatch, {orphan: "7"})
    _clean_up()
    assert handed_over == [orphan]
    assert proc.killed == [child, WORKER]


def test_the_identity_is_the_creation_time_where_psutil_tells_it_and_the_start_tick_where_it_does_not(
    psutil_table, proc
):
    proc.fill()
    table = psutil_table()
    assert worker_tree.worker_identity(WORKER) == ("created", 7.0)
    assert worker_tree.worker_identity(SHELL) is None  # Not a child of this process.
    table.refused["created_denied"] = True
    assert worker_tree.worker_identity(WORKER) == ("tick", "7")
    assert worker_tree.worker_identity(SHELL) is None
    assert worker_tree.worker_identity(NOBODY) is None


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
        f"Task cleanup: worker pid {WORKER} has ended and the number is no longer its own; nothing was killed by number"
    ]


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
        _clean_up()
    leaves_first_worker_last(proc.killed)
    assert [record.getMessage() for record in caplog.records] == [
        f"Task cleanup: pid {LEAF_A} was not killed (PermissionError)"
    ]


@pytest.mark.usefixtures("no_psutil")
def test_where_nothing_can_list_the_tree_it_says_so_and_signals_nothing(proc, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _clean_up(("tick", "7"))
    assert proc.killed == []
    said = [record.getMessage() for record in caplog.records]
    assert said == [f"Task cleanup: what worker pid {WORKER} started cannot be listed here and was not killed"]


def test_a_worker_that_was_not_identified_when_it_started_is_not_looked_for_by_its_number(psutil_table, proc, caplog):
    table = psutil_table()
    proc.fill()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        worker_tree.kill_worker_tree(WORKER, None)
    assert (table.killed, proc.killed) == ([], [])
    said = [record.getMessage() for record in caplog.records]
    assert said == [
        f"Task cleanup: worker pid {WORKER} could not be identified when it started; nothing was killed by number"
    ]


@pytest.mark.usefixtures("no_psutil")
def test_a_worker_that_is_gone_from_proc_is_nobody_to_signal(proc, caplog):
    proc.fill({BRIDGE: 1, SHELL: WORKER})
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _clean_up(("tick", "7"))
    assert proc.killed == []
    assert caplog.records == []


@pytest.mark.usefixtures("no_psutil")
def test_parent_links_that_form_a_ring_end_and_unreadable_entries_are_skipped(proc, monkeypatch):
    # No real /proc shows a ring; the walk must still end on one. The worker of a ring is nobody's child here.
    monkeypatch.setattr(worker_tree, "worker_identity", lambda pid: ("tick", "7"))
    proc.fill({BRIDGE: 1, WORKER: SHELL, SHELL: WORKER, LEAF_A: SHELL})
    (proc.root / "self").mkdir()
    (proc.root / str(LEAF_B)).mkdir()
    (proc.root / str(LEAF_B) / "stat").write_text("not a stat line", encoding="ascii")
    (proc.root / str(STRANGER)).mkdir()
    (proc.root / str(STRANGER) / "stat").write_text(f"{STRANGER} (x) S {WORKER}", encoding="ascii")
    _clean_up()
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
    monkeypatch.setattr(process_identity, "_PROC", _Unlistable(proc.root))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _clean_up()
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
        worker_tree.worker_identity(WORKER)
    with pytest.raises(ModuleNotFoundError, match="_psutil_linux"):
        _clean_up(("tick", "7"))


@pytest.mark.skipif(not HAS_PROC, reason="this platform has no /proc/<pid>/stat")
def test_the_fields_read_from_a_real_stat_line_are_the_parent_and_the_start_tick():
    own = worker_tree._stat(os.getpid())
    parent = worker_tree._stat(os.getppid())
    assert own is not None
    assert parent is not None
    assert own[0] == os.getppid()
    assert int(own[1]) >= int(parent[1]) > 0
    assert worker_tree._stat(os.getpid()) == own


# The shell reports after it has started both children, so the listing cannot run ahead of them.
# Nothing in the tree ends on SIGTERM: an ignored signal stays ignored in the children.
WORKER_THAT_IGNORES_ITS_LEASE = """
import signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
keep = int(sys.argv[1])
subprocess.Popen("sleep 120 & sleep 121 & echo started $$; wait", shell=True, start_new_session=True, pass_fds=(keep,))
time.sleep(600)
"""


def _end_what_is_left(read_end, group):
    """Whatever the cleanup under test did, nothing of the tree outlives the test."""
    # No end-of-file yet: a process of the tree still holds the write end, so the group of the shell exists.
    if not group or select.select([read_end], [], [], 0)[0]:
        return
    with contextlib.suppress(ProcessLookupError):  # The last of the group ended since the pipe was looked at.
        os.killpg(group, signal.SIGKILL)
    select.select([read_end], [], [], 10)  # The signal is not instant: the tree is gone at end-of-file.


@pytest.mark.skipif(not HAS_PROC or shutil.which("sh") is None, reason="needs /proc and a POSIX shell")
@pytest.mark.usefixtures("no_psutil")
def test_a_real_tree_in_its_own_session_is_gone_after_the_cleanup_without_psutil():
    read_end, keep = os.pipe()
    argv = [sys.executable, "-c", WORKER_THAT_IGNORES_ITS_LEASE, str(keep)]
    group = 0
    try:
        with subprocess.Popen(argv, stdout=subprocess.PIPE, pass_fds=(keep,)) as worker:  # nosec B603 # nosemgrep: dangerous-subprocess-use-audit
            os.close(keep)
            try:
                assert worker.stdout is not None
                said, shell = worker.stdout.readline().split()
                group = int(shell)  # The shell leads its own session, so its number is the group of the tree.
                assert said == b"started"
                identity = worker_tree.worker_identity(worker.pid)
                assert identity is not None
                assert identity == worker_tree.worker_identity(worker.pid)
                worker_tree.kill_worker_tree(worker.pid, identity)
                assert worker.wait(timeout=30) == -signal.SIGKILL
                # Every process of the tree holds the write end: end-of-file means that none is left.
                assert select.select([read_end], [], [], 30)[0] == [read_end]
                assert os.read(read_end, 1) == b""
            finally:
                worker.kill()
                worker.wait()
                _end_what_is_left(read_end, group)
    finally:
        os.close(read_end)
