"""The start marker of a process: what it is, when there is none, and what a task record does with it (#787)."""

from __future__ import annotations

import json
import os
import subprocess  # nosec B404 -- a real process is the thing under test
import sys
import types
from pathlib import Path

import pytest

from arena import process_identity
from arena.process_identity import NoMarker, same_process, start_marker
from arena.tasks import queue, runner

BOOT = "81b14356-d5fc-49df-aa2c-5675153ddc9b"
OTHER_BOOT = "0f0e0d0c-0b0a-4908-8706-050403020100"
PID = 4400
HAS_PROC = Path("/proc/sys/kernel/random/boot_id").exists()
POSIX = os.name == "posix"
needs_proc = pytest.mark.skipif(not HAS_PROC, reason="this platform has no /proc that names the boot")


def _alive(_pid):
    return True


class FakeProc:
    """A stand-in for /proc in a temporary directory."""

    def __init__(self, root: Path, monkeypatch):
        """Point the module at the directory, and answer its question about a free number from a list."""
        # A stand-in stands for the /proc of Linux and Android, whatever this machine runs: the module
        # reads it as a process table even where the platform itself has none (Windows), so the flag
        # travels with the directory the way the directory travels with ``_PROC``.
        self.root, self.free, self.asked = root, set(), []
        monkeypatch.setattr(process_identity, "_PROC", root)
        monkeypatch.setattr(process_identity, "_PROC_IS_PROCESS_TABLE", True)
        monkeypatch.setattr(process_identity, "_number_is_free", self._number_is_free)

    def _number_is_free(self, pid):
        self.asked.append(pid)
        return pid in self.free

    def boot(self, boot=BOOT):
        directory = self.root / "sys" / "kernel" / "random"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "boot_id").write_text(boot + "\n", encoding="ascii")

    def add(self, pid, tick="62506169", parent=1):
        (self.root / str(pid)).mkdir(exist_ok=True)
        filler = " ".join(["0"] * 17)
        # A process name may hold any bytes, a bracket and a space included.
        (self.root / str(pid) / "stat").write_bytes(f"{pid} (\u044f b) c) S {parent} {filler} {tick} 0\n".encode())


@pytest.fixture
def proc(tmp_path, monkeypatch):
    fake = FakeProc(tmp_path / "proc", monkeypatch)
    fake.boot()
    return fake


class FakePsutil(types.SimpleNamespace):
    """psutil as far as the marker uses it: one table of start times and of refusals."""

    def __init__(self, table):
        """Take what each process number answers: a start time, or the exception to raise."""

        class Error(Exception):
            pass

        class NoSuchProcess(Error):
            pass

        class AccessDenied(Error):
            pass

        super().__init__(Error=Error, NoSuchProcess=NoSuchProcess, AccessDenied=AccessDenied, table=table, asked=[])

    def Process(self, pid):  # noqa: N802 -- the name psutil has
        self.asked.append(pid)
        answer = self.table.get(pid, "NoSuchProcess")
        if isinstance(answer, str):
            raise getattr(self, answer)(pid)
        if isinstance(answer, BaseException):
            raise answer
        return types.SimpleNamespace(create_time=lambda: answer)


@pytest.fixture
def psutil_only(tmp_path, monkeypatch):
    """A system whose platform has no process table (Windows, macOS), with a psutil that answers from a table."""
    monkeypatch.setattr(process_identity, "_PROC_IS_PROCESS_TABLE", False)
    monkeypatch.setattr(process_identity, "_PROC", tmp_path / "no proc here")
    fake = FakePsutil({PID: 1797160025.19})
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: fake)
    return fake


def test_where_proc_names_the_boot_the_marker_is_the_boot_and_the_start_tick(proc):
    proc.add(PID, tick="62506169")
    assert start_marker(PID) == f"tick:{BOOT}:62506169"
    assert proc.asked == []


def test_process_one_is_a_process_like_any_other(proc):
    proc.add(1, tick="3")
    assert start_marker(1) == f"tick:{BOOT}:3"


