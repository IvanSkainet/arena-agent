"""Stopping the stdio MCP servers left behind by a bridge that is gone (#786, #787)."""

from __future__ import annotations

import enum
import json
import logging
import math
import os
from pathlib import Path
from typing import Any

from arena import process_identity
from arena.process_identity import NoMarker

_log = logging.getLogger(__name__)
_SPAWN_WINDOW_SECONDS = 86400
_STOP_WAIT_SECONDS = 5
# No system gives a process a number above 32 bits; a larger one in a record is not a process number.
_MAX_PID = 0xFFFFFFFF

# What process_identity answers, named here so that a test can put a table in its place.
_start_order = process_identity.start_order
_start_seconds = process_identity.start_seconds
_start_marker = process_identity.start_marker
_same_process = process_identity.same_process
_own_start_marker = process_identity.own_start_marker
_psutil_or_none = process_identity.psutil_or_none


# What is found about one recorded server. ENDED: nobody holds its number. OWNED: the bridge that
# started it runs. ORPHAN: that bridge is gone and the number is still the server's; it becomes
# STOPPED, or UNTOLD when it could not be stopped. The reasons for UNTOLD and REUSED are below.
_Verdict = enum.Enum(
    "_Verdict",  # pragma: no mutate - this name only shows in repr()
    ["ENDED", "OWNED", "UNTOLD", "REUSED", "ORPHAN", "STOPPED"],
)


# The record of a server is of no use after these, and the file goes.
_RECORD_IS_SPENT = frozenset({_Verdict.ENDED, _Verdict.REUSED, _Verdict.STOPPED})
# These are reported as skipped, with the reason in the log: a process runs under the number and was
# not stopped.
_LEFT_RUNNING = {
    _Verdict.UNTOLD: "whose it is cannot be told",
    _Verdict.REUSED: "another process has the number",
}
# What the log has been told already. The pass runs every time a server is asked for, and a record
# that cannot be judged stays, so without this the same line would be written on every call.
_reported: set[tuple[object, object]] = set()


def identity_fields(pid: int) -> dict[str, str]:
    """What a pid file says of the server just started and of this bridge beyond their numbers."""
    fields: dict[str, str] = {}
    server = _start_marker(pid)
    if isinstance(server, str):
        fields["process_start"] = server
    owner = _own_start_marker()
    if owner is not None:
        fields["owner_start"] = owner
    return fields


