"""MCP tool-call audit helpers."""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from arena.observability.redact import is_sensitive_key, redact_string

logger = logging.getLogger(__name__)

_MAX_DEPTH = 8
_MAX_NODES = 256
_MAX_STRING = 2000
_NODE_LIMIT = "<omitted:node limit>"
_HEAVY_KEYS = frozenset({
    "content", "data", "base64", "image", "stdin", "body", "bytes",
    "filedata", "attachment", "script", "source", "patch", "text", "code",
    "newcontent", "oldcontent", "stdout", "stderr", "result",
})
_SENSITIVE_KEY_MARKERS = ("cookie", "auth", "token", "secret", "password", "apikey", "credential")


@dataclass(frozen=True)
class ToolCallAuditContext:
    """Transport metadata and the audit sink for one dispatch attempt."""

    audit: Callable[[dict[str, Any]], None]
    transport: str
    request_id: Any


def resolve_audit_metadata(
    parent: tuple[str, Any] | None,
    transport: str | None,
    request_id: Any,
    unset_request_id: Any,
) -> tuple[str, Any]:
    defaults = parent or ("internal", None)
    return (
        defaults[0] if transport is None else transport,
        defaults[1] if request_id is unset_request_id else request_id,
    )


def _normalized_key(key: Any) -> str:
    return "".join(ch for ch in str(key).casefold() if ch.isalnum())


def _sensitive_argument_key(key: str) -> bool:
    normalized = _normalized_key(key)
    return is_sensitive_key(key) or any(marker in normalized for marker in _SENSITIVE_KEY_MARKERS)


def _omitted(value: Any) -> str:
    if isinstance(value, str):
        return f"<omitted:{len(value)} chars>"
    if isinstance(value, (bytes, bytearray)):
        return f"<omitted:{len(value)} bytes>"
    return "<omitted:payload>"


def _safe_argument_key(key: Any, existing: dict[str, Any], index: int) -> str:
    safe = redact_string(str(key))[:256]
    return f"{safe}#{index}" if safe in existing else safe


def _bounded_string(value: str) -> str:
    clean = redact_string(value)
    if len(clean) <= _MAX_STRING:
        return clean
    return clean[:_MAX_STRING] + f"...<truncated {len(clean) - _MAX_STRING}>"