def test_the_stat_line_gives_the_parent_and_the_start_tick_whatever_the_name_holds(proc):
    proc.add(PID, tick="62506169", parent=4397)
    assert process_identity.proc_stat(PID) == (4397, "62506169")
    assert process_identity.proc_stat(PID + 1) is None


def test_the_listing_of_proc_is_its_process_numbers_and_nothing_when_it_cannot_be_listed(proc, monkeypatch):
    proc.add(PID)
    proc.add(7)
    (proc.root / "self").mkdir()
    (proc.root / "4400x").mkdir()
    assert sorted(process_identity.proc_pids()) == [7, PID]
    monkeypatch.setattr(process_identity, "_PROC", proc.root / "no such directory")
    assert process_identity.proc_pids() is None


def test_psutil_is_not_asked_where_proc_names_the_boot(proc, monkeypatch):
    asked = []
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: asked.append(1))
    proc.add(PID)
    assert start_marker(PID).startswith("tick:")
    assert start_marker(PID + 1) is NoMarker.UNKNOWN
    assert not asked


def test_an_entry_that_is_not_there_is_a_process_that_is_gone_only_when_the_system_says_the_number_is_free(proc):
    proc.free.add(PID)
    assert start_marker(PID) is NoMarker.GONE
    assert proc.asked == [PID]


# Android, measured: /proc/1/stat is not there for an app, and a signal to process 1 is refused.
def test_an_entry_that_is_not_there_while_the_number_is_taken_is_a_process_that_cannot_be_inspected(proc):
    assert start_marker(PID) is NoMarker.UNKNOWN
    assert proc.asked == [PID]


def test_an_entry_that_cannot_be_read_is_a_process_that_cannot_be_inspected(proc):
    (proc.root / str(PID) / "stat").mkdir(parents=True)
    proc.free.add(PID)
    assert start_marker(PID) is NoMarker.UNKNOWN
    assert proc.asked == []


@pytest.mark.parametrize(
    "line",
    ["", "4400 (name", "4400 (name) S 1", "4400 (name) S 1 " + "0 " * 17 + "soon 0"],
    ids=["empty", "no bracket", "too short", "tick is not a number"],
)
def test_a_stat_line_that_does_not_hold_a_start_tick_gives_no_marker(proc, line):
    (proc.root / str(PID)).mkdir()
    (proc.root / str(PID) / "stat").write_text(line, encoding="ascii")
    assert start_marker(PID) is NoMarker.UNKNOWN
    assert process_identity.proc_stat(PID) is None


@pytest.mark.parametrize("pid", [0, -1, -4400, True, "4400", 4400.0, None])
def test_what_is_not_a_process_number_is_not_looked_up(proc, pid, monkeypatch):
    monkeypatch.setattr(process_identity, "_boot_id", lambda: pytest.fail("the boot was read"))
    proc.add(PID)
    assert start_marker(pid) is NoMarker.UNKNOWN
    assert same_process(f"tick:{BOOT}:62506169", pid) is None
    assert proc.asked == []


def test_where_proc_does_not_name_the_boot_the_marker_is_the_start_time_psutil_gives(psutil_only):
    assert start_marker(PID) == "created:1797160025.19"
    assert psutil_only.asked == [PID]


@pytest.mark.parametrize("boot_file", ["", "\n", "\xff\xfe"], ids=["empty", "blank", "not ascii"])
def test_a_boot_file_that_names_nothing_is_no_boot(proc, boot_file):
    # A process table whose boot file says nothing: no boot, and no marker is taken from the wall clock.
    (proc.root / "sys" / "kernel" / "random" / "boot_id").write_bytes(boot_file.encode("latin-1"))
    proc.add(PID)
    assert start_marker(PID) is NoMarker.UNKNOWN


@pytest.mark.parametrize("boot_file", ["", "\n", "\xff\xfe"], ids=["empty", "blank", "not ascii"])
def test_a_boot_file_that_names_nothing_on_a_platform_without_a_table_is_never_read(
    psutil_only, boot_file, monkeypatch, tmp_path
):
    # On Windows and macOS there is no boot file at all; psutil's start time is the marker there.
    (tmp_path / "no proc here").mkdir(exist_ok=True)
    assert start_marker(PID) == "created:1797160025.19"


