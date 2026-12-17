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


def _refuse_constant(token: str) -> Any:
    """``NaN`` and ``Infinity``: Python's decoder takes them, JSON does not have them."""
    raise ValueError(f"{token} is not a JSON value")


def decode(text: str, what: str) -> Any:
    """Decode strict JSON, or raise ``ValueError`` that starts with ``what``.

    Two things the standard decoder lets through are refused here, because
    the text goes on to a program that parses it with a decoder that does
    not: the constants ``NaN`` and ``Infinity``, and nesting so deep that
    the decoder gives up with ``RecursionError``, which is not a
    ``ValueError`` and would otherwise leave as a 500 (#856).
    """
    try:
        return json.loads(text, parse_constant=_refuse_constant)
    except RecursionError as exc:
        raise ValueError(f"{what}: it is nested too deeply") from exc
    except ValueError as exc:
        raise ValueError(f"{what}: {exc}") from exc


def reply_object(body: str) -> dict[str, Any]:
    """Decode the body; it must be a JSON object."""
    raw = decode(body, "a json reply must be valid JSON")
    if not isinstance(raw, dict):
        raise ValueError("a json reply must be a JSON object")
    return raw


def content_text(raw: dict[str, Any]) -> str:
    """The ``content`` field: text, or empty when absent."""
    content = raw.get("content")
    if content is None:
        return ""
    if not isinstance(content, str):
        raise ValueError("'content' must be a string")
    return content


def call_items(raw: dict[str, Any]) -> list[Any]:
    """The ``tool_calls`` field as a list; absent or ``null`` means no calls.

    Only those two mean "none". ``false``, ``0`` and ``""`` are a mistake in
    the reply, and reading them as an empty list would drop the calls the
    agent meant to make without telling it (#856).
    """
    calls = raw.get("tool_calls")
    if calls is None:
        return []
    if not isinstance(calls, list):
        raise ValueError("'tool_calls' must be a list")
    return calls


def call_fields(raw: Any) -> tuple[str, str, str]:
    """One tool call as ``(call_id, name, arguments_json_text)``."""
    if not isinstance(raw, dict):
        raise ValueError("each tool call must be an object")
    return call_id(raw), call_name(raw), arguments_text(raw.get("arguments"))


def call_name(raw: dict[str, Any]) -> str:
    """The function a call names, without surrounding whitespace."""
    name = raw.get("name")
    text = name.strip() if isinstance(name, str) else ""
    if not text:
        raise ValueError("each tool call needs a non-empty 'name'")
    return text


def call_id(raw: dict[str, Any]) -> str:
    """The id the agent gave the call, or a fresh one."""
    given = raw.get("id") or raw.get("call_id")
    return str(given) if given else f"call_{uuid.uuid4().hex[:16]}"


def arguments_text(raw: Any) -> str:
    """Tool-call arguments as the text of a JSON object.

    An object is dumped, a string must already be one. Every OpenAI wire
    carries the arguments as text and the calling program parses it as the
    object its function takes, so an array, a number or ``NaN`` is refused
    here, where the agent can still correct it (#856).
    """
    if raw is None:
        return "{}"
    if isinstance(raw, str):
        require_object_text(raw)
        return raw
    if not isinstance(raw, dict):
        raise ValueError("tool call arguments must be an object or a JSON string")
    return dump_object(raw)


def dump_object(raw: dict[str, Any]) -> str:
    """Dump an arguments object; a float JSON cannot carry is a ``ValueError``."""
    try:
        return json.dumps(raw, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError(f"tool call arguments are not valid JSON: {exc}") from exc


def require_object_text(text: str) -> None:
    """Raise ``ValueError`` unless ``text`` is the JSON text of an object."""
    if not isinstance(decode(text, "tool call arguments are not valid JSON"), dict):
        raise ValueError("tool call arguments must be a JSON object")


def error_fields(raw: Any) -> tuple[str, int]:
    """The ``error`` field as ``(message, status)``; a string is a message with the default status."""
    if raw is None:
        return "", DEFAULT_ERROR_STATUS
    if isinstance(raw, str):
        return raw, DEFAULT_ERROR_STATUS
    if not isinstance(raw, dict):
        raise ValueError("'error' must be a string or an object")
    return error_message(raw), checked_status(raw.get("status", DEFAULT_ERROR_STATUS))


def error_message(raw: dict[str, Any]) -> str:
    """What an error object says, or the standing sentence when it says nothing."""
    return str(raw.get("message") or "the agent declined the request")


def checked_status(status: Any) -> int:
    """An error status: a plain integer from 400 to 599 (``bool`` is not an integer here)."""
    if not is_plain_int(status) or not 400 <= status <= 599:
        raise ValueError("'error.status' must be an integer from 400 to 599")
    return status


def is_plain_int(value: Any) -> bool:
    """True for an integer that is not a boolean."""
    return isinstance(value, int) and not isinstance(value, bool)
