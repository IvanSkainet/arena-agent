"""Named relay channels (#730).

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

import re
from pathlib import Path
from typing import Any

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
CHANNELS_DIR = "channels"
MAX_CHANNEL_LEN = 32
_UNSAFE_RE = re.compile(r"[^a-z0-9_-]+")


def normalize_channel(value: Any) -> str:
    """Return a validated channel name; ``""`` means the root mailbox.

    Raises ``ValueError`` for anything that is not a short lowercase slug.
    The name becomes a directory, so the check is strict on purpose: no
    dots, no separators, nothing a path traversal could be built from.
    """
    name = str(value or "").strip().lower()
    if not name:
        return ""
    if not CHANNEL_RE.fullmatch(name):
        raise ValueError(
            "channel must be 1-32 characters of a-z, 0-9, '_' or '-', "
            "starting with a letter or digit"
        )
    return name


def channel_root(root: Path, channel: Any = "") -> Path:
    """Directory holding one channel's mailbox."""
    name = normalize_channel(channel)
    if not name:
        return root
    return root / CHANNELS_DIR / name


def slug_channel(value: Any, *, fallback: str = "agent") -> str:
    """Turn a free-form label (an OpenAI ``model`` id) into a channel name.

    ``gateway/Andy.v2`` becomes ``andy-v2``: the last path segment,
    lowercased, with every run of other characters collapsed to one dash.
    A label with nothing usable in it maps to ``fallback``.
    """
    label = str(value or "").strip().lower().rsplit("/", 1)[-1]
    slug = _UNSAFE_RE.sub("-", label).strip("-_")[:MAX_CHANNEL_LEN].rstrip("-_")
    return slug or fallback


def list_channels(root: Path) -> list[str]:
    """Names of channels that exist on disk, sorted."""
    base = root / CHANNELS_DIR
    try:
        entries = sorted(base.iterdir())
    except OSError:
        return []
    return [p.name for p in entries if p.is_dir() and CHANNEL_RE.fullmatch(p.name)]
