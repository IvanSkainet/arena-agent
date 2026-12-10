"""Bounded, privacy-preserving audit data for MCP tool dispatch."""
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
_HEAVY_KEYS = frozenset({
    "content", "data", "base64", "image", "stdin", "body", "bytes",
    "filedata", "attachment", "script", "source", "patch", "text", "code",
    "newcontent", "oldcontent", "stdout", "stderr", "result",
})


@dataclass(frozen=True)
class ToolCallAuditContext:
    """Transport metadata and the audit sink for one dispatch attempt."""

    audit: Callable[[dict[str, Any]], None]
    transport: str
    request_id: Any


def _normalized_key(key: Any) -> str:
    return "".join(ch for ch in str(key).casefold() if ch.isalnum())


def _omitted(value: Any) -> str:
    if isinstance(value, (str, bytes, bytearray)):
        return f"<omitted:{len(value)} {'chars' if isinstance(value, str) else 'bytes'}>"
    return "<omitted:payload>"


def sanitize_tool_arguments(args: dict[str, Any]) -> dict[str, Any]:
    """Copy an argument tree with bounded size and secret-aware redaction.

    Redaction is applied to complete strings before truncation, so slicing can
    never expose a credential prefix that the shared scrubber would otherwise
    recognize in the full value.
    """
    remaining = [_MAX_NODES]

    def visit(value: Any, *, key: str = "", depth: int = 0) -> Any:
        remaining[0] -= 1
        if remaining[0] < 0:
            return "<omitted:node limit>"
        normalized = _normalized_key(key) if key else ""
        if key and (is_sensitive_key(str(key)) or any(
            marker in normalized for marker in ("cookie", "auth", "token", "secret", "password", "apikey", "credential")
        )):
            return "<redacted>"
        if key and normalized in _HEAVY_KEYS:
            return _omitted(value)
        if depth >= _MAX_DEPTH and isinstance(value, (dict, list, tuple)):
            return "<omitted:depth limit>"
        if isinstance(value, str):
            clean = redact_string(value)
            if len(clean) > _MAX_STRING:
                return clean[:_MAX_STRING] + f"...<truncated {len(clean) - _MAX_STRING}>"
            return clean
        if isinstance(value, (bytes, bytearray)):
            return f"<omitted:{len(value)} bytes>"
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for index, (child_key, child_value) in enumerate(value.items()):
                if index >= _MAX_NODES or remaining[0] <= 0:
                    out["<omitted>"] = "<omitted:node limit>"
                    break
                raw_key = str(child_key)
                safe_key = redact_string(raw_key)[:256]
                if safe_key in out:
                    safe_key = f"{safe_key}#{index}"
                # Header names are useful context, but their values can contain
                # arbitrary credentials (including Cookie and private API keys).
                if normalized == "headers":
                    out[safe_key] = "<redacted>"
                else:
                    out[safe_key] = visit(child_value, key=raw_key, depth=depth + 1)
            return out
        if isinstance(value, (list, tuple)):
            out = []
            for index, child in enumerate(value):
                if index >= _MAX_NODES or remaining[0] <= 0:
                    out.append("<omitted:node limit>")
                    break
                out.append(visit(child, depth=depth + 1))
            return out
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return f"<omitted:{type(value).__name__}>"

    return visit(args)


def audit_tool_result_ok(result: dict[str, Any]) -> bool:
    """Return false for MCP errors and structured tool failures/nonzero exits."""
    if not isinstance(result, dict) or bool(result.get("isError")):
        return False
    content = result.get("content")
    if not isinstance(content, list):
        return True
    for item in content:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        try:
            payload = json.loads(item["text"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("ok") is False:
            return False
        for key in ("exit", "exit_code"):
            if key in payload and payload[key] != 0:
                return False
    return True


def bounded_argument_keys(args: dict[str, Any]) -> list[str]:
    """Expose a bounded, redacted list of keys without logging values."""
    keys = []
    for index, key in enumerate(args):
        if index >= _MAX_NODES:
            keys.append("<omitted:node limit>")
            break
        safe_key = redact_string(str(key))[:256]
        keys.append(safe_key)
    return sorted(keys)


def bounded_request_id(request_id: Any) -> Any:
    """Keep only JSON-RPC scalar IDs and bound/redact attacker-supplied strings."""
    if request_id is None or isinstance(request_id, (bool, int, float)):
        return request_id
    if isinstance(request_id, str):
        clean = redact_string(request_id)
        return clean if len(clean) <= 128 else clean[:128] + "...<truncated>"
    return "<invalid-request-id>"


def audit_tool_call(context: ToolCallAuditContext, name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
    """Emit one sanitized dispatch event without affecting tool execution."""
    try:
        is_ok = audit_tool_result_ok(result)
        event: dict[str, Any] = {
            "type": "mcp_tool_call",
            "tool": name,
            "transport": context.transport,
            "request_id": bounded_request_id(context.request_id),
            "ok": is_ok,
        }
        if isinstance(args, dict):
            event["arg_keys"] = bounded_argument_keys(args)
            # Keep operator-greppable command/path fields; the shared audit
            # writer applies its dedicated command redaction and hashing.
            for source, destination in (("cmd", "cmd"), ("command", "cmd"), ("cwd", "cwd"), ("path", "path")):
                value = args.get(source)
                if isinstance(value, str) and value and destination not in event:
                    event[destination] = value
            event["arguments"] = sanitize_tool_arguments(args)
        if not is_ok and isinstance(result, dict):
            content = result.get("content")
            if isinstance(content, list) and content:
                first = content[0]
                if isinstance(first, dict) and isinstance(first.get("text"), str):
                    error_text = redact_string(first["text"])
                    event["error"] = error_text[:500]
        context.audit(event)
    except Exception as exc:
        # Keep dispatch available while recording a low-detail diagnostic.
        logger.debug("MCP tool audit failed (%s)", type(exc).__name__)


__all__ = [
    "ToolCallAuditContext",
    "audit_tool_call",
    "audit_tool_result_ok",
    "bounded_argument_keys",
    "bounded_request_id",
    "sanitize_tool_arguments",
]
