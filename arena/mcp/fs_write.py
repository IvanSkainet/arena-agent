"""What `fs.write` and `fs.write_base64` accept and what they put on disk (#679, #680)."""
# Two rules, shared by the MCP dispatcher and the standalone one:
#
# * The bytes written are the bytes asked for. Text is written as its UTF-8 with
#   no newline translation: in text mode Windows turned every LF into CRLF, so a
#   copy made through `fs.write` never matched its source. The answer gives the
#   size on disk and the SHA-256, so the caller can check without a second call.
# * A call that does not carry the payload argument, or carries an argument the
#   tool does not have, is refused before the file is opened. `fs.write {path,
#   data}` used to read the missing `content` as empty, truncate the file and
#   answer `wrote 0 bytes`.
from __future__ import annotations

import base64
import binascii
import hashlib
import os
from typing import Any

from arena.mcp.tool_utils import text_content

_PAYLOAD = {"fs.write": "content", "fs.write_base64": "base64"}


class WriteRefused(ValueError):
    """The call is not one the tool can carry out; nothing was written."""


def _payload(tool: str, args: dict[str, Any]) -> str:
    """The payload argument of the call, or WriteRefused naming what is wrong with it."""
    wanted = _PAYLOAD[tool]
    takes = f"{tool} takes 'path' and '{wanted}'; nothing was written"
    unknown = sorted(set(args) - {"path", wanted})
    if unknown:
        raise WriteRefused(f"unknown argument '{unknown[0]}': {takes}")
    if wanted not in args:
        raise WriteRefused(f"missing '{wanted}' argument: {takes}")
    if not isinstance(args[wanted], str):
        raise WriteRefused(f"argument '{wanted}' must be a string: {takes}")
    return args[wanted]


def _decoded(raw: str) -> bytes:
    """Base64 as before: strict first, then the lenient form that skips line breaks."""
    try:
        return base64.b64decode(raw, validate=True)
    except binascii.Error:
        pass
    try:
        return base64.b64decode(raw)
    except binascii.Error as exc:
        raise WriteRefused(f"invalid base64: {exc}; nothing was written") from exc


def wanted_bytes(tool: str, args: dict[str, Any]) -> bytes:
    """The bytes the call asks to be written, or WriteRefused. Touches no file."""
    value = _payload(tool, args)
    if tool == "fs.write_base64":
        return _decoded(value)
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError as exc:
        where = f"{exc.reason} at {exc.start}"
        raise WriteRefused(f"'content' is not valid Unicode ({where}); nothing was written") from exc


def store(path: Any, data: bytes) -> dict[str, Any]:
    """Write the bytes as they are and answer with their real size and SHA-256."""
    os.makedirs(os.path.dirname(str(path)) or ".", exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return text_content(f"wrote {len(data)} bytes to {path} (sha256 {hashlib.sha256(data).hexdigest()})")