def _is_pid(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return 0 < value <= _MAX_PID


def _names_both(record: Any) -> bool:
    if not isinstance(record, dict):
        return False
    return _is_pid(record.get("pid")) and _is_pid(record.get("bridge_pid"))


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _load(path: Path) -> Any:
    """What the file holds; None when it is gone or is not JSON. A file that cannot be read raises OSError."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def _read(path: Path) -> dict[str, Any] | None:
    """The record of a pid file. A file that names no server or no bridge is removed, and nothing is stopped."""
    record = _load(path)
    if _names_both(record):
        return record
    _remove(path)
    return None


def _records(paths: list[Path]) -> tuple[list[tuple[Path, dict[str, Any]]], list[str]]:
    """The records to judge, and the names of the files that are there and could not be read."""
    records: list[tuple[Path, dict[str, Any]]] = []
    unread: list[str] = []
    for path in paths:
        try:
            record = _read(path)
        except OSError as error:
            # The file may name a server that runs. It stays, for a pass that can read it.
            _report_unread(path.name, error)
            unread.append(path.name)
            continue
        if record is not None:
            records.append((path, record))
    return records, unread


def keep_earlier_record(path: Path) -> None:
    """Before a new record takes this name: a record that the reaper left moves to a file of its own."""
    # The pass that ran before the server was started removed every record that was spent. One that is
    # still here names a server that may run, and a later pass has to find it.
    try:
        record = _load(path)
    except OSError:
        return
    if not _names_both(record):
        return
    try:
        path.replace(path.with_name(f"{path.stem}.left-{int(record['pid'])}.json"))
    except OSError:
        pass


def _seconds(value: Any) -> float | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _owner_runs(record: dict[str, Any], server: float) -> bool | None:
    """Whether the bridge that started the server still runs; None when that cannot be told."""
    bridge = record["bridge_pid"]
    marker = record.get("owner_start")
    if isinstance(marker, str):
        return _same_process(marker, bridge)
    # A record of 4.172.0 or earlier names the bridge by its number only.
    if bridge == os.getpid():
        return True
    owner = _start_order(bridge)
    if owner is NoMarker.GONE:
        return False
    if isinstance(owner, enum.Enum):
        return None
    # A process that took the number after the server started did not start the server.
    return owner <= server


def _is_the_recorded_server(record: dict[str, Any]) -> bool | None:
    """Whether the number still belongs to the server that was recorded; None when that cannot be told."""
    marker = record.get("process_start")
    if isinstance(marker, str):
        return _same_process(marker, record["pid"])
    # A record of 4.172.0 or earlier holds the seconds at which it was written, and a day is the margin.
    started = _start_seconds(record["pid"])
    recorded = _seconds(record.get("started"))
    if isinstance(started, enum.Enum) or recorded is None:
        return None
    return abs(started - recorded) <= _SPAWN_WINDOW_SECONDS


def _verdict(record: dict[str, Any]) -> _Verdict:
    server = _start_order(record["pid"])
    if server is NoMarker.GONE:
        return _Verdict.ENDED
    if isinstance(server, enum.Enum):
        return _Verdict.UNTOLD
    owner = _owner_runs(record, server)
    if owner is not False:
        return _Verdict.OWNED if owner else _Verdict.UNTOLD
    recorded = _is_the_recorded_server(record)
    if recorded is None:
        return _Verdict.UNTOLD
    return _Verdict.ORPHAN if recorded else _Verdict.REUSED


def _kill(proc: Any, psutil: Any) -> _Verdict:
    """Kill the server and wait for its end; UNTOLD, and the record stays, when the end was not seen."""
    try:
        proc.kill()
        proc.wait(timeout=_STOP_WAIT_SECONDS)
    except psutil.NoSuchProcess:
        return _Verdict.STOPPED
    except (psutil.Error, OSError):
        return _Verdict.UNTOLD
    return _Verdict.STOPPED


def _end(proc: Any, psutil: Any) -> _Verdict:
    """Terminate the server, kill it when it does not end in time; UNTOLD when it could not be stopped."""
    try:
        proc.terminate()
    except psutil.NoSuchProcess:
        return _Verdict.ENDED
    except (psutil.Error, OSError):
        return _Verdict.UNTOLD
    try:
        proc.wait(timeout=_STOP_WAIT_SECONDS)
    except (psutil.Error, OSError):
        return _kill(proc, psutil)
    return _Verdict.STOPPED


def _stop(pid: int, record: dict[str, Any], psutil: Any) -> _Verdict:
    """Stop the orphan through a handle that was taken before the record was judged for the last time."""
    if psutil is None:
        return _Verdict.UNTOLD
    try:
        proc = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return _Verdict.ENDED
    except (psutil.Error, OSError):
        return _Verdict.UNTOLD
    # psutil remembers when the process of a handle started and refuses to signal through the handle
    # once the number has gone to another process. The record is judged again now that the handle is
    # held, so what is signalled is what was judged. Where psutil cannot read the start time (Android)
    # the handle is only the number, and the time between this verdict and the signal is not covered.
    verdict = _verdict(record)
    if verdict is not _Verdict.ORPHAN:
        return verdict
    return _end(proc, psutil)


def _report(pid: int, verdict: _Verdict) -> None:
    if (pid, verdict) in _reported:
        return
    _reported.add((pid, verdict))
    _log.info("MCP server pid %d is left alone: %s", pid, _LEFT_RUNNING[verdict])


def _report_unread(name: str, error: OSError) -> None:
    if (name, None) in _reported:
        return
    _reported.add((name, None))
    _log.info("MCP pid file %s is kept: it could not be read (%s)", name, type(error).__name__)


def _judge(path: Path, record: dict[str, Any], psutil: Any) -> tuple[int, _Verdict]:
    # The record is a file that anyone who can write the run directory may have written. _read kept it only
    # because both numbers are ints; int() says so here, before the number reaches a signal or a line of the log.
    pid = int(record["pid"])
    verdict = _verdict(record)
    if verdict is _Verdict.ORPHAN:
        verdict = _stop(pid, record, psutil)
    if verdict in _RECORD_IS_SPENT:
        _remove(path)
    if verdict in _LEFT_RUNNING:
        _report(pid, verdict)
    return pid, verdict


def reap(paths: list[Path]) -> dict[str, Any]:
    """Stop every recorded server whose bridge is gone; name the stopped ones and what was left unjudged."""
    psutil = _psutil_or_none()
    records, unread = _records(paths)
    judged = [_judge(path, record, psutil) for path, record in records]
    return {
        "ok": True,
        "reaped": [pid for pid, verdict in judged if verdict is _Verdict.STOPPED],
        "skipped": [pid for pid, verdict in judged if verdict in _LEFT_RUNNING],
        "unread": unread,
    }
