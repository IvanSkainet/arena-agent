"""Last-resort cleanup of a task worker and of the processes it started (#490, #782)."""
from __future__ import annotations

import logging
import os
import signal
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)
_PROC = Path("/proc")
_KILL = getattr(signal, "SIGKILL", signal.SIGTERM)
# Fields of /proc/<pid>/stat counted after the closing bracket of the name: parent, start time in ticks.
_PARENT, _START = 1, 19


def psutil_or_none() -> Any:
    """psutil where it is installed: the supported Termux bootstrap installs it optionally."""
    try:
        import psutil
    except ModuleNotFoundError as exc:
        if exc.name != "psutil":
            raise
        return None
    return psutil


def _psutil_tree(psutil: Any, pid: int) -> list | None:
    """The worker and its descendants as psutil lists them; None where it may not list them."""
    try:
        worker = psutil.Process(pid)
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
    psutil.wait_procs(tree[1:], timeout=5)


def _stat(pid: int) -> tuple[int, str] | None:
    """Parent and start tick of a process from /proc; None when the process or /proc is not there."""
    try:
        text = (_PROC / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
        fields = text.rsplit(")", 1)[1].split()
        return int(fields[_PARENT]), fields[_START]
    except (OSError, IndexError, ValueError):
        return None


def _children_by_parent() -> dict[int, list[tuple[int, str]]]:
    """(pid, start tick) of every process /proc shows, under the pid of its parent."""
    by_parent: dict[int, list[tuple[int, str]]] = {}
    for name in os.listdir(_PROC):
        stat = _stat(int(name)) if name.isdigit() else None
        if stat is not None:
            by_parent.setdefault(stat[0], []).append((int(name), stat[1]))
    return by_parent


def _proc_tree(root: int) -> list[tuple[int, str]] | None:
    """(pid, start tick) of the worker and its descendants, parents first; None where /proc cannot say."""
    if _stat(os.getpid()) is None:
        return None
    own = _stat(root)
    if own is None:
        return []
    by_parent = _children_by_parent()
    found = {root: own[1]}
    frontier = [root]
    while frontier:
        children = by_parent.pop(frontier.pop(), [])
        found.update(children)
        frontier.extend(pid for pid, _tick in children)
    return list(found.items())


def _send_kill(pid: int) -> None:
    os.kill(pid, _KILL)


def _kill_proc_tree(tree: list[tuple[int, str]]) -> None:
    for pid, tick in reversed(tree):
        stat = _stat(pid)
        if stat is None or stat[1] != tick:
            continue  # It ended, or the number already belongs to another process.
        try:
            _send_kill(pid)
        except ProcessLookupError:
            pass
        except OSError as exc:
            log.warning("Task cleanup: pid %s was not killed (%s)", pid, type(exc).__name__)


def kill_worker_tree(pid: int) -> None:
    """Kill a worker that did not honor its lease EOF, and what it started.

    psutil lists the tree where it is installed and allowed to. Where it is not (Android denies
    ``children()``; the Termux bootstrap may not have psutil at all) the parent links in /proc are
    read instead. Where neither can list the tree, this says so and kills nothing: the caller holds
    the worker's handle and kills the worker through it. It does not raise for a process it may not
    signal, so a timeout stays a timeout.
    """
    psutil = psutil_or_none()
    listed = _psutil_tree(psutil, pid) if psutil is not None else None
    if listed is not None:
        _kill_psutil_tree(psutil, listed)
        return
    tree = _proc_tree(pid)
    if tree is None:
        log.warning("Task cleanup: what worker pid %s started cannot be listed here and was not killed", pid)
        return
    _kill_proc_tree(tree)
