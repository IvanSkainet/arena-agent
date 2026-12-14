"""Identities of the real processes a test starts, so that its cleanup never signals a number another process took.

The start time psutil gives is refused on Android (#771), where a test that wrote it down failed before it
tested anything. ``arena.process_identity`` reads the start on every platform the bridge runs on.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from arena.process_identity import same_process

_ROOT = Path(__file__).resolve().parents[1]


def sleeping_pair_source(marker: Path) -> str:
    """Source of a script that starts a sleeping child, writes ``[[pid, mark], ...]`` of both, and sleeps."""
    return (
        "import json, os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(_ROOT)!r})\n"
        "from arena.process_identity import start_marker\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'])\n"
        "marks = [[pid, start_marker(pid)] for pid in (os.getpid(), child.pid)]\n"
        "marks = [[pid, mark if isinstance(mark, str) else None] for pid, mark in marks]\n"
        f"Path({str(marker)!r}).write_text(json.dumps(marks))\n"
        "time.sleep(60)\n")


def still_the_marked_process(pid: int, mark: Any) -> bool:
    """Whether this number is still held by the process the mark was taken from; False when that cannot be told."""
    return same_process(mark, pid) is True
