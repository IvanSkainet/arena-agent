"""
Named relay channels (#730).

The relay started as one mailbox: an operator on one side, an agent on the
other. External programs that want an answer from the live agent session
need their own lane, otherwise a game bot's prompt and the operator's
"stop" land in the same queue and whoever polls first gets both.

A channel is nothing more than a sub-directory with the same layout as the
root mailbox. Every function in ``arena.relay.store`` and
``arena.relay.lifecycle`` already takes a ``root``; handing it
``channel_root(root, name)`` is the whole mechanism. No registry, no
config file: a channel exists once something was sent to it.

The empty name is the original mailbox, so every existing caller keeps
working without passing anything.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
CHANNELS_DIR = "channels"
MAX_CHANNEL_LEN = 32
UNIQUE_HEX = 8
_UNSAFE_RE = re.compile(r"[^a-z0-9_-]+")


def normalize_channel(value: Any) -> str:
    """
    Return a validated channel name; ``""`` means the root mailbox.

    Raises ``ValueError`` for anything that is not a short lowercase slug.
    The name becomes a directory, so the check is strict on purpose: no
    dots, no separators, nothing a path traversal could be built from.

    Blank-but-present text raises rather than landing on ``""``: the root
    mailbox is the operator's own queue, so a client that sends
    ``channel: " "`` would join the operator's conversation instead of
    getting its own lane, which is the cross-talk channels exist to
    prevent (#856, cubic P2).
    """
    text = str(value or "")
    name = text.strip().lower()
    if not name:
        if text:
            raise ValueError("channel is blank; pass an empty value for the root mailbox, not whitespace")
        return ""
    if not CHANNEL_RE.fullmatch(name):
        raise ValueError("channel must be 1-32 characters of a-z, 0-9, '_' or '-', starting with a letter or digit")
    return name


def channel_root(root: Path, channel: Any = "") -> Path:
    """Directory holding one channel's mailbox."""
    name = normalize_channel(channel)
    if not name:
        return root
    return root / CHANNELS_DIR / name


def slug_channel(value: Any, *, fallback: str = "agent") -> str:
    """
    Turn a free-form label (an OpenAI ``model`` id) into a channel name.

    A label that already is a channel name is returned untouched, so
    ``gpt-4o`` stays ``gpt-4o``. Anything that has to be folded is given a
    suffix of eight hex digits of the whole label: ``gateway/Andy.v2``
    becomes ``andy-v2-4c1a2b7d``.

    The suffix is the part that keeps lanes apart. Without it ``foo.bar``
    and ``foo-bar`` are the same directory, ``gateway/Andy.v2`` and
    ``tool/Andy.v2`` are the same directory, and two long ids are the same
    directory once both are cut at 32 characters -- and one mailbox shared
    by two programs is exactly the cross-talk this module exists to
    prevent (#856, cubic P2).
    """
    label = str(value or "").strip().lower()
    leaf = label.rsplit("/", 1)[-1]
    slug = _UNSAFE_RE.sub("-", leaf).strip("-_")[:MAX_CHANNEL_LEN].rstrip("-_")
    if not slug:
        return fallback
    if slug == leaf and label == leaf:
        return slug
    digest = hashlib.blake2b(label.encode("utf-8", "surrogatepass"), digest_size=UNIQUE_HEX // 2).hexdigest()
    return f"{slug[: MAX_CHANNEL_LEN - UNIQUE_HEX - 1].rstrip('-_')}-{digest}"


def list_channels(root: Path) -> list[str]:
    """Names of channels that exist on disk, sorted."""
    base = root / CHANNELS_DIR
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return []
    return [p.name for p in entries if p.is_dir() and CHANNEL_RE.fullmatch(p.name)]