class _ArgumentSanitizer:
    """Walk an argument tree under explicit depth and node budgets."""

    def __init__(self) -> None:
        self.remaining = _MAX_NODES

    def _consume(self) -> bool:
        self.remaining -= 1
        return self.remaining >= 0

    def visit(self, value: Any, key: str = "", depth: int = 0) -> Any:
        if not self._consume():
            return _NODE_LIMIT
        normalized = _normalized_key(key) if key else ""
        if key and _sensitive_argument_key(key):
            return "<redacted>"
        if key and normalized in _HEAVY_KEYS:
            return _omitted(value)
        if depth >= _MAX_DEPTH and isinstance(value, (dict, list, tuple)):
            return "<omitted:depth limit>"
        return self._visit_value(value, normalized, depth)

    def _visit_value(self, value: Any, parent_key: str, depth: int) -> Any:
        if isinstance(value, str):
            return _bounded_string(value)
        if isinstance(value, (bytes, bytearray)):
            return f"<omitted:{len(value)} bytes>"
        if isinstance(value, dict):
            return self._mapping(value, parent_key, depth)
        if isinstance(value, (list, tuple)):
            return self._sequence(value, depth)
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return f"<omitted:{type(value).__name__}>"

    def _mapping(self, value: dict[Any, Any], parent_key: str, depth: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_NODES or self.remaining <= 0:
                out["<omitted>"] = _NODE_LIMIT
                break
            raw_key = str(key)
            safe_key = _safe_argument_key(raw_key, out, index)
            if parent_key == "headers":
                out[safe_key] = "<redacted>"
            else:
                out[safe_key] = self.visit(item, raw_key, depth + 1)
        return out

    def _sequence(self, value: list[Any] | tuple[Any, ...], depth: int) -> list[Any]:
        out = []
        for index, item in enumerate(value):
            if index >= _MAX_NODES or self.remaining <= 0:
                out.append(_NODE_LIMIT)
                break
            out.append(self.visit(item, depth=depth + 1))
        return out


def sanitize_tool_arguments(args: dict[str, Any]) -> dict[str, Any]:
    """Return a bounded copy with complete-string redaction before clipping."""
    result = _ArgumentSanitizer().visit(args)
    return result if isinstance(result, dict) else {}


def _structured_payload(text: Any) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _payload_succeeded(payload: dict[str, Any]) -> bool:
    """Decide a payload's outcome only where the payload's shape says it states one.

    Tool content is opaque text. `fs.read` returns a file's bytes, and a file
    whose contents happen to be `{"ok": false}` or `{"exit": 1}` is not a
    failed call -- reading it succeeded. Inferring failure from any key that
    looks like a verdict therefore turns the audit log into a liars' contest
    with the file system, which is worse than the imprecision it removes.

    So two shapes are trusted, and only these:

    * an error envelope -- `ok: false` together with `error`, the shape the
      handlers use to report a refusal or a failed precondition;
    * a process record -- a non-zero `exit`/`exit_code` next to `stdout` and
      `stderr` keys, which is what `exec_answer` always emits, empty streams
      included, so a silent failing command still carries both.

    A file deliberately forged as a process record is still misreported as a
    failed call. That residue is accepted: it needs three exact keys, while
    the shapes rejected here are ordinary JSON documents.
    """
    if payload.get("ok") is False and "error" in payload:
        return False
    if not {"stdout", "stderr"} <= payload.keys():
        return True
    if payload.get("timed_out") is True:
        return False
    for key in ("exit", "exit_code"):
        if key in payload and payload[key] not in (0, None):
            return False
    return True


def _content_item_succeeded(item: Any) -> bool:
    if not isinstance(item, dict):
        return True
    payload = _structured_payload(item.get("text"))
    return payload is None or _payload_succeeded(payload)


def audit_tool_result_ok(result: dict[str, Any]) -> bool:
    """Return false for MCP errors and structured tool failures/nonzero exits."""
    if not isinstance(result, dict) or bool(result.get("isError")):
        return False
    content = result.get("content")
    return not isinstance(content, list) or all(_content_item_succeeded(item) for item in content)


def bounded_argument_keys(args: dict[str, Any]) -> list[str]:
    """Expose a bounded, redacted list of keys without logging values."""
    keys = []
    for index, key in enumerate(args):
        if index >= _MAX_NODES:
            keys.append(_NODE_LIMIT)
            break
        keys.append(redact_string(key)[:256])
    return sorted(keys)


def bounded_request_id(request_id: Any) -> Any:
    """Keep only JSON-RPC scalar IDs and bound/redact attacker-supplied strings."""
    if request_id is None or isinstance(request_id, (bool, int, float)):
        return request_id
    if isinstance(request_id, str):
        clean = redact_string(request_id)
        return clean if len(clean) <= 128 else clean[:128] + "...<truncated>"
    return "<invalid-request-id>"


def _argument_audit_fields(args: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "arg_keys": bounded_argument_keys(args),
        "arguments": sanitize_tool_arguments(args),
    }
    # These lifted fields are searchable next to the event, which is the point
    # of lifting them -- and also why they cannot be the one place a secret
    # survives: `cmd` may carry `export TOKEN=ghp_...`, the arguments copy is
    # redacted while this shortcut would not have been. Same treatment, same
    # bound, one helper.
    for source, destination in (("cmd", "cmd"), ("command", "cmd"), ("cwd", "cwd"), ("path", "path")):
        value = args.get(source)
        if isinstance(value, str) and value:
            fields.setdefault(destination, _bounded_string(value))
    return fields


def _error_audit_field(result: dict[str, Any]) -> dict[str, str]:
    content = result.get("content")
    if not isinstance(content, list) or not content:
        return {}
    first = content[0]
    if not isinstance(first, dict) or not isinstance(first.get("text"), str):
        return {}
    return {"error": redact_string(first["text"])[:500]}


def _make_audit_event(context: ToolCallAuditContext, name: str, args: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    is_ok = audit_tool_result_ok(result)
    event: dict[str, Any] = {
        "type": "mcp_tool_call",
        "tool": name,
        "transport": context.transport,
        "request_id": bounded_request_id(context.request_id),
        "ok": is_ok,
    }
    if isinstance(args, dict):
        event.update(_argument_audit_fields(args))
    if not is_ok and isinstance(result, dict):
        event.update(_error_audit_field(result))
    return event


def audit_tool_call(context: ToolCallAuditContext, name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
    """Emit one sanitized dispatch event without affecting tool execution."""
    try:
        context.audit(_make_audit_event(context, name, args, result))
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
        logger.debug("MCP tool audit failed (%s)", type(exc).__name__)


__all__ = [
    "ToolCallAuditContext",
    "audit_tool_call",
    "audit_tool_result_ok",
    "bounded_argument_keys",
    "bounded_request_id",
    "sanitize_tool_arguments",
]