def test_where_proc_is_a_process_table_but_names_no_boot_no_marker_is_taken_from_the_wall_clock(proc, monkeypatch):
    # Linux with an unreadable boot_id: psutil's start time there is the tick plus the boot time, and
    # the boot time moves with the clock, so a clock set would make the live owner look another (cubic, #823).
    asked = []
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: asked.append(1))
    (proc.root / "sys" / "kernel" / "random" / "boot_id").unlink()
    proc.add(PID)
    assert start_marker(PID) is NoMarker.UNKNOWN
    assert process_identity.own_start_marker() is None
    assert not asked


def test_a_boot_file_that_reads_differently_each_time_is_no_boot(proc, monkeypatch):
    asked = []
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: asked.append(1))
    proc.add(PID)
    names = iter([BOOT, OTHER_BOOT])
    monkeypatch.setattr(process_identity, "_read_boot_id", lambda: next(names))
    assert start_marker(PID) is NoMarker.UNKNOWN
    assert next(names, None) is None
    assert not asked


@pytest.mark.parametrize(
    ("answer", "expected"),
    [("NoSuchProcess", NoMarker.GONE), ("AccessDenied", NoMarker.UNKNOWN), ("Error", NoMarker.UNKNOWN)],
)
def test_what_psutil_refuses_is_gone_only_when_it_says_no_such_process(psutil_only, answer, expected):
    psutil_only.table[PID] = answer
    assert start_marker(PID) is expected


@pytest.mark.parametrize(
    "answer",
    [OSError(1, "refused below psutil"), RuntimeError("anything"), None, [1.0], b"soon"],
    ids=["OSError", "RuntimeError", "None", "list", "bytes"],
)
def test_whatever_else_psutil_raises_or_answers_leaves_the_question_open(psutil_only, answer):
    psutil_only.table[PID] = answer
    assert start_marker(PID) is NoMarker.UNKNOWN
    assert process_identity.own_start_marker() is None or PID != os.getpid()


def test_a_psutil_that_has_no_name_for_a_missing_process_leaves_the_question_open(psutil_only):
    del psutil_only.NoSuchProcess
    psutil_only.table[PID] = "AccessDenied"
    assert start_marker(PID) is NoMarker.UNKNOWN
    assert same_process("created:1797160025.19", PID) is None


def test_a_process_that_ends_the_interpreter_is_not_swallowed(psutil_only):
    psutil_only.table[PID] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        start_marker(PID)


def test_without_proc_and_without_psutil_there_is_no_marker(psutil_only, monkeypatch):
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: None)
    assert start_marker(PID) is NoMarker.UNKNOWN
    assert process_identity.own_start_marker() is None


class _Finder:
    """An import hook that answers ``import psutil`` with a module that is missing."""

    def __init__(self, missing):
        """Take the name of the module that the failing import reports as missing."""
        self.missing = missing

    def find_spec(self, name, path=None, target=None):
        if name == "psutil":
            raise ModuleNotFoundError(f"No module named {self.missing!r}", name=self.missing)


@pytest.fixture
def psutil_import_fails(monkeypatch):
    def fail(missing):
        monkeypatch.delitem(sys.modules, "psutil", raising=False)
        monkeypatch.setattr(sys, "meta_path", [_Finder(missing), *sys.meta_path])

    return fail


def test_a_psutil_that_is_not_installed_is_none(psutil_import_fails):
    psutil_import_fails("psutil")
    assert process_identity.psutil_or_none() is None


def test_a_psutil_that_is_installed_and_cannot_be_imported_is_an_error_and_not_a_missing_psutil(psutil_import_fails):
    psutil_import_fails("_psutil_linux")
    with pytest.raises(ModuleNotFoundError, match="_psutil_linux"):
        process_identity.psutil_or_none()


