"""The events of an audit file that a summary counts: recent ones, each action once."""
from __future__ import annotations

import collections
import json
import sys
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def last_lines(audit_path: Path, count: int) -> list[str]:
    """Return the last `count` lines of the audit file; a file that is not there has none."""
    # A file that is there and cannot be read raises `OSError`: its caller must not take it for an empty log.
    # `sys.maxsize`: `deque` accepts no length above it, and no file has that many lines.
    try:
        with audit_path.open("r", encoding="utf-8", errors="replace") as log_file:
            return list(collections.deque(log_file, maxlen=min(count, sys.maxsize)))
    except FileNotFoundError:
        return []


def _parsed(line: str) -> dict[str, Any] | None:
    """Return the event a line of the audit file holds, or None when the line is not an event."""
    # `RecursionError`: a line of brackets nested deeper than the parser goes.
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) else None


def _moment(text: Any) -> datetime | None:
    """Return the time an ISO 8601 text names, or None when it names none."""
    if not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    # The bridge writes UTC with its offset; a time without an offset is read as UTC.
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _dated(line: str) -> tuple[datetime, dict[str, Any]] | None:
    """Return the time and the event of a line, or None when the line holds no event with a time."""
    event = _parsed(line)
    if event is None:
        return None
    # A `ts` that is absent, not text, empty or not a time: the event cannot be placed, so it is not counted.
    moment = _moment(event.get("ts"))
    return None if moment is None else (moment, event)


def _already_counted(event: dict[str, Any], seen_calls: set[str]) -> bool:
    """Whether this event is the second record of a tool call whose first one was counted."""
    # An MCP tool call leaves a start record and a completion record with one `call_id`; it is one action.
    call_id = event.get("call_id")
    if not isinstance(call_id, str):
        return False
    if call_id in seen_calls:
        return True
    seen_calls.add(call_id)
    return False


def window(lines: Iterable[str], since: datetime) -> tuple[list[dict[str, Any]], int]:
    """Return the events to count and the number of lines passed over, from one reading of each line."""
    # The events are those not older than `since` (a time with an offset), a tool call once. A line is passed
    # over when it holds text that a summary cannot count: not an event, or an event with no time.
    events: list[dict[str, Any]] = []
    passed_over = 0
    seen_calls: set[str] = set()
    for line in lines:
        dated = _dated(line)
        if dated is None:
            passed_over += bool(line.strip())
        elif dated[0] >= since and not _already_counted(dated[1], seen_calls):
            events.append(dated[1])
    return events, passed_over
