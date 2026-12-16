"""The checks on a ``format="json"`` reply: its shape, its types, its reasons (#730).

Each function takes plain values from the decoded reply and returns plain
values, or raises ``ValueError`` with the reason the agent is shown.
``arena.relay.answers`` assembles them into an ``Answer``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

DEFAULT_ERROR_STATUS = 503


def reply_object(body: str) -> dict[str, Any]:
    """Decode the body; it must be a JSON object."""
    try:
        raw = json.loads(body)
    except ValueError as exc:
        raise ValueError(f"a json reply must be valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("a json reply must be a JSON object")
    return raw


def content_text(raw: dict[str, Any]) -> str:
    """The ``content`` field: text, or empty when absent."""
    content = raw.get("content")
    if content is not None and not isinstance(content, str):
        raise ValueError("'content' must be a string")
    return content or ""


def call_items(raw: dict[str, Any]) -> list[Any]:
    """The ``tool_calls`` field as a list; absent or empty means no calls."""
    calls = raw.get("tool_calls") or []
    if not isinstance(calls, list):
        raise ValueError("'tool_calls' must be a list")
    return calls


def call_fields(raw: Any) -> tuple[str, str, str]:
    """One tool call as ``(call_id, name, arguments_json_text)``."""
    if not isinstance(raw, dict):
        raise ValueError("each tool call must be an object")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("each tool call needs a non-empty 'name'")
    call_id = str(raw.get("id") or raw.get("call_id") or f"call_{uuid.uuid4().hex[:16]}")
    return call_id, name.strip(), arguments_text(raw.get("arguments"))


def arguments_text(raw: Any) -> str:
    """Tool-call arguments as JSON text: an object is dumped, a string must already be JSON."""
    if raw is None:
        return "{}"
    if isinstance(raw, dict):
        return json.dumps(raw, ensure_ascii=False)
    if not isinstance(raw, str):
        raise ValueError("tool call arguments must be an object or a JSON string")
    require_json_text(raw)
    return raw


def require_json_text(text: str) -> None:
    """Raise ``ValueError`` unless ``text`` decodes as JSON."""
    try:
        json.loads(text)
    except ValueError as exc:
        raise ValueError(f"tool call arguments are not valid JSON: {exc}") from exc


def error_fields(raw: Any) -> tuple[str, int]:
    """The ``error`` field as ``(message, status)``; a string is a message with the default status."""
    if raw is None:
        return "", DEFAULT_ERROR_STATUS
    if isinstance(raw, str):
        return raw, DEFAULT_ERROR_STATUS
    if not isinstance(raw, dict):
        raise ValueError("'error' must be a string or an object")
    status = checked_status(raw.get("status", DEFAULT_ERROR_STATUS))
    return str(raw.get("message") or "the agent declined the request"), status


def checked_status(status: Any) -> int:
    """An error status: a plain integer from 400 to 599 (``bool`` is not an integer here)."""
    if not is_plain_int(status) or not 400 <= status <= 599:
        raise ValueError("'error.status' must be an integer from 400 to 599")
    return status


def is_plain_int(value: Any) -> bool:
    """True for an integer that is not a boolean."""
    return isinstance(value, int) and not isinstance(value, bool)