def test_the_number_is_asked_about_with_signal_zero_and_only_where_that_sends_nothing(monkeypatch):
    sent = []

    def kill(pid, sig):
        sent.append((pid, sig))
        raise ProcessLookupError

    monkeypatch.setattr(process_identity, "_signal", kill)
    monkeypatch.setattr(process_identity, "_SIGNAL_ZERO_ASKS", True)
    assert process_identity._number_is_free(PID) is True
    assert sent == [(PID, 0)]
    monkeypatch.setattr(process_identity, "_SIGNAL_ZERO_ASKS", False)
    assert process_identity._number_is_free(PID) is False
    assert sent == [(PID, 0)]


@pytest.mark.parametrize("answer", [None, PermissionError, OSError, OverflowError])
def test_a_number_is_free_only_when_the_system_says_no_such_process(monkeypatch, answer):
    def kill(_pid, _sig):
        if answer is not None:
            raise answer

    monkeypatch.setattr(process_identity, "_signal", kill)
    monkeypatch.setattr(process_identity, "_SIGNAL_ZERO_ASKS", True)
    assert process_identity._number_is_free(PID) is False


def test_signal_zero_asks_on_posix_and_nowhere_else():
    assert process_identity._SIGNAL_ZERO_ASKS is (os.name == "posix")


def test_the_same_marker_is_the_same_process_and_another_tick_or_another_boot_is_not(proc):
    proc.add(PID, tick="62506169")
    assert same_process(f"tick:{BOOT}:62506169", PID) is True
    assert same_process(f"tick:{BOOT}:62506170", PID) is False
    assert same_process(f"tick:{OTHER_BOOT}:62506169", PID) is False


def test_a_process_that_is_gone_is_not_the_same_and_one_that_cannot_be_inspected_is_not_told(proc):
    recorded = f"tick:{BOOT}:62506169"
    assert same_process(recorded, PID) is None
    proc.free.add(PID)
    assert same_process(recorded, PID) is False


@pytest.mark.parametrize(
    "recorded",
    [
        None,
        62506169,
        1797160025.19,
        ["tick", BOOT, "62506169"],
        "",
        "tick",
        f"tick:{BOOT}",
        f"tick:{BOOT}:",
        f"tick:{BOOT}:soon",
        f"tick:{BOOT}:62506169\n",
        f" tick:{BOOT}:62506169",
        "tick:boot:62506169",
        f"TICK:{BOOT}:62506169",
        "created:",
        "created:soon",
        "created:nan",
        "created:inf",
        "created:-1.0",
        "created:1e9",
        f"other:{BOOT}:62506169",
    ],
)
def test_what_is_not_a_marker_is_not_compared_and_no_process_is_looked_up(proc, recorded, monkeypatch):
    monkeypatch.setattr(process_identity, "start_marker", lambda pid: pytest.fail("the process was looked up"))
    assert same_process(recorded, PID) is None


def test_a_marker_of_one_kind_is_not_compared_with_a_process_that_has_the_other_kind(proc, psutil_only, monkeypatch):
    assert same_process(f"tick:{BOOT}:62506169", PID) is None
    # Back to a process table with a readable boot (the psutil fixture above said the platform has none),
    # so the live marker is a tick and the recorded value is asked of psutil by its own kind.
    monkeypatch.setattr(process_identity, "_PROC", proc.root)
    monkeypatch.setattr(process_identity, "_PROC_IS_PROCESS_TABLE", True)
    proc.add(PID)
    # A ``created`` record on a system that has the boot: the start time is asked for and compared,
    # so a number that passed to another process is still told from the owner.
    assert same_process("created:1797160025.19", PID) is True
    assert same_process("created:1.0", PID) is False
    # The edge of the tolerance, reached through the same comparison: exactly a hundredth apart is
    # another process, a hair below is the same one.
    psutil_only.table[PID] = 0.0
    assert same_process("created:0.01", PID) is False
    assert same_process("created:0.0099", PID) is True


