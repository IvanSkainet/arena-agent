"""Whether a process number still belongs to the process that was recorded under it (#787)."""

from __future__ import annotations

import enum
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

# /proc is the kernel's process table on Linux and Android only. On Windows Path("/proc") is a plain
# directory on the current drive, and its entries are not processes; on macOS there is no /proc at
# all. A caller that points ``_PROC`` at a directory of its own (a test) gets its directory read.
_SYSTEM_PROC = Path("/proc")
_PROC = _SYSTEM_PROC


def _the_platform_has_a_process_table(os_name: str, platform: str) -> bool:
    """Whether ``/proc`` on this platform is the kernel's process table: it is on Linux and Android only."""
    return os_name == "posix" and platform != "darwin"


_PROC_IS_PROCESS_TABLE = _the_platform_has_a_process_table(os.name, sys.platform)
# Fields of /proc/<pid>/stat counted after the closing bracket of the name: parent, start time in ticks.
_PARENT, _START = 1, 19
# Two start times that psutil computed for one process may differ in the last digits.
_CREATED_TOLERANCE_SECONDS = 0.01
_SIGNAL_ZERO_ASKS = os.name == "posix"
_TICK_MARKER = re.compile(r"tick:[0-9a-f-]{36}:[0-9]+")
_CREATED_MARKER = re.compile(r"created:[0-9]+(\.[0-9]+)?")


# Why a process number has no start marker here. GONE: no process has the number. UNKNOWN: a process
# may have it, and nothing here can tell which one.
NoMarker = enum.Enum(
    "NoMarker",  # pragma: no mutate - this name only shows in repr()
    ["GONE", "UNKNOWN"],
)


def psutil_or_none() -> Any:
    """Return psutil, or None where it is not installed: the Termux bootstrap installs it optionally."""
    try:
        # Optional on purpose: the Termux bootstrap may not install psutil.
        import psutil  # pylint: disable=import-outside-toplevel
    except ModuleNotFoundError as exc:
        if exc.name != "psutil":
            raise
        return None
    return psutil


