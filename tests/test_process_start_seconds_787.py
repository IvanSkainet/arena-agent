"""The seconds of the epoch at which a process started, for records that hold nothing finer (#786, #787)."""

from __future__ import annotations

import os
import subprocess  # nosec B404 -- a real process is the thing under test
import sys
import time

import pytest

from arena import process_identity
from arena.process_identity import NoMarker, start_seconds
from tests.test_process_identity_787 import PID, FakeProc, FakePsutil

BOOTED_AT = 1_800_000_000.0
HAS_BOOT_CLOCK = hasattr(time, "CLOCK_BOOTTIME")
READS_PROC = process_identity._PROC_IS_PROCESS_TABLE


def _never(what):
    return lambda *args: pytest.fail(f"{what} was asked")


@pytest.fixture(name="table")
def _table(tmp_path, monkeypatch):
    """A /proc of Linux or Android, a boot that began at a known second, and a hundred ticks to the second."""
    monkeypatch.setattr(process_identity, "psutil_or_none", _never("psutil"))
    monkeypatch.setattr(process_identity, "_boot_seconds", lambda: BOOTED_AT)
    monkeypatch.setattr(process_identity, "_ticks_per_second", lambda: 100.0)
    (tmp_path / "proc").mkdir()
    return FakeProc(tmp_path / "proc", monkeypatch)


@pytest.fixture(name="psutil_only")
def _psutil_only(tmp_path, monkeypatch):
    """A platform without a process table (Windows, macOS): the start time psutil gives is the answer."""
    monkeypatch.setattr(process_identity, "_PROC_IS_PROCESS_TABLE", False)
    monkeypatch.setattr(process_identity, "_PROC", tmp_path / "no proc here")
    monkeypatch.setattr(process_identity, "_boot_seconds", _never("the boot clock"))
    monkeypatch.setattr(process_identity, "_ticks_per_second", _never("the tick rate"))
    fake = FakePsutil({PID: 1797160025.25})
    monkeypatch.setattr(process_identity, "psutil_or_none", lambda: fake)
    return fake


def test_where_proc_is_the_process_table_the_seconds_are_the_boot_plus_the_ticks(table):
    table.add(PID, tick="12300")
    table.add(PID + 1, tick="50")
    assert start_seconds(PID) == BOOTED_AT + 123.0
    assert start_seconds(PID + 1) == BOOTED_AT + 0.5
    assert isinstance(start_seconds(PID), float)


def test_the_tick_rate_of_the_system_is_used(table, monkeypatch):
    monkeypatch.setattr(process_identity, "_ticks_per_second", lambda: 250.0)
    table.add(PID, tick="1000")
    assert start_seconds(PID) == BOOTED_AT + 4.0


def test_a_number_nobody_holds_and_one_out_of_sight_have_no_seconds_and_no_clock_is_read(table, monkeypatch):
    monkeypatch.setattr(process_identity, "_boot_seconds", _never("the boot clock"))
    monkeypatch.setattr(process_identity, "_ticks_per_second", _never("the tick rate"))
    table.free.add(PID)
    assert start_seconds(PID) is NoMarker.GONE
    assert start_seconds(PID + 1) is NoMarker.UNKNOWN


@pytest.mark.parametrize("pid", [None, "4400", True, 0, -1, 44.0])
def test_what_is_not_a_process_number_has_no_seconds(table, pid):
    table.add(PID, tick="1")
    assert start_seconds(pid) is NoMarker.UNKNOWN


@pytest.mark.parametrize("error", [OSError("no clock"), ValueError("no such name"), AttributeError("no such clock")])
@pytest.mark.parametrize("clock", ["_boot_seconds", "_ticks_per_second"])
def test_a_clock_that_cannot_be_read_leaves_the_seconds_untold(table, monkeypatch, clock, error):
    def refuse():
        raise error

    monkeypatch.setattr(process_identity, clock, refuse)
    table.add(PID, tick="12300")
    assert start_seconds(PID) is NoMarker.UNKNOWN


def test_a_tick_rate_of_nought_leaves_the_seconds_untold(table, monkeypatch):
    monkeypatch.setattr(process_identity, "_ticks_per_second", lambda: 0.0)
    table.add(PID, tick="12300")
    assert start_seconds(PID) is NoMarker.UNKNOWN


def test_a_fault_of_the_program_is_not_swallowed(table, monkeypatch):
    def fault():
        raise KeyError("a fault")

    monkeypatch.setattr(process_identity, "_boot_seconds", fault)
    table.add(PID, tick="12300")
    with pytest.raises(KeyError):
        start_seconds(PID)


def test_without_a_process_table_the_seconds_are_the_start_time_psutil_gives(psutil_only):
    assert start_seconds(PID) == 1797160025.25
    psutil_only.table[PID] = psutil_only.NoSuchProcess()
    assert start_seconds(PID) is NoMarker.GONE


# --- the real system ----------------------------------------------------------------------------

def test_a_child_started_now_has_start_seconds_near_now():
    before = time.time()
    argv = [sys.executable, "-c", "import sys; sys.stdin.read()"]
    # nosemgrep: dangerous-subprocess-use-audit -- argv is this interpreter and a script written in the test
    with subprocess.Popen(argv, stdin=subprocess.PIPE) as child:  # nosec B603 -- argv is built in this test
        started = start_seconds(child.pid)
        child.stdin.close()
    assert isinstance(started, float), started
    assert before - 5 <= started <= time.time() + 5


def test_this_process_started_before_now_and_not_before_the_boot():
    started = start_seconds(os.getpid())
    assert isinstance(started, float), started
    assert started <= time.time() + 1
    if READS_PROC:
        assert started >= process_identity._boot_seconds() - 1


@pytest.mark.skipif(not HAS_BOOT_CLOCK, reason="the boot clock is a clock of Linux and Android")
def test_the_boot_began_before_now_by_the_time_the_boot_clock_shows():
    booted = process_identity._boot_seconds()
    now, up = time.time(), time.clock_gettime(time.CLOCK_BOOTTIME)
    assert up > 0
    assert abs(booted - (now - up)) < 5


@pytest.mark.skipif(not hasattr(os, "sysconf"), reason="Windows has no sysconf")
def test_the_tick_rate_is_the_one_the_system_names():
    rate = process_identity._ticks_per_second()
    assert isinstance(rate, float)
    assert rate == float(os.sysconf("SC_CLK_TCK"))
    assert rate > 0
