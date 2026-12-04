"""The answer of `exec.exec`: one shape, whether the command ended or its time was up (#677)."""
# A timeout used to leave the tool as an exception, which the dispatcher turned
# into the text "ERROR: TimeoutExpired: Command '[...]' timed out after 3
# seconds": no `exit`, no `stdout`, nothing of what the command had printed. A
# caller that reads the object met a line of text in its place.
from __future__ import annotations

import json
import subprocess  # nosec B404 -- only TimeoutExpired is taken from it; the runner is passed in
from collections.abc import Callable
from typing import Any

from arena.clipped_output import clipped

STDOUT_LIMIT = 15000
STDERR_LIMIT = 5000


def _text(captured: Any) -> str | None:
    """Return the output `TimeoutExpired` carries as text; POSIX leaves it as bytes."""
    # It may also be absent, which `clipped` reads as empty.
    return captured.decode("utf-8", "replace") if isinstance(captured, bytes) else captured


def exec_answer(run_sd: Callable[..., tuple[int, str, str]], argv: list[str] | str, timeout: Any) -> str:
    """Run the command through `run_sd` and return the JSON text of the answer."""
    # `timed_out` is in the answer only when this limit ended the command, and
    # then `exit` is null: there is no exit code to report.
    try:
        code, out, err = run_sd(argv, timeout=timeout)
        limit: dict[str, Any] = {}
    except subprocess.TimeoutExpired as expired:
        code, out, err = None, _text(expired.output), _text(expired.stderr)
        limit = {"timed_out": True, "timeout": timeout}
    body = {"exit": code, **clipped("stdout", out, STDOUT_LIMIT), **clipped("stderr", err, STDERR_LIMIT), **limit}
    return json.dumps(body, ensure_ascii=False)
