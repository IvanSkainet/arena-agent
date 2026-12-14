"""Audit records of the tool calls that go through the dispatcher."""
# Not `tool_*.py`: that prefix is for the modules that implement tools, and the contract snapshot
# (`tests/test_mcp_tool_contracts.py`) reads every tool-shaped string in such a module as a tool it serves.
from __future__ import annotations

import json
import logging
import math
import re
import secrets
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from typing import Any

from arena.mcp.custom_tools import MGMT_NAMES as _CUSTOM_MANAGEMENT_TOOLS, PREFIX as _CUSTOM_PREFIX
from arena.observability.redact import is_sensitive_key, redact_string

logger = logging.getLogger(__name__)

_MAX_DEPTH = 8
_MAX_NODES = 256
_MAX_STRING = 2000
_MAX_NAME = 256
_MAX_REQUEST_ID = 128
_MAX_ERROR = 500
_NODE_LIMIT = "<omitted:node limit>"
_REDACTED = "<redacted>"
# An object under one of these names holds the arguments of another tool: of an external MCP server
# (`mcp.ext_call`, `mcp_server.test`), of a step of a mission or a scenario, of the tool a custom tool wraps.
# Its names are that tool's, so a name does not say whether a value is content: it is recorded by name only.
# Compared without case and separators, like every key.
_FORWARDED_ARGUMENT_KEYS = frozenset({"arguments", "args", "testarguments"})
_HEAVY_KEYS = frozenset({
    "content", "data", "base64", "image", "stdin", "body", "bytes",
    "filedata", "attachment", "script", "source", "patch", "text", "code",
    "newcontent", "oldcontent", "newtext", "oldtext", "json", "yaml", "stdout", "stderr", "result",
})
# Mappings whose every value is redacted whatever its key: a header and an environment variable hold a
# credential more often than not, and neither `X-Upstream` nor `DATABASE_URL` says so by its name.
_CREDENTIAL_MAPPINGS = frozenset({"headers", "env"})
# Looked for in a key without its separators. The names after `credential` are not in the shared list of
# `arena/observability/redact.py`; they are here because a tool call can carry any argument a caller names.
# `session` is not one of them: in this bridge it is the name of a browser session (`browser.open`).
_SENSITIVE_KEY_MARKERS = (
    "cookie", "auth", "token", "secret", "password", "apikey", "credential",
    "passwd", "pwd", "jwt", "accesskey", "sshkey", "signingkey", "encryptionkey", "passcode", "bearer",
)
# `pass` is a credential when it is a word of the key by itself (`--pass`, `db_pass`, `userPass`), not when it
# is part of one (`bypass`, `passthrough`, `passed`). `pass_through` is taken for one: a value recorded as
# redacted that was no secret costs the reader one value, the other mistake costs a password.
_KEY_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
_AUTHORIZATION_WORD = re.compile(r"authori[sz](?:e|ation|ing)")
# A tool answers in one of two ways. Most write their answer themselves, as a JSON object (`code.run`,
# `net.http`, `exec.exec`): its top-level `ok`, `exit`/`exit_code` and `timed_out` are the tool's own
# statement of how the call went, and the outcome is read from them. The tools below hand back text that
# somebody else wrote: a file, a page, the output of a program, the caller's own argument. That text is
# never read: a file that holds `{"ok": false, "error": "..."}` is not a failed read.
_FOREIGN_TEXT_TOOLS = frozenset({
    "fs.read", "fs.diff", "exec.echo", "git.status", "git.diff", "git.log",
    "browser.read", "browser.search", "subagent.spawn", "subagent.list",
})
# `exec.exec` answers with the record of a process (`exec_answer`): it has succeeded with exit 0 and nothing
# else, so an exit code that is missing is a failure there. Elsewhere a missing one says nothing.
_PROCESS_RECORD_TOOLS = frozenset({"exec.exec"})


@dataclass(frozen=True)
class ToolCallAuditContext:
    """Transport metadata, the audit sink and the enclosing call for one dispatch attempt."""

    audit: Callable[[dict[str, Any]], None]
    transport: str
    request_id: Any
    parent: ToolCallAudit | None = None  # pragma: no mutate - the annotation is never evaluated


