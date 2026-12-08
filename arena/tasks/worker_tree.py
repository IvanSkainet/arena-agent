"""Last-resort cleanup of a task worker and of the processes it started (#490, #782)."""
from __future__ import annotations

import logging
import os
import signal
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)
_PROC = Path("/proc")
_KILL = getattr(signal, "SIGKILL", signal.SIGTERM)
# How long the killed descendants get, together, to leave the process table, and the clock that measures it.
_GONE_WAIT_SECONDS = 5.0
_now = time.monotonic
# Fields of /proc/<pid>/stat counted after the closing bracket of the name: parent, start time in ticks.
_PARENT, _START = 1, 19


def psutil_or_none() -> Any:
    """Return psutil, or None where it is not installed: the Termux bootstrap installs it optionally."""
    try:
        import psutil
    except ModuleNotFoundError as exc:
        if exc.name != "psutil":
            raise
        return None
    return psutil


def _psutil_tree(psutil: Any, pid: int, identity: tuple[str, Any]) -> list | None:
    """The worker and its descendants as psutil lists them; None where it may not list them."""
    try:
        worker = psutil.Process(pid)
        if not _still_the_worker(pid, identity):
            return []
        return [worker, *worker.children(recursive=True)]
    except psutil.NoSuchProcess:
        return []
    except psutil.AccessDenied:
        # Android: children() compares start times, and the boot time they need is not readable.
        return None


def _kill_psutil_tree(psutil: Any, tree: list) -> None:
    for process in reversed(tree):
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
        except psutil.Error as exc:
            log.warning("Task cleanup: pid %s was not killed (%s)", process.pid, type(exc).__name__)
    _wait_until_gone(psutil, tree[1:])


def _wait_until_gone(psutil: Any, processes: list) -> None:
    """Give the killed descendants a bounded time to end; one that may not be waited for does not cut the others short."""
    deadline = _now() + _GONE_WAIT_SECONDS
    for process in processes:
        try:
            process.wait(timeout=max(0.0, deadline - _now()))
        except psutil.TimeoutExpired:
            pass
        except psutil.Error as exc:
            log.warning("Task cleanup: pid %s could not be waited for (%s)", process.pid, type(exc).__name__)


def _stat(pid: int) -> tuple[int, str] | None:
    """Parent and start tick of a process from /proc; None when the process or /proc is not there."""
    try:
        text = (_PROC / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
        fields = text.rsplit(")", 1)[1].split()
        return int(fields[_PARENT]), fields[_START]
    except (OSError, IndexError, ValueError):
        return None


def _start_tick(pid: int) -> str | None:
    stat = _stat(pid)
    return None if stat is None else stat[1]


# A worker that ended and was reaped no longer owns its number. The caller reads the identity right
# after it starts the worker and hands it back with the number when the tree has to be killed. Only a
# child of this process has one, so a stranger that got the number in between is not mistaken for it.
def worker_identity(pid: int) -> tuple[str, Any] | None:
    """What tells a worker this process started from a later process with its number; None where nothing can."""
    psutil = psutil_or_none()
    if psutil is not None:
        try:
            process = psutil.Process(pid)
            created = process.create_time()
            return ("created", created) if process.ppid() == os.getpid() else None
        except psutil.Error:
            pass  # Android denies the creation time; the start tick below says the same.
    stat = _stat(pid)
    if stat is None or stat[0] != os.getpid():
        return None
    return "tick", stat[1]


def _still_the_worker(pid: int, identity: tuple[str, Any]) -> bool:
    if worker_identity(pid) == identity:
        return True
    log.warning("Task cleanup: worker pid %s has ended and the number is no longer its own; nothing was killed by number", pid)
    return False


def _children_by_parent() -> dict[int, list[tuple[int, str]]] | None:
    """(pid, start tick) of every process /proc shows, under the pid of its parent; None when /proc cannot be listed."""
    try:
        names = os.listdir(_PROC)
    except OSError:
        return None
    by_parent: dict[int, list[tuple[int, str]]] = {}
    for name in names:
        # An entry that cannot be read is a process that ended since the listing, or one of another
        # user that /proc hides (hidepid): neither is below the worker.
        stat = _stat(int(name)) if name.isdigit() else None
        if stat is not None:
            by_parent.setdefault(stat[0], []).append((int(name), stat[1]))
    return by_parent


# The listing is not one instant. A number can pass to another process while it is read, and then what
# was filed under the number is not that process's own. So a listed child counts only if, read again,
# it is the same process and still names this parent: a process whose parent ended has been handed to
# another parent, and one that started since has another tick.
def _still_children(parent: int, listed: list[tuple[int, str]]) -> list[tuple[int, str]]:
    return [(pid, tick) for pid, tick in listed if _stat(pid) == (parent, tick)]


def _proc_tree(root: int, identity: tuple[str, Any]) -> list[tuple[int, str]] | None:
    """(pid, start tick) of the worker and its descendants, parents first; None where /proc cannot say."""
    by_parent = _children_by_parent() if _stat(os.getpid()) is not None else None
    if by_parent is None:
        return None
    own = _stat(root)
    if own is None or not _still_the_worker(root, identity):
        return []
    found = {root: own[1]}
    frontier = [root]
    while frontier:
        parent = frontier.pop()
        children = _still_children(parent, by_parent.pop(parent, []))
        found.update(children)
        frontier.extend(pid for pid, _tick in children)
    return list(found.items())


def _send_kill(pid: int) -> None:
    os.kill(pid, _KILL)


def _kill_proc_tree(tree: list[tuple[int, str]]) -> None:
    for pid, tick in reversed(tree):
        if _start_tick(pid) != tick:
            continue  # It ended, or the number already belongs to another process.
        try:
            _send_kill(pid)
        except ProcessLookupError:
            pass
        except OSError as exc:
            log.warning("Task cleanup: pid %s was not killed (%s)", pid, type(exc).__name__)


# psutil lists the tree where it is installed and allowed to. Where it is not (Android denies
# ``children()``; the Termux bootstrap may not have psutil at all) the parent links in /proc are read
# instead. Where neither can list the tree, this says so and signals nothing: the caller holds the
# worker's handle and kills the worker through it. A process that may not be signalled is logged and
# does not raise, so a timeout stays a timeout. ``identity`` is what ``worker_identity`` answered when
# the worker was started; without it the number alone does not say whose process it is.
def kill_worker_tree(pid: int, identity: tuple[str, Any] | None) -> None:
    """Kill a worker that did not honor its lease EOF, and the processes it started."""
    if identity is None:
        log.warning("Task cleanup: worker pid %s could not be identified when it started; nothing was killed by number", pid)
        return
    psutil = psutil_or_none()
    listed = _psutil_tree(psutil, pid, identity) if psutil is not None else None
    if listed is not None:
        _kill_psutil_tree(psutil, listed)
        return
    tree = _proc_tree(pid, identity)
    if tree is None:
        log.warning("Task cleanup: what worker pid %s started cannot be listed here and was not killed", pid)
        return
    _kill_proc_tree(tree)
