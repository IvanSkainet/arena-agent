"""The events of an audit file that a summary counts: recent ones, each action once."""
from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from typing import Any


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


def lines_passed_over(lines: Iterable[str]) -> int:
    """Count the lines that hold text and that a summary cannot count: not an event, or an event with no time."""
    return sum(1 for line in lines if line.strip() and _dated(line) is None)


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


def events_to_count(lines: Iterable[str], since: datetime) -> Iterator[dict[str, Any]]:
    """Yield the events that are not older than `since` (a time with an offset), a tool call once."""
    seen_calls: set[str] = set()
    for line in lines:
        dated = _dated(line)
        if dated is None or dated[0] < since:
            continue
        if not _already_counted(dated[1], seen_calls):
            yield dated[1]