def resolve_audit_metadata(
    parent: ToolCallAudit | None,
    transport: str | None,
    request_id: Any,
    unset_request_id: Any,
) -> tuple[str, Any]:
    """Return the transport and request id of a call: its own, else the enclosing call's, else internal."""
    defaults = parent.metadata if parent else ("internal", None)
    return (
        defaults[0] if transport is None else transport,
        defaults[1] if request_id is unset_request_id else request_id,
    )


def _normalized_key(key: Any) -> str:
    return "".join(ch for ch in str(key).casefold() if ch.isalnum())


def _sensitive_argument_key(key: str) -> bool:
    # `author` and `authority` are not credentials: the marker `auth` is looked for with `author` taken out,
    # and the words which that removes as well (`authorization`, `authorised`, in either spelling) are
    # looked for by themselves.
    # The shared list is asked about the key as written and without its separators: it has `private_key`
    # and `privatekey`, and a caller can write `private-key`.
    normalized = _normalized_key(key)
    if any(is_sensitive_key(form) for form in (key, normalized)):
        return True
    if _AUTHORIZATION_WORD.search(normalized) or _has_the_word_pass(key):
        return True
    without_author = normalized.replace("author", "")  # pragma: no mutate - any text that holds no marker does
    return any(marker in without_author for marker in _SENSITIVE_KEY_MARKERS)


def _has_the_word_pass(key: Any) -> bool:
    return any(word.casefold() == "pass" for word in _KEY_WORD.findall(str(key)))


def _omitted(value: Any) -> str:
    if isinstance(value, str):
        return f"<omitted:{len(value)} chars>"
    if isinstance(value, (bytes, bytearray)):
        return f"<omitted:{len(value)} bytes>"
    return "<omitted:payload>"


def _safe_argument_key(key: Any, existing: dict[str, Any], index: int) -> str:
    # Two keys can become one once redacted or cut; the later one gets a suffix that no key copied so far has.
    safe = _bounded_string(str(key), _MAX_NAME)
    candidate = safe
    while candidate in existing:
        candidate = f"{safe}#{index}"
        index += 1
    return candidate


def _bounded_string(value: str, limit: int = _MAX_STRING) -> str:
    clean = redact_string(value)
    if len(clean) <= limit:
        return clean
    return clean[:limit] + f"...<truncated {len(clean) - limit}>"


def _recorded_float(value: float) -> float | str:
    # `nan` and the infinities have no JSON spelling: the log would get a bare `NaN`, which Python reads back
    # and other parsers refuse. They are named, as text.
    return value if math.isfinite(value) else f"<float:{value}>"


def _recorded_scalar(value: Any) -> Any:
    """Return the audit copy of a value that holds no other values."""
    if isinstance(value, str):
        return _bounded_string(value)
    if isinstance(value, (bytes, bytearray)):
        return f"<omitted:{len(value)} bytes>"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return _recorded_float(value)
    return f"<omitted:{type(value).__name__}>"


def _credential_flag(word: Any) -> str:
    """Return the flag of a command-line word when it names a credential (`--password`, `--api-key=...`), else ''."""
    if not isinstance(word, str) or not word.startswith("-"):
        return ""
    flag = word.partition("=")[0]
    return flag if _sensitive_argument_key(flag.lstrip("-")) else ""


def _flag_values_hidden(words: list[Any] | tuple[Any, ...]) -> Iterator[Any]:
    """Yield the items of a list with the value of every credential flag replaced."""
    # A list of words is a command line for `mcp.add`, `skill.run`, `code.run`: `--password X`, `--password=X`.
    hide = False  # pragma: no mutate - any false value does
    for word in words:
        flag = _credential_flag(word)
        if hide:
            # After a bare `--password` the next item is the value, also when it looks like a flag itself.
            yield _REDACTED
        elif flag:
            # `--password=hunter2` carries the value itself.
            yield flag if flag == word else f"{flag}={_REDACTED}"
        else:
            yield word
        hide = bool(flag) and flag == word


