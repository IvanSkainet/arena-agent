"""Audit log helpers: redaction, append/rotation, tail and stats.

Privacy posture (v4.44.0)
-------------------------
Every audit event flows through :func:`sanitize_audit_event`
before being appended. Two redaction passes, both defence-in-
depth:

1. **Key-name blocklist** -- any key containing ``token``,
   ``authorization``, ``password``, ``secret``, ``api_key``,
   ``apikey``, or ``credential`` is replaced with
   ``<redacted>``. Case-insensitive. Handles the common shapes
   like ``request_body["password"]``.
2. **Value-pattern blocklist** -- any string value that matches
   a known credential pattern (``Bearer <token>``,
   ``AKIA...`` AWS key, ``ghp_...`` / ``ghs_...`` GitHub token,
   ``sk-...`` OpenAI-style key, ``xoxb-...`` Slack bot token,
   ``eyJhbGc...`` JWT, ``postgres://user:pass@...`` connection
   strings) is redacted mid-string so an event that captured
   the whole HTTP body doesn't leak the credential inside.

Both passes recurse through nested dicts and lists so a
credential buried in ``event["result"]["stdout"]`` still gets
scrubbed. Value patterns are anchored via non-capturing
prefixes so we do not accidentally match ordinary strings
that happen to start with letters.

Rotation writes preserve ``chmod 0o600`` on the current file
and every rotated one (v3.x behaviour, tightened again in
v4.44.0 to explicitly chmod after each rename in case the
filesystem loses the mode).
"""
from __future__ import annotations

import collections
import hashlib
import json
import threading
from pathlib import Path
from typing import Any, Callable

from arena.constants import AUDIT_CMD_LIMIT

# v4.45.0: redaction primitives now live in a shared module so
# every emit-site (audit log, request log, exception formatters,
# future structured-logging sink) uses the exact same rules.
# The three underscore-prefixed names below stay as thin
# backward-compat aliases so anything that imported them from
# arena.observability.audit keeps working.
from arena.fileperms import restrict
from arena.observability.redact import (
    SENSITIVE_KEY_SUBSTRINGS as _SENSITIVE_KEY_SUBSTRINGS,  # noqa: F401  # kept: re-export/dynamic (AGENTS.md)
    is_sensitive_key as _is_sensitive_key,
    redact_string as _redact_value_patterns,
    redact_value as _scrub,
)

audit_lock = threading.Lock()


def sanitize_audit_event(event: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in event.items():
        if _is_sensitive_key(key):
            out[key] = "<redacted>"
            continue
        if key == "cmd" and isinstance(value, str):
            out["cmd_len"] = len(value)
            # `surrogatepass`: half a surrogate pair is hashed as its own three bytes. With `replace` it was
            # hashed as `?`, and the log, which keeps the two apart, gave them one fingerprint.
            out["cmd_sha256"] = hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()
            # v4.44.0: scrub embedded credentials from the
            # command string before truncation. Pre-v4.44.0 an
            # audit event capturing e.g. ``curl -H "Authorization:
            # Bearer <token>" ...`` would persist the token
            # verbatim because ``cmd`` is not a blocklisted key.
            scrubbed = _redact_value_patterns(value)
            if len(scrubbed) > AUDIT_CMD_LIMIT:
                out[key] = scrubbed[:AUDIT_CMD_LIMIT] + f"\n...[truncated {len(scrubbed) - AUDIT_CMD_LIMIT} chars; sha256={out['cmd_sha256']}]"
                out["cmd_truncated"] = True
            else:
                out[key] = scrubbed
                out["cmd_truncated"] = False
            continue
        # v4.44.0: recursive scrub for every non-cmd value.
        # Handles nested dicts/lists that may contain credentials
        # or sensitive keys deeper in the structure.
        scrubbed_value = _scrub(value)
        if isinstance(scrubbed_value, str) and len(scrubbed_value) > 12000:
            out[key] = scrubbed_value[:12000] + f"\n...[truncated {len(scrubbed_value) - 12000} chars]"
            out[key + "_truncated"] = True
        else:
            out[key] = scrubbed_value
    return out


def write_audit_event(
    event: dict[str, Any],
    *,
    audit_path: Path,
    app_dir: Path,
    utc_now_fn: Callable[[], str],
    lock: threading.Lock = audit_lock,
) -> dict[str, Any]:
    """Sanitize, timestamp, append and rotate an audit event; return written event."""
    from arena.private_state import private_directory

    private_directory(audit_path.parent)
    written = {"ts": utc_now_fn(), **sanitize_audit_event(event)}
    line = json.dumps(written, ensure_ascii=False, sort_keys=True) + "\n"
    with lock:
        # A lone surrogate (JSON `"\\ud83d"` gives one) cannot be encoded; written as that same escape, the
        # line stays valid JSON and reads back to the same text, where a strict write would lose the event.
        with audit_path.open("a", encoding="utf-8", errors="backslashreplace") as log_file:
            log_file.write(line)
        restrict(audit_path, 0o600, what="the audit log")
        try:
            if audit_path.exists() and audit_path.stat().st_size > 50 * 1024 * 1024:
                for i in range(5, 0, -1):
                    old = audit_path.parent / f"{audit_path.name}.{i}"
                    if old.exists():
                        if i == 5:
                            old.unlink()
                        else:
                            new_name = audit_path.parent / f"{audit_path.name}.{i + 1}"
                            old.rename(new_name)
                            # v4.44.0: re-apply 0o600 after every
                            # rename because some filesystems reset
                            # the mode across the rename (ACL-proof
                            # discipline, same as v4.40.0 URL cache).
                            restrict(new_name, 0o600, what="a rotated audit log")
                rotated = audit_path.parent / f"{audit_path.name}.1"
                audit_path.rename(rotated)
                restrict(rotated, 0o600, what="the rotated audit log")
        except Exception:
            pass
    return written


def read_tail(path: Path, lines: int = 100) -> list[str]:
    """Read last N lines efficiently using deque."""
    if not path.exists():
        return []
    lines = max(1, min(lines, 1000))
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            return list(collections.deque(f, maxlen=lines))
    except Exception:
        return []


def audit_stats(audit_path: Path) -> dict[str, Any]:
    if not audit_path.exists():
        return {"ok": True, "total": 0, "by_type": {}, "first_ts": None, "last_ts": None}
    by_type: dict[str, int] = collections.Counter()
    total = 0
    first_ts: str | None = None
    last_ts: str | None = None
    with open(audit_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
                total += 1
                event_type = event.get("type", "unknown")
                by_type[event_type] += 1
                ts = event.get("ts", "")
                if ts:
                    if first_ts is None:
                        first_ts = ts
                    last_ts = ts
            except json.JSONDecodeError:
                total += 1
                by_type["parse_error"] += 1
    return {"ok": True, "total": total, "by_type": dict(by_type), "first_ts": first_ts, "last_ts": last_ts}
