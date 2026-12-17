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

from dataclasses import dataclass, field
from typing import Any

from arena.relay import answers_json
from arena.relay.answers_json import DEFAULT_ERROR_STATUS

FORMAT_TEXT = "text"
FORMAT_JSON = "json"
FORMATS = (FORMAT_TEXT, FORMAT_JSON)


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
    """Return ``text`` or ``json``; raise ``ValueError`` for anything else.

    An absent value and the empty string mean ``text``. Nothing else is
    read as a default: ``format: 0`` or ``format: false`` is a reply whose
    author meant something, and answering ``ok`` after quietly choosing
    ``text`` for it hides the mistake from the one who can fix it (#856).
    """
    name = _format_name(value)
    if name not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    return name


def _format_name(value: Any) -> str:
    """The format a reply names, lower-cased; ``text`` when it names none, empty when it is not a name."""
    if value is None:
        return FORMAT_TEXT
    if not isinstance(value, str):
        return ""
    return value.strip().lower() if value else FORMAT_TEXT


def _has_payload(answer: Answer) -> bool:
    return bool(answer.content or answer.tool_calls or answer.error_message)


def parse_structured(body: str) -> Answer:
    """Parse a ``format=json`` reply. Raises ``ValueError`` when malformed."""
    raw = answers_json.reply_object(body)
    calls = answers_json.call_items(raw)
    content = answers_json.content_text(raw)
    message, status = answers_json.error_fields(raw.get("error"))
    answer = Answer(
        content=content,
        tool_calls=tuple(
            ToolCall(call_id=call_id, name=name, arguments=arguments)
            for call_id, name, arguments in (answers_json.call_fields(item) for item in calls)
        ),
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
