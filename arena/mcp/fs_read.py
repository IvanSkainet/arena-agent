"""What `fs.read` answers, and what it says when the file is longer than the answer (#869)."""

# `fs.read` returns at most `max_bytes` bytes, 200 000 unless the caller asks
# otherwise. A file of 216 436 bytes came back as its first 200 000 with nothing
# to say so: the text stopped in the middle of a sentence, and the caller that
# parsed it as JSON was told "Unterminated string" about a file that was whole.
#
# The rule is the one `exec.exec` has for its output: what is cut is said to be
# cut, and by how much. The file's text stays the first item of the answer, as
# it was; a second text item follows it only when bytes are missing, with the
# number to pass as `max_bytes` to get them all. A character of several bytes
# that the limit cut in two is left out, not shown as U+FFFD.
from __future__ import annotations

import codecs
import os
from typing import Any, BinaryIO

DEFAULT_MAX_BYTES = 200_000


def _left(handle: BinaryIO, read: int) -> tuple[int, bool]:
    """How many bytes come after the `read` that were taken, and whether that number is exact."""
    size = os.fstat(handle.fileno()).st_size
    if size > read:
        return size - read, True
    # A file that grew since it was opened, or one that reports no size: "some" is all that can be said.
    return (1, False) if handle.read(1) else (0, True)


def _notice(shown: int, left: int, exact: bool) -> str:
    """The second item of the answer: what is missing and how to ask for it."""
    if not exact:
        return (
            f"[fs.read] Cut short: this is the first {shown} bytes and the file is longer. "
            "Call again with a larger max_bytes to read more."
        )
    total = shown + left
    return (
        f"[fs.read] Cut short: this is the first {shown} of {total} bytes; {left} bytes are missing. "
        f"Call again with max_bytes={total} to read the whole file."
    )


def read_answer(path: str | os.PathLike[str], wanted: Any = None) -> dict[str, Any]:
    """Read the file at `path` and return the MCP answer of `fs.read`."""
    limit = DEFAULT_MAX_BYTES if wanted is None else wanted
    if isinstance(limit, int) and limit < 0:
        # `read(-1)` means "to the end" in Python. Here it would be a limit
        # that is none, given without a word about it (#869).
        return {
            "isError": True,
            "content": [{"type": "text", "text": f"ERROR: max_bytes must be 0 or more, got {limit}"}],
        }
    with open(path, "rb") as handle:
        data = handle.read(limit)
        left, exact = _left(handle, len(data))
    if not left:
        return {"content": [{"type": "text", "text": data.decode("utf-8", "replace")}]}
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    text = decoder.decode(data)
    cut_in_two = len(decoder.getstate()[0])
    notice = _notice(len(data) - cut_in_two, left + cut_in_two, exact)
    return {"content": [{"type": "text", "text": text}, {"type": "text", "text": notice}]}
