"""One rule for child-process output that is too long to return whole (#675)."""
# Nine places kept the last N characters of stdout and stderr (`out[-15000:]`)
# and returned them as if they were everything. A script that printed 2000
# numbered lines came back as lines 1251 to 2000, and nothing in the answer
# said so: the caller, a language model, read a part as the whole.
#
# `clipped` returns the fields for one stream. When the text fits they are the
# text, `<name>_truncated: False` and `<name>_chars`. When it does not, the
# head and the tail are kept, one line between them says how much is gone, and
# `<name>_truncated` is true. `<name>_chars` is the length of what the process
# wrote, so the caller can tell how much it did not see.
from __future__ import annotations

#: The head gets one part in this many of the limit, the tail the rest: the
#: end of an output (the error, the summary, the last line) is read most.
HEAD_SHARE = 3


def clipped(name: str, text: str | None, limit: int) -> dict[str, object]:
    """Return ``{name, name_truncated, name_chars}`` for one output stream."""
    text = text or ""
    total = len(text)
    if total <= limit:
        return {name: text, f"{name}_truncated": False, f"{name}_chars": total}
    head = limit // HEAD_SHARE
    tail = limit - head
    marker = (
        f"\n[... {total - limit} characters omitted: {name} was {total} characters, "
        f"the first {head} and the last {tail} are kept ...]\n"
    )
    return {
        name: text[:head] + marker + text[total - tail:],
        f"{name}_truncated": True,
        f"{name}_chars": total,
    }