@pytest.mark.parametrize("asked", ["proc_stat", "proc_pids", "start_marker"])
def test_on_a_system_whose_proc_is_not_a_process_table_nothing_is_read_from_it(monkeypatch, tmp_path, asked):
    # The system's /proc on a platform that has none (Windows): _PROC is that path, and it is not a table.
    monkeypatch.setattr(process_identity, "_PROC", tmp_path)
    monkeypatch.setattr(process_identity, "_SYSTEM_PROC", tmp_path)
    (tmp_path / "sys" / "kernel" / "random").mkdir(parents=True)
    # This directory does answer like a boot; the guard, not the answer, is what keeps it unread.
    (tmp_path / "sys" / "kernel" / "random" / "boot_id").write_text(BOOT + "\n", encoding="ascii")
    monkeypatch.setattr(process_identity, "_PROC_IS_PROCESS_TABLE", False)
    monkeypatch.setattr(process_identity, "_read_stat", lambda pid: (1, 7))
    if asked == "proc_stat":
        assert process_identity.proc_stat(PID) is None
    elif asked == "proc_pids":
        assert process_identity.proc_pids() is None
    else:
        assert process_identity._read_boot_id() == ""
        # With no boot named, the marker comes from psutil (macOS and Windows) and never from /proc.
        marker = process_identity.start_marker(PID)
        assert not (isinstance(marker, str) and marker.startswith("tick:"))


def test_the_stock_path_is_read_as_a_table_exactly_where_the_platform_has_one():
    # No monkeypatching: this is the default the module ships with on this platform. The answer is the
    # platform's, not the boot file's: Linux without a readable boot_id still has a process table.
    assert process_identity._PROC == process_identity._SYSTEM_PROC
    table = process_identity._PROC_IS_PROCESS_TABLE
    assert process_identity._reads_the_process_table() is table
    if not table:
        assert process_identity.proc_pids() is None
    elif Path("/proc").is_dir():
        assert isinstance(process_identity.proc_pids(), list)


@pytest.mark.parametrize(
    ("os_name", "platform", "expected"),
    [
        ("posix", "linux", True),
        ("posix", "android", True),
        ("nt", "win32", False),
        ("posix", "darwin", False),
        ("nt", "darwin", False),
    ],
)
def test_the_platform_decides_whether_proc_is_a_process_table(os_name, platform, expected):
    assert process_identity._the_platform_has_a_process_table(os_name, platform) is expected


def test_the_stock_proc_path_that_the_platform_has_no_table_for_is_not_read_as_one(monkeypatch, tmp_path):
    # On Windows Path("/proc") is a plain directory on the current drive; when _PROC is that stock path
    # and the platform has no table there, nothing is read from it.
    monkeypatch.setattr(process_identity, "_PROC_IS_PROCESS_TABLE", False)
    monkeypatch.setattr(process_identity, "_PROC", tmp_path)
    monkeypatch.setattr(process_identity, "_SYSTEM_PROC", tmp_path)
    assert process_identity._reads_the_process_table() is False
    assert process_identity.proc_stat(PID) is None
    assert process_identity.proc_pids() is None


def test_where_the_platform_has_no_proc_a_dir_given_by_a_test_is_still_read(monkeypatch, tmp_path):
    # The other side of the guard: on such a platform a directory the caller chose is read as given.
    monkeypatch.setattr(process_identity, "_PROC_IS_PROCESS_TABLE", False)
    monkeypatch.setattr(process_identity, "_PROC", tmp_path)
    monkeypatch.setattr(process_identity, "_SYSTEM_PROC", Path("/proc"))
    (tmp_path / "4242").mkdir()
    (tmp_path / "4242" / "stat").write_text("4242 (x) S 1 " + " ".join(["0"] * 17) + " 31 0\n", encoding="ascii")
    assert process_identity._reads_the_process_table() is True
    assert process_identity.proc_stat(4242) == (1, "31")


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [
        ("created:1797160025.19", True),
        ("created:1797160025.195", True),
        ("created:1797160025.185", True),
        ("created:1797160025.21", False),
        ("created:1797160025.17", False),
        ("created:1797160025", False),
        ("created:0", False),
    ],
)
def test_start_times_from_psutil_are_the_same_within_a_hundredth_of_a_second(psutil_only, recorded, expected):
    assert same_process(recorded, PID) is expected