class _ArgumentSanitizer:
    """Walk an argument tree under explicit depth and node budgets."""

    def __init__(self) -> None:
        """Start with the whole node budget."""
        self.remaining = _MAX_NODES

    def visit(self, value: Any, key: str = "", depth: int = 0) -> Any:  # pragma: no mutate - see below
        """Return the audit copy of one value; `key` is the name it was stored under."""
        # The two loops below stop before they call this with an empty budget, so there is no refusal here.
        # (No mutation of the defaults: an item of a list has no key, and any text that is in none of the
        # lists of names says the same as the empty one.)
        self.remaining -= 1
        normalized = _normalized_key(key)
        if key and _sensitive_argument_key(key):
            return _REDACTED
        if key and normalized in _HEAVY_KEYS:
            return _omitted(value)
        if depth >= _MAX_DEPTH and isinstance(value, (dict, list, tuple)):
            return "<omitted:depth limit>"
        return self._visit_value(value, normalized, depth)

    def _visit_value(self, value: Any, parent_key: str, depth: int) -> Any:
        if isinstance(value, dict):
            if parent_key in _FORWARDED_ARGUMENT_KEYS:
                return self._names_only(value)
            return self._mapping(value, parent_key, depth)
        if parent_key in _CREDENTIAL_MAPPINGS:
            # `headers` as a list of pairs, `env` as a list of objects or as text: no key to keep, all of it goes.
            return _REDACTED
        if isinstance(value, (list, tuple)):
            return self._sequence(value, depth)
        return _recorded_scalar(value)

    def _mapping(self, value: dict[Any, Any], parent_key: str, depth: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if self.remaining <= 0:
                out[_safe_argument_key("<omitted>", out, index)] = _NODE_LIMIT
                break
            raw_key = str(key)
            safe_key = _safe_argument_key(raw_key, out, index)
            if parent_key in _CREDENTIAL_MAPPINGS:
                # Charged like any other value: the keys are copied, and there can be thousands of them.
                self.remaining -= 1
                out[safe_key] = _REDACTED
            else:
                out[safe_key] = self.visit(item, raw_key, depth + 1)
        return out

    def _names_only(self, value: dict[Any, Any]) -> dict[str, Any]:
        """Record the arguments of another tool by name; each name is charged to the budget."""
        out = _opaque_arguments(value, self.remaining)
        self.remaining -= len(out)
        return out

    def _sequence(self, value: list[Any] | tuple[Any, ...], depth: int) -> list[Any]:
        out = []
        for item in _flag_values_hidden(value):
            if self.remaining <= 0:
                out.append(_NODE_LIMIT)
                break
            out.append(self.visit(item, depth=depth + 1))
        return out


def sanitize_tool_arguments(args: dict[str, Any]) -> dict[str, Any]:
    """Return a bounded copy with complete-string redaction before clipping."""
    result = _ArgumentSanitizer().visit(args)
    return result if isinstance(result, dict) else {}


def _recorded_arguments(args: Any) -> Any:
    # A call without arguments has none. Arguments that are not an object are named by their type and not
    # copied: the record must not say `{}` for a call that was handed a list or a string.
    if args is None:
        return {}
    if not isinstance(args, dict):
        return f"<omitted:{type(args).__name__}>"
    return sanitize_tool_arguments(args)


def _renames_its_arguments(name: str) -> bool:
    """Whether the tool gives its arguments names of its own, so that a name does not say what the value is."""
    # A custom tool maps its inputs onto the arguments of the tool it wraps (`note` -> `content` of `fs.write`).
    # The handler strips the name before it looks for the prefix, so the same is done here.
    stripped = name.strip()
    return stripped.startswith(_CUSTOM_PREFIX) and stripped not in _CUSTOM_MANAGEMENT_TOOLS


def _opaque_arguments(args: dict[Any, Any], budget: int = _MAX_NODES) -> dict[str, Any]:
    """Return the keys of the arguments and no value, at most `budget` of them."""
    out: dict[str, Any] = {}
    for index, (key, value) in enumerate(args.items()):
        if index >= budget:
            out[_safe_argument_key("<omitted>", out, index)] = _NODE_LIMIT
            break
        raw_key = str(key)
        recorded = _REDACTED if _sensitive_argument_key(raw_key) else _omitted(value)
        out[_safe_argument_key(raw_key, out, index)] = recorded
    return out


def _start_record_fields(name: str, args: Any) -> tuple[dict[str, Any], Any]:
    """Return the fields lifted next to the event and the copy of the arguments, for the start record."""
    if not isinstance(args, dict):
        return _argument_audit_fields({}), _recorded_arguments(args)
    if _renames_its_arguments(name):
        return {"arg_keys": bounded_argument_keys(args)}, _opaque_arguments(args)
    return _argument_audit_fields(args), sanitize_tool_arguments(args)


def bounded_argument_keys(args: dict[Any, Any]) -> list[str]:
    """Expose a bounded, redacted list of keys without logging values."""
    # The keys of a call made from Python (a custom tool, a scenario step) need not be strings.
    keys = []
    for index, key in enumerate(args):
        if index >= _MAX_NODES:
            keys.append(_NODE_LIMIT)
            break
        keys.append(_bounded_string(str(key), _MAX_NAME))
    return sorted(keys)


def bounded_request_id(request_id: Any) -> Any:
    """Keep only JSON-RPC scalar IDs and bound/redact attacker-supplied strings."""
    if request_id is None or isinstance(request_id, (bool, int)):
        return request_id
    if isinstance(request_id, float):
        # The id `1e400` is read from JSON as infinity.
        return _recorded_float(request_id)
    if isinstance(request_id, str):
        clean = redact_string(request_id)
        return clean if len(clean) <= _MAX_REQUEST_ID else clean[:_MAX_REQUEST_ID] + "...<truncated>"
    return "<invalid-request-id>"


# The command is not cut here. The sink measures, hashes and cuts `cmd` itself (`cmd_len`, `cmd_sha256`,
# `cmd_truncated`), as it does for `/v1/exec`; given a preview, it would report the preview's length and give
# one hash to two long commands that differ at the end.
_LIFTED_ARGUMENTS = (
    ("cmd", "cmd", redact_string),
    ("command", "cmd", redact_string),
    ("cwd", "cwd", _bounded_string),
    ("path", "path", _bounded_string),
)


def _argument_audit_fields(args: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {"arg_keys": bounded_argument_keys(args)}
    # Lifted so that a command or a path can be searched for next to the event. They are redacted like every
    # other string: `cmd` may carry `export TOKEN=ghp_...`.
    for source, destination, clean in _LIFTED_ARGUMENTS:
        value = args.get(source)
        if isinstance(value, str) and value:
            fields.setdefault(destination, clean(value))
    return fields


def _first_text(result: dict[str, Any]) -> str | None:
    content = result.get("content")
    if not isinstance(content, list) or not content:
        return None
    first = content[0]
    text = first.get("text") if isinstance(first, dict) else None
    return text if isinstance(text, str) else None


def _own_record(name: str, result: dict[str, Any]) -> dict[str, Any] | None:
    """Return the JSON object a tool answered with, unless the text is not the tool's own."""
    if name in _FOREIGN_TEXT_TOOLS:
        return None
    # `RecursionError`: brackets nested deeper than the parser goes. Unread, it would cost the whole record.
    text = _first_text(result)
    if text is None:
        return None
    try:
        record = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def _exit_code(record: dict[str, Any]) -> int | None:
    for key in ("exit", "exit_code"):
        value = record.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def tool_call_outcome(name: str, result: Any, refusal: str | None = None) -> dict[str, Any]:
    """Return the outcome fields of the record: `ok`, and what the dispatcher itself said about a failure."""
    # `refusal` is the dispatcher's own message (an unknown tool, the kill switch, the name of an exception a
    # handler raised). The text of an error result that a handler returned is not copied: `git.commit` puts
    # what a hook printed there.
    if not isinstance(result, dict):
        return {"ok": False}
    if result.get("isError"):
        return {"ok": False} if refusal is None else {"ok": False, "error": _bounded_string(refusal, _MAX_ERROR)}
    record = _own_record(name, result)
    if record is None:
        return {"ok": True}
    return _record_outcome(record, process=name in _PROCESS_RECORD_TOOLS)


def _record_outcome(record: dict[str, Any], *, process: bool) -> dict[str, Any]:
    # Three fields are read and none is copied as text: the record's `error`, `stdout` and `stderr` can
    # hold what a program printed.
    exit_code = _exit_code(record)
    timed_out = record.get("timed_out") is True
    exited_clean = exit_code == 0 if process else exit_code in (0, None)
    # `isError` inside the text: `net.http` answers a refused URL with its error result serialised as the
    # text of a result that carries no `isError` itself.
    refused = record.get("ok") is False or record.get("isError") is True
    fields: dict[str, Any] = {"ok": exited_clean and not timed_out and not refused}
    if process or exit_code is not None:
        fields["exit_code"] = exit_code
    if timed_out:
        fields["timed_out"] = True
    return fields


class ToolCallAudit:
    """The two audit records of one tool call: one before the handler runs, one after it has returned."""

    def __init__(self, context: ToolCallAuditContext, name: Any, args: Any) -> None:
        """Write the start record; a call that never returns is then still in the log."""
        self._context = context
        # The two annotations stand by themselves: an annotation is never evaluated, so a change of one could
        # fail no test, and on a line of its own it does not take the value next to it out of mutation testing.
        self._nested: tuple[Any, dict[str, Any]] | None  # pragma: no mutate
        self._base: dict[str, Any] | None  # pragma: no mutate
        self._nested = None
        # The name of the tool as soon as it can be made a text. When it cannot, no record is written, and what
        # is built from this value is the same for any text that names no tool.
        self._name = ""  # pragma: no mutate
        self._started = time.monotonic()
        self._lifted: dict[str, Any] = {}
        # What both records carry. It stays None when it cannot be made (the system gave no random bytes for
        # the id): the call then runs with no record of its own, because two records without an id could not
        # be told from another call's. A call made from inside it still inherits `metadata`.
        self._base = None
        try:
            self._name = str(name)
            self._base = {
                "call_id": secrets.token_hex(8),
                "tool": _bounded_string(self._name, _MAX_NAME),
                "transport": context.transport,
                "request_id": bounded_request_id(context.request_id),
            }
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            logger.warning("MCP tool call is not audited: its records could not be started (%s)", type(exc).__name__)
        self._emit("mcp_tool_call_start", partial(self._start_fields, args))

    @property
    def metadata(self) -> tuple[str, Any]:
        """The transport and the request id, which a call made from inside this one inherits."""
        return (self._context.transport, self._context.request_id)

    def _start_fields(self, args: Any) -> dict[str, Any]:
        self._lifted, arguments = _start_record_fields(self._name, args)
        return {**self._lifted, "arguments": arguments}

    def finish(self, result: Any, refusal: str | None = None) -> None:
        """Write the completion record with the outcome, the dispatcher's own refusal if any, the duration."""
        self._emit("mcp_tool_call", partial(self._completion_fields, result, refusal))

    def nested_call_finished(self, result: Any, outcome: dict[str, Any]) -> None:
        """Remember what the last call made from inside this one returned, and how it went."""
        self._nested = (result, outcome)

    def _completion_fields(self, result: Any, refusal: str | None) -> dict[str, Any]:
        outcome = self._outcome(result, refusal)
        if self._context.parent is not None:
            self._context.parent.nested_call_finished(result, outcome)
        return {**outcome, "duration_ms": round((time.monotonic() - self._started) * 1000), **self._lifted}

    def _outcome(self, result: Any, refusal: str | None) -> dict[str, Any]:
        # A tool that hands back the very result of a call it made (a custom tool that wraps one call) has
        # that call's outcome: the text is no more its own than it was the nested tool's.
        if self._nested is not None and self._nested[0] is result:
            return self._nested[1]
        return tool_call_outcome(self._name, result, refusal)

    def _emit(self, event_type: str, fields: Callable[[], dict[str, Any]]) -> None:
        # The audit log must not be able to fail the call it describes: neither building a record nor writing it.
        # A call without an id builds its records too and writes none: building the completion is what tells
        # the call around this one how it went.
        try:
            record = fields()
            if self._base is not None:
                self._context.audit({"type": event_type, **self._base, **record})
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            logger.debug("MCP tool audit failed (%s)", type(exc).__name__)


__all__ = [
    "ToolCallAudit",
    "ToolCallAuditContext",
    "bounded_argument_keys",
    "bounded_request_id",
    "resolve_audit_metadata",
    "sanitize_tool_arguments",
    "tool_call_outcome",
]
