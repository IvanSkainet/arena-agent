"""Whether a process number still belongs to the process that was recorded under it (#787)."""
from __future__ import annotations

import enum
import os
import re
from pathlib import Path
from typing import Any

_PROC = Path("/proc")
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
        import psutil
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
    try:
        return _read_stat(pid)
    except (OSError, IndexError, ValueError):
        return None


def proc_pids() -> list[int] | None:
    """The process numbers /proc lists; None when it cannot be listed."""
    try:
        names = os.listdir(_PROC)
    except OSError:
        return None
    return [int(name) for name in names if name.isdigit()]


def _read_boot_id() -> str:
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


# Android shows an app only its own processes: the entry of a live process of another app is not
# there, as if the number were free. So a missing entry is not taken for a missing process; the
# system is asked. Signal 0 asks and sends nothing, on POSIX only: on Windows it is a console event.
def _number_is_free(pid: int) -> bool:
    if not _SIGNAL_ZERO_ASKS:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        return False
    return False


def _tick_marker(pid: int, boot: str) -> str | NoMarker:
    try:
        tick = _read_stat(pid)[1]
    except (FileNotFoundError, ProcessLookupError):
        return NoMarker.GONE if _number_is_free(pid) else NoMarker.UNKNOWN
    except (OSError, IndexError, ValueError):
        return NoMarker.UNKNOWN
    return f"tick:{boot}:{tick}"


# Only psutil's own "no such process" says that the number is free. Anything else it raises, and a
# start time that is not a number, leave the question open: a caller that writes the marker into a
# record goes on without one, and a caller that compares keeps its safe answer.
def _created_marker(pid: int) -> str | NoMarker:
    psutil = psutil_or_none()
    if psutil is None:
        return NoMarker.UNKNOWN
    try:
        return f"created:{float(psutil.Process(pid).create_time())!r}"
    except Exception as error:  # pylint: disable=broad-exception-caught
        gone = getattr(psutil, "NoSuchProcess", None)
        return NoMarker.GONE if gone is not None and isinstance(error, gone) else NoMarker.UNKNOWN


def _is_process_number(pid: Any) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int):
        return False
    return pid > 0


# Where /proc names the boot (Linux, Android) the marker is the boot together with the start tick of
# the process: both are read as written, and neither moves when the wall clock is set. The start time
# psutil gives there is the tick plus the boot time, and the boot time moves with the clock; Android
# denies it altogether. Elsewhere (Windows, macOS) the marker is the start time psutil gives.
def start_marker(pid: Any) -> str | NoMarker:
    """What tells the process that has ``pid`` now from any other that had or will have the number."""
    if not _is_process_number(pid):
        return NoMarker.UNKNOWN
    boot = _boot_id()
    return _created_marker(pid) if boot is None else _tick_marker(pid, boot)


def own_start_marker() -> str | None:
    """The marker of this process, to be written into a record; None where it has none."""
    marker = start_marker(os.getpid())
    return marker if isinstance(marker, str) else None


def _well_formed(marker: Any) -> bool:
    if not isinstance(marker, str):
        return False
    return bool(_TICK_MARKER.fullmatch(marker) or _CREATED_MARKER.fullmatch(marker))


def _agree(recorded: str, current: str) -> bool | None:
    kind, _, value = recorded.partition(":")
    current_kind, _, current_value = current.partition(":")
    if kind != current_kind:
        return None  # Written with one source, read with the other: they cannot be compared.
    if kind == "created":
        return abs(float(value) - float(current_value)) < _CREATED_TOLERANCE_SECONDS
    return value == current_value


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
    return _agree(recorded, current)