def test_a_created_record_is_not_the_owner_when_psutil_says_the_process_is_gone(psutil_only):
    # GONE is the one answer that settles the question the other way: the number is free, nobody owns it.
    psutil_only.table[PID] = "NoSuchProcess"
    assert same_process("created:1797160025.19", PID) is False


def test_a_created_record_is_undecided_when_psutil_could_not_inspect_the_process(psutil_only):
    psutil_only.table[PID] = "AccessDenied"
    assert same_process("created:1797160025.19", PID) is None


def test_a_created_record_matches_a_psutil_start_time_of_the_same_second(psutil_only):
    # The recorded value and the live one come from the same clock; a drift below the tolerance is the same
    # process, and a difference above it is another one.
    psutil_only.table[PID] = 1797160025.19
    assert same_process("created:1797160025.19", PID) is True
    psutil_only.table[PID] = 1797160025.195
    assert same_process("created:1797160025.19", PID) is True
    psutil_only.table[PID] = 1797160025.25
    assert same_process("created:1797160025.19", PID) is False
    # Exactly the tolerance apart, as floats hold it: the edge is open, so these are two processes.
    psutil_only.table[PID] = 1.0
    assert same_process("created:1.01", PID) is False


def test_start_times_that_differ_by_exactly_a_hundredth_of_a_second_are_not_the_same(psutil_only):
    psutil_only.table[PID] = 0.01
    assert same_process("created:0.0", PID) is False
    assert same_process("created:0.01", PID) is True


@needs_proc
def test_on_a_real_proc_the_marker_of_this_process_is_what_proc_says_and_does_not_change():
    stat = Path(f"/proc/{os.getpid()}/stat").read_text(encoding="ascii", errors="replace")
    tick = stat.rsplit(")", 1)[1].split()[19]
    boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    assert start_marker(os.getpid()) == f"tick:{boot}:{tick}" == process_identity.own_start_marker()
    assert same_process(process_identity.own_start_marker(), os.getpid()) is True


def _child(code="import time; time.sleep(60)"):
    argv = [sys.executable, "-c", code]
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL)  # nosec B603 # nosemgrep: dangerous-subprocess-use-audit


def test_a_real_child_has_a_marker_of_its_own():
    child = _child()
    try:
        marker = start_marker(child.pid)
        if not isinstance(marker, str):
            # No marker can be taken on this machine (Linux with an unreadable boot_id): that is the
            # module's answer, and it is the same for every process.
            assert marker is NoMarker.UNKNOWN
            assert start_marker(os.getpid()) is NoMarker.UNKNOWN
            return
        assert marker == start_marker(child.pid)
        assert same_process(marker, child.pid) is True
        assert same_process(marker, os.getpid()) is False
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(not POSIX, reason="only POSIX is asked whether a number is free")
def test_a_reaped_child_is_gone_and_its_record_is_not_the_owner():
    # On POSIX the system answers whether the number is free (signal 0); on Windows it is not asked,
    # and psutil's answer for a number nobody holds is not a verdict either way (see the module).
    child = _child()
    marker = start_marker(child.pid)
    child.kill()
    child.wait()
    if not isinstance(marker, str):
        # Without a marker the question is open before and after the child ends (no boot_id to ask).
        assert start_marker(child.pid) is NoMarker.UNKNOWN
        return
    assert start_marker(child.pid) is NoMarker.GONE
    assert same_process(marker, child.pid) is False


@pytest.mark.skipif(os.name != "posix", reason="signal 0 asks on POSIX only")
def test_the_system_says_that_the_number_of_a_reaped_child_is_free_and_that_the_own_number_is_not():
    child = _child("pass")
    child.wait()
    assert process_identity._number_is_free(child.pid) is True
    assert process_identity._number_is_free(os.getpid()) is False


