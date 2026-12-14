"""Which of two live processes started first: the number `start_order` gives for each (#787)."""

from __future__ import annotations

import math
import os
import subprocess  # nosec B404 -- a real process is the thing under test
import sys

import pytest

from arena import process_identity
from arena.process_identity import NoMarker, same_process, start_marker, start_order
from tests.test_process_identity_787 import PID, FakeProc, FakePsutil

POSIX = os.name == "posix"


@pytest.fixture(name="table")
def _table(tmp_path, monkeypatch):
    """A /proc that names no boot: the order of two processes is read without one."""
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: pytest.fail("psutil was asked"))
    (tmp_path / "proc").mkdir()
    return FakeProc(tmp_path / "proc", monkeypatch)


@pytest.fixture(name="psutil_only")
def _psutil_only(tmp_path, monkeypatch):
    """A platform without a process table (Windows, macOS): psutil answers from a table of its own."""
    monkeypatch.setattr(process_identity, "_PROC_IS_PROCESS_TABLE", False)
    monkeypatch.setattr(process_identity, "_PROC", tmp_path / "no proc here")
    monkeypatch.setattr(process_identity, "_read_stat", lambda pid: pytest.fail("/proc was read"))
    fake = FakePsutil({PID: 1797160025.19})
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: fake)
    return fake


def test_where_proc_is_the_process_table_the_order_is_the_start_tick_as_a_number(table):
    table.add(PID, tick="999")
    table.add(PID + 1, tick="1000")
    assert start_order(PID) == 999.0
    assert isinstance(start_order(PID), float)
    assert start_order(PID) < start_order(PID + 1)
    assert table.asked == []


def test_a_number_nobody_holds_is_gone_and_a_number_held_out_of_sight_is_not_told(table):
    table.free.add(PID)
    assert start_order(PID) is NoMarker.GONE
    assert start_order(PID + 1) is NoMarker.UNKNOWN
    assert table.asked == [PID, PID + 1]


def test_an_entry_that_cannot_be_read_or_holds_no_tick_is_not_told_and_the_number_is_not_asked_about(table):
    (table.root / str(PID) / "stat").mkdir(parents=True)
    (table.root / str(PID + 1)).mkdir()
    (table.root / str(PID + 1) / "stat").write_text(f"{PID + 1} (name) S 1 2 3\n", encoding="ascii")
    table.free.update({PID, PID + 1})
    assert start_order(PID) is NoMarker.UNKNOWN
    assert start_order(PID + 1) is NoMarker.UNKNOWN
    assert table.asked == []


@pytest.mark.parametrize("pid", [True, 0, -1, "4400", None, 4400.0])
def test_what_is_not_a_process_number_has_no_order_and_nothing_is_looked_up(table, pid, monkeypatch):
    monkeypatch.setattr(process_identity, "_read_stat", lambda pid: pytest.fail("/proc was read"))
    assert start_order(pid) is NoMarker.UNKNOWN
    assert table.asked == []


def test_without_a_process_table_the_order_is_the_start_time_psutil_gives(psutil_only):
    psutil_only.table[PID + 1] = 1797160030
    assert start_order(PID) == 1797160025.19
    assert start_order(PID + 1) == 1797160030.0
    assert isinstance(start_order(PID + 1), float)
    assert psutil_only.asked == [PID, PID + 1, PID + 1]


@pytest.mark.parametrize(("answer", "expected"), [
    ("NoSuchProcess", NoMarker.GONE),
    ("AccessDenied", NoMarker.UNKNOWN),
    (OSError(5, "refused"), NoMarker.UNKNOWN),
    (None, NoMarker.UNKNOWN),
], ids=["no such process", "access denied", "another error", "not a number"])
def test_without_a_process_table_only_psutils_no_such_process_says_the_number_is_free(psutil_only, answer, expected):
    psutil_only.table[PID] = answer
    assert start_order(PID) is expected


@pytest.mark.usefixtures("psutil_only")
def test_without_a_process_table_and_without_psutil_the_order_is_not_told(monkeypatch):
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: None)
    assert start_order(PID) is NoMarker.UNKNOWN


# NaN compares false with everything: as an order it would make every owner look like a number that
# was taken after the tunnel started, and as a marker it would make a live owner look gone.
@pytest.mark.parametrize("created", [math.nan, math.inf, -math.inf])
def test_a_start_time_that_is_not_a_finite_number_is_no_order_and_no_marker(psutil_only, created):
    psutil_only.table[PID] = created
    assert start_order(PID) is NoMarker.UNKNOWN
    assert start_marker(PID) is NoMarker.UNKNOWN
    assert same_process("created:1797160025.19", PID) is None


@pytest.mark.skipif(not POSIX, reason="the parent of the test run may be out of reach on Windows")
def test_this_process_started_no_earlier_than_its_parent_and_no_later_than_its_child():
    argv = [sys.executable, "-c", "import sys; sys.stdin.read()"]
    # nosemgrep: dangerous-subprocess-use-audit -- argv is this interpreter and a script written in the test
    with subprocess.Popen(argv, stdin=subprocess.PIPE) as child:  # nosec B603 -- argv is built in this test
        orders = [start_order(os.getppid()), start_order(os.getpid()), start_order(child.pid)]
        child.stdin.close()
    assert not any(isinstance(order, NoMarker) for order in orders), orders
    assert orders == sorted(orders)


def test_this_process_has_an_order_on_every_platform():
    assert not isinstance(start_order(os.getpid()), NoMarker)


@pytest.mark.skipif(not POSIX, reason="Windows keeps the entry of a child while its handle is open")
def test_a_child_that_ended_and_was_collected_is_gone():
    argv = [sys.executable, "-c", "pass"]
    # nosemgrep: dangerous-subprocess-use-audit -- argv is this interpreter and a script written in the test
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL) as child:  # nosec B603 -- argv is built in this test
        child.wait(timeout=30)
    assert start_order(child.pid) is NoMarker.GONE
