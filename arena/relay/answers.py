"""The agent's side of a relayed request: what a reply may contain (#730).

A reply is plain text by default; that is what an operator reading the
Relay tab expects and what a chat client needs. A program that asked for
tool calls needs structure, so a reply may instead be marked
``format="json"`` and carry an object:

    {"content": "optional text",
    "tool_calls": [{"name": "go_to", "arguments": {"x": 1}}],
    "error": {"message": "why not", "status": 503}}

The format is the relay's own and deliberately small. It is validated
when the agent posts it, not when the waiting program reads it: the agent
is the one who can fix a malformed answer, and it is still there.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any

FORMAT_TEXT = "text"
FORMAT_JSON = "json"
FORMATS = (FORMAT_TEXT, FORMAT_JSON)
DEFAULT_ERROR_STATUS = 503


@dataclass(frozen=True)
class ToolCall:
    """One function call the model asked for, in the OpenAI wire shape."""
    call_id: str
    name: str
    arguments: str  # JSON text, as every OpenAI-style wire format carries it


@dataclass(frozen=True)
class Answer:
    """The text and tool calls one agent reply carries."""

    content: str = ""
    tool_calls: tuple[ToolCall, ...] = field(default_factory=tuple)
    error_message: str = ""
    error_status: int = DEFAULT_ERROR_STATUS


def normalize_format(value: Any) -> str:
    """Return ``text`` or ``json``; raise ``ValueError`` for anything else."""
    name = str(value or FORMAT_TEXT).strip().lower()
    if name not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    return name


def _arguments_text(raw: Any) -> str:
    if raw is None:
        return "{}"
    if isinstance(raw, dict):
        return json.dumps(raw, ensure_ascii=False)
    if not isinstance(raw, str):
        raise ValueError("tool call arguments must be an object or a JSON string")
    _require_json_text(raw)
    return raw


def _require_json_text(text: str) -> None:
    try:
        json.loads(text)
    except ValueError as exc:
        raise ValueError(f"tool call arguments are not valid JSON: {exc}") from exc


def _tool_call(raw: Any) -> ToolCall:
    if not isinstance(raw, dict):
        raise ValueError("each tool call must be an object")
    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("each tool call needs a non-empty 'name'")
    call_id = str(raw.get("id") or raw.get("call_id") or f"call_{uuid.uuid4().hex[:16]}")
    return ToolCall(call_id=call_id, name=name.strip(), arguments=_arguments_text(raw.get("arguments")))


def _error_fields(raw: Any) -> tuple[str, int]:
    if raw is None:
        return "", DEFAULT_ERROR_STATUS
    if isinstance(raw, str):
        return raw, DEFAULT_ERROR_STATUS
    if not isinstance(raw, dict):
        raise ValueError("'error' must be a string or an object")
    status = _checked_status(raw.get("status", DEFAULT_ERROR_STATUS))
    return str(raw.get("message") or "the agent declined the request"), status


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _checked_status(status: Any) -> int:
    if not _is_plain_int(status) or not 400 <= status <= 599:
        raise ValueError("'error.status' must be an integer from 400 to 599")
    return status


def _reply_object(body: str) -> dict[str, Any]:
    try:
        raw = json.loads(body)
    except ValueError as exc:
        raise ValueError(f"a json reply must be valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("a json reply must be a JSON object")
    return raw


def _content_field(raw: dict[str, Any]) -> str:
    content = raw.get("content")
    if content is not None and not isinstance(content, str):
        raise ValueError("'content' must be a string")
    return content or ""


def _calls_field(raw: dict[str, Any]) -> list[Any]:
    calls = raw.get("tool_calls") or []
    if not isinstance(calls, list):
        raise ValueError("'tool_calls' must be a list")
    return calls


def _has_payload(answer: Answer) -> bool:
    return bool(answer.content or answer.tool_calls or answer.error_message)


def parse_structured(body: str) -> Answer:
    """Parse a ``format=json`` reply. Raises ``ValueError`` when malformed."""
    raw = _reply_object(body)
    calls = _calls_field(raw)
    content = _content_field(raw)
    message, status = _error_fields(raw.get("error"))
    answer = Answer(
        content=content,
        tool_calls=tuple(_tool_call(item) for item in calls),
        error_message=message,
        error_status=status,
    )
    if not _has_payload(answer):
        raise ValueError("a json reply needs 'content', 'tool_calls' or 'error'")
    return answer


def parse_reply(body: str, reply_format: Any = FORMAT_TEXT) -> Answer:
    """Turn a stored reply into an ``Answer``.

    A reply that claims to be JSON but is not (written by an older bridge,
    or edited on disk) degrades to its text rather than failing the caller.
    """
    if str(reply_format or FORMAT_TEXT) != FORMAT_JSON:
        return Answer(content=body)
    try:
        return parse_structured(body)
    except ValueError:
        return Answer(content=body)