# psutil gives the start time on Linux as the tick plus the boot time, and the boot time follows the
# wall clock. Setting the clock is imitated here by moving what psutil reads as the boot time.
@pytest.fixture
def claimed_before_the_clock_was_set(monkeypatch):
    """The record of a task this process claimed, after which the wall clock was set two seconds on."""
    psutil = pytest.importorskip("psutil._pslinux")
    task: dict = {"cmd": "true"}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(runner, "write_private_json", lambda path, record: None)
        runner._prepare_task(task, Path("unused.json"))
    boot_time = psutil.boot_time
    monkeypatch.setattr(psutil, "boot_time", lambda: boot_time() + 2.0)
    return task


@needs_proc
def test_setting_the_wall_clock_does_not_take_a_task_from_its_live_owner(claimed_before_the_clock_was_set):
    assert claimed_before_the_clock_was_set["owner_start"] == process_identity.own_start_marker()
    assert queue._owner_is_alive(claimed_before_the_clock_was_set, os.getpid(), _alive) is True


@needs_proc
def test_the_start_time_that_releases_up_to_4_172_wrote_does_move_with_the_wall_clock(claimed_before_the_clock_was_set):
    written = claimed_before_the_clock_was_set["owner_created_at"]
    if written is None:
        pytest.skip("psutil does not give the start time here (Android): such a record is owned by number alone")
    assert queue._owner_is_alive({"owner_created_at": written}, os.getpid(), _alive) is False


def test_a_claimed_task_carries_the_marker_of_its_owner_and_the_field_older_releases_read(tmp_path):
    task: dict = {"cmd": "true", "cwd": str(tmp_path)}
    runner._prepare_task(task, tmp_path / "t1.json")
    written = json.loads((tmp_path / "t1.json").read_text(encoding="utf-8"))
    assert written["owner_start"] == process_identity.own_start_marker()
    assert "owner_created_at" in written
    assert written["owner_created_at"] == runner._owner_creation_time()


def test_a_task_is_taken_from_a_live_number_whose_marker_differs_and_left_with_one_whose_marker_matches(proc):
    proc.add(PID, tick="62506169")
    assert queue._owner_is_alive({"owner_start": f"tick:{BOOT}:62506169"}, PID, _alive) is True
    assert queue._owner_is_alive({"owner_start": f"tick:{BOOT}:999"}, PID, _alive) is False
    assert queue._owner_is_alive({"owner_start": f"tick:{OTHER_BOOT}:62506169"}, PID, _alive) is False


@pytest.mark.parametrize("recorded", ["not a marker", 7, f"tick:{BOOT}:", "", 0, False, [], {}])
def test_a_marker_that_cannot_be_compared_here_leaves_the_task_with_its_owner(proc, recorded, monkeypatch):
    proc.add(PID)
    # The start time written beside it would say that the owner is another process.
    monkeypatch.setattr(queue, "_owner_identity_matches", lambda *_: pytest.fail("the older start time was read"))
    task = {"owner_start": recorded, "owner_created_at": 1.0}
    assert queue._owner_is_alive(task, PID, _alive) is True


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [("created:1797160025.19", True), ("created:1797160025.185", True), ("created:1.0", False)],
)
def test_a_created_marker_is_compared_with_the_start_time_even_where_the_boot_is_readable(
    proc, monkeypatch, recorded, expected
):
    # The boot is readable here, so the marker of the live process is a tick; the record is a created value.
    # On a platform without a table the standalone psutil fixture covers the same comparison.
    fake = FakePsutil({PID: 1797160025.19})
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: fake)
    proc.add(PID)
    assert queue._owner_is_alive({"owner_start": recorded}, PID, _alive) is expected


def test_a_created_marker_of_a_process_that_is_gone_has_no_owner(proc, psutil_only, monkeypatch):
    fake = FakePsutil({})
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: fake)
    proc.add(PID)
    assert queue._owner_is_alive({"owner_start": "created:1797160025.19"}, PID, _alive) is False


def test_a_created_marker_that_psutil_cannot_answer_for_leaves_the_task_with_its_owner(proc, psutil_only, monkeypatch):
    fake = FakePsutil({PID: "AccessDenied"})
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: fake)
    proc.add(PID)
    assert queue._owner_is_alive({"owner_start": "created:1797160025.19"}, PID, _alive) is True