def _read_stat(pid: int) -> tuple[int, str]:
    text = (_PROC / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
    fields = text.rsplit(")", 1)[1].split()
    if not fields[_START].isdigit():
        raise ValueError(fields[_START])
    return int(fields[_PARENT]), fields[_START]


def proc_stat(pid: int) -> tuple[int, str] | None:
    """Parent and start tick of a process from /proc; None when the process or /proc is not there."""
    if not _reads_the_process_table():
        return None
    try:
        return _read_stat(pid)
    except (OSError, IndexError, ValueError):
        return None


def proc_pids() -> list[int] | None:
    """The process numbers /proc lists; None when it cannot be listed."""
    if not _reads_the_process_table():
        return None
    try:
        names = os.listdir(_PROC)
    except OSError:
        return None
    return [int(name) for name in names if name.isdigit()]


def _read_boot_id() -> str:
    if not _PROC_IS_PROCESS_TABLE:
        return ""
    try:
        return (_PROC / "sys" / "kernel" / "random" / "boot_id").read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return ""


# The name is read twice. Beside ``boot_id`` Linux has ``uuid``, which is a new value at every read; a
# /proc that answered ``boot_id`` like that would make every process look like another one.
def _boot_id() -> str | None:
    """What the kernel calls this boot; None where /proc does not say (Windows, macOS)."""
    first = _read_boot_id()
    if first != _read_boot_id():
        return None
    return first or None


# The only system call this module makes about a process number, kept as a named seam: a test that
# wants to see the question patches ``_signal`` here and never the ``os`` module the process shares.
def _signal(pid: int, sig: int) -> None:
    os.kill(pid, sig)


# Android shows an app only its own processes: the entry of a live process of another app is not
# there, as if the number were free. So a missing entry is not taken for a missing process; the
# system is asked. Signal 0 asks and sends nothing, on POSIX only: on Windows it is a console event.
def _number_is_free(pid: int) -> bool:
    if not _SIGNAL_ZERO_ASKS:
        return False
    try:
        _signal(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        return False
    return False


def _reads_the_process_table() -> bool:
    """Whether ``_PROC`` may be read as a process table here: the system's on Linux and Android, any on a test."""
    return _PROC_IS_PROCESS_TABLE or _PROC != _SYSTEM_PROC


# Only psutil's own "no such process" says that the number is free. Anything else it raises, and a
# start time that is not a finite number, leave the question open: a caller that writes the marker
# into a record goes on without one, and a caller that compares keeps its safe answer.
def _created_time(pid: int) -> float | NoMarker:
    psutil = psutil_or_none()
    if psutil is None:
        return NoMarker.UNKNOWN
    try:
        created = float(psutil.Process(pid).create_time())
    except Exception as error:  # pylint: disable=broad-exception-caught
        return NoMarker.GONE if isinstance(error, _psutil_errors(psutil)) else NoMarker.UNKNOWN
    return created if math.isfinite(created) else NoMarker.UNKNOWN


def _created_marker(pid: int) -> str | NoMarker:
    created = _created_time(pid)
    return created if isinstance(created, enum.Enum) else f"created:{created!r}"


def _psutil_errors(psutil: Any) -> tuple[type[BaseException], ...]:
    """The errors that mean psutil found no such process; empty where this psutil names none."""
    gone = getattr(psutil, "NoSuchProcess", None)
    return (gone,) if isinstance(gone, type) and issubclass(gone, BaseException) else ()


def _is_process_number(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int):
        return False
    return pid > 0


def _start_tick(pid: int) -> str | NoMarker:
    try:
        return _read_stat(pid)[1]
    except (FileNotFoundError, ProcessLookupError):
        return NoMarker.GONE if _number_is_free(pid) else NoMarker.UNKNOWN
    except (OSError, IndexError, ValueError):
        return NoMarker.UNKNOWN


# Where /proc names the boot (Linux, Android) the marker is the boot together with the start tick of
# the process: both are read as written, and neither moves when the wall clock is set. The start time
# psutil gives there is the tick plus the boot time, and the boot time moves with the clock; Android
# denies it altogether. Elsewhere (Windows, macOS) the marker is the start time psutil gives.
def start_marker(pid: Any) -> str | NoMarker:
    """What tells the process that has ``pid`` now from any other that had or will have the number."""
    if not _is_process_number(pid):
        return NoMarker.UNKNOWN
    # _read_boot_id names a boot only where /proc is a process table, so a boot here means the ticks
    # below come from one too.
    boot = _boot_id()
    if boot is None:
        # Where /proc is this system's process table but names no boot, the start time psutil gives is
        # built from the wall clock, and a clock set asks whether another process holds the number
        # (cubic, P2 on #823). Nothing is taken from it then: the caller keeps its safe answer.
        # Where there is no process table at all (Windows, macOS), psutil's start time is the marker.
        return NoMarker.UNKNOWN if _PROC_IS_PROCESS_TABLE else _created_marker(pid)
    tick = _start_tick(pid)
    return f"tick:{boot}:{tick}" if isinstance(tick, str) else tick


# For two processes that are both alive now: which of them started first. The start tick answers on
# Linux and Android, needs no boot (both ticks are read in this one), and Android does not refuse
# it for a process of the same app, while it refuses psutil's start time for every process, the
# caller's own included. Where there is no process table (Windows, macOS) psutil's start time is the
# number. A number from one call is compared only with a number from another call made here. It is
# a float on every platform; a tick count stays exact in one for longer than any system runs.
def start_order(pid: Any) -> float | NoMarker:
    """A number that is smaller for the process that started earlier; GONE or UNKNOWN when there is none."""
    if not _is_process_number(pid):
        return NoMarker.UNKNOWN
    if not _PROC_IS_PROCESS_TABLE:
        return _created_time(pid)
    tick = _start_tick(pid)
    return float(tick) if isinstance(tick, str) else tick


def _boot_seconds() -> float:
    """The seconds of the epoch at which this boot began, as the wall clock has them now."""
    return time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)


def _ticks_per_second() -> float:
    return float(os.sysconf("SC_CLK_TCK"))


# For a record that holds seconds of the epoch and no marker (4.172.0 and earlier). On Linux and
# Android the answer is built from the start tick and the wall clock, so a clock that was set moves
# it: it serves a comparison with a margin of hours, and nothing narrower.
def start_seconds(pid: Any) -> float | NoMarker:
    """The seconds of the epoch at which the process started, for a wide comparison only."""
    order = start_order(pid)
    if isinstance(order, enum.Enum) or not _PROC_IS_PROCESS_TABLE:
        return order
    try:
        return _boot_seconds() + order / _ticks_per_second()
    except (OSError, ValueError, AttributeError, ZeroDivisionError):
        return NoMarker.UNKNOWN


def own_start_marker() -> str | None:
    """The marker of this process, to be written into a record; None where it has none."""
    marker = start_marker(os.getpid())
    return marker if isinstance(marker, str) else None


def _well_formed(marker: Any) -> bool:
    if not isinstance(marker, str):
        return False
    if _TICK_MARKER.fullmatch(marker):
        return True
    if not _CREATED_MARKER.fullmatch(marker):
        return False
    # A value too large for a float reads as infinity, and compares equal to no start time at all:
    # such a record would make a live owner look gone. A record whose timestamp is not finite is
    # not a marker, and the caller keeps its safe answer.
    return math.isfinite(float(marker.partition(":")[2]))


def _agree(recorded: str, current: Any, pid: int) -> bool | None:
    kind, _, value = recorded.partition(":")
    current_kind, _, current_value = current.partition(":")
    if kind != current_kind:
        # Written with one source (the boot was not readable, or this is another system) and read
        # with the other. The recorded kind is asked again then; if this system cannot give that
        # kind either, the two cannot be compared.
        return _compare_as_recorded(kind, value, pid)
    if kind == "created":
        return abs(float(value) - float(current_value)) < _CREATED_TOLERANCE_SECONDS
    return value == current_value


def _compare_as_recorded(kind: str, value: str, pid: int) -> bool | None:
    if kind == "created":
        created = _created_marker(pid)
        if isinstance(created, str):
            return abs(float(value) - float(created.partition(":")[2])) < _CREATED_TOLERANCE_SECONDS
        return False if created is NoMarker.GONE else None
    return None  # A tick cannot be read without the boot it was taken at.


# False means the process is gone or the number belongs to another one. None is the answer for a
# marker that is not one, for a process that cannot be inspected, and for a marker of another kind
# than this system gives: the caller keeps its safe answer then.
def same_process(recorded: Any, pid: Any) -> bool | None:
    """Whether ``pid`` is still the process whose marker was recorded; None when that cannot be told here."""
    if not _well_formed(recorded):
        return None
    current = start_marker(pid)
    if current is NoMarker.GONE:
        return False
    if not isinstance(current, str):
        return None
    return _agree(recorded, current, pid)