def test_a_process_that_ends_between_the_two_reads_is_not_the_same(monkeypatch):
    # The kind was taken with the boot readable; then psutil says the number is free. The two answers
    # disagree, and the record is not the owner of a number nobody holds.
    calls = []

    def current_then_gone(pid):
        calls.append(pid)
        return f"tick:{BOOT}:62506169" if len(calls) == 1 else NoMarker.GONE

    monkeypatch.setattr(process_identity, "start_marker", current_then_gone)
    assert same_process("tick:" + OTHER_BOOT + ":62506169", PID) is False


def test_a_created_record_of_a_process_that_ends_between_the_two_reads_is_not_the_same(monkeypatch):
    calls = []

    def tick_then_gone(pid):
        calls.append(pid)
        return f"tick:{BOOT}:62506169" if len(calls) == 1 else NoMarker.GONE

    monkeypatch.setattr(process_identity, "start_marker", tick_then_gone)
    monkeypatch.setattr(process_identity, "_created_marker", lambda pid: NoMarker.GONE)
    assert same_process("created:1797160025.19", PID) is False


@pytest.mark.parametrize("recorded", [f"created:{'9' * 400}", f"created:{float('inf')!r}", f"created:{float('nan')!r}"])
def test_a_start_time_that_is_not_finite_is_not_a_marker(recorded):
    assert same_process(recorded, PID) is None


def test_a_marker_of_a_process_that_cannot_be_inspected_leaves_the_task_with_its_owner(proc):
    assert queue._owner_is_alive({"owner_start": f"tick:{BOOT}:62506169"}, PID, _alive) is True


def test_a_number_that_is_not_alive_has_no_owner_whatever_the_marker_says(proc):
    proc.add(PID, tick="62506169")
    assert queue._owner_is_alive({"owner_start": f"tick:{BOOT}:62506169"}, PID, lambda pid: False) is False


def test_a_record_without_a_marker_is_read_as_before(proc, monkeypatch):
    monkeypatch.setattr(process_identity, "same_process", lambda recorded, pid: pytest.fail("the marker was read"))
    monkeypatch.setattr(queue, "same_process", lambda recorded, pid: pytest.fail("the marker was read"))
    assert queue._owner_is_alive({"owner_created_at": None}, PID, _alive) is True
    assert queue._owner_is_alive({}, PID, _alive) is True


def test_an_explicit_null_marker_keeps_a_live_owner_whatever_the_clock_did(monkeypatch):
    # This release writes owner_start: null where no marker could be taken; the start time beside it is
    # built from the clock, so it is not read for such a record (#823, CodeRabbit).
    monkeypatch.setattr(queue, "_owner_identity_matches", lambda *_: pytest.fail("the older start time was read"))
    assert queue._owner_is_alive({"owner_start": None, "owner_created_at": 1.0}, PID, _alive) is True


def _reclaim(tmp_path, record):
    running, failed = tmp_path / "running", tmp_path / "failed"
    running.mkdir()
    (running / "t1.json").write_text(json.dumps(record), encoding="utf-8")
    result = queue.reclaim_interrupted_tasks(running=running, failed=failed, now_fn=lambda: "now", alive=_alive)
    return result, running / "t1.json", failed / "t1.json"


def test_recovery_moves_a_task_whose_live_number_has_another_marker_to_failed(tmp_path, proc):
    proc.add(PID, tick="62506169")
    result, running, failed = _reclaim(tmp_path, {"id": "t1", "pid": PID, "owner_start": f"tick:{BOOT}:1"})
    assert result == {"ok": True, "reclaimed": ["t1"]}
    assert not running.exists()
    assert json.loads(failed.read_text(encoding="utf-8"))["reason"] == "interrupted"


def test_recovery_leaves_a_task_whose_live_number_has_the_recorded_marker(tmp_path, proc):
    proc.add(PID, tick="62506169")
    result, running, failed = _reclaim(tmp_path, {"id": "t1", "pid": PID, "owner_start": f"tick:{BOOT}:62506169"})
    assert result == {"ok": True, "reclaimed": []}
    assert running.exists()
    assert not failed.exists()
