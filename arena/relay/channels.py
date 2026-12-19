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

import hashlib
import os
import re
import stat
from pathlib import Path
from typing import Any

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
CHANNELS_DIR = "channels"
# Where a request lands when its label has nothing usable in it.
DEFAULT_CHANNEL = "agent"
MAX_CHANNEL_LEN = 32
UNIQUE_HEX = 8
_UNSAFE_RE = re.compile(r"[^a-z0-9_-]+")
# Windows keeps these names for devices in every directory: a folder called
# `con` or `lpt1` cannot be created there. They pass CHANNEL_RE, so without
# this list the refusal would come from the filesystem, as a 500, on one
# platform only (#856).
_DEVICE_RE = re.compile(r"con|prn|aux|nul|com\d|lpt\d", re.ASCII)  # matched whole, with fullmatch


def is_device_name(name: str) -> bool:
    """True for a name Windows reserves for a device (``con``, ``nul``, ``com1``...)."""
    return _DEVICE_RE.fullmatch(name) is not None


def is_channel_name(name: str) -> bool:
    """True for text that can be used as a channel name exactly as it stands."""
    return CHANNEL_RE.fullmatch(name) is not None and not is_device_name(name)


def normalize_channel(value: Any) -> str:
    """Return a validated channel name; ``""`` means the root mailbox.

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
    if name:
        _require_channel_name(name)
    elif text:
        raise ValueError("channel is blank; pass an empty value for the root mailbox, not whitespace")
    return name


def _require_channel_name(name: str) -> None:
    """Raise ``ValueError`` unless the text can be a channel directory on every platform."""
    if not CHANNEL_RE.fullmatch(name):
        raise ValueError("channel must be 1-32 characters of a-z, 0-9, '_' or '-', starting with a letter or digit")
    if is_device_name(name):
        raise ValueError(f"channel '{name}' is a device name on Windows and cannot be a directory there")


# What a Windows directory junction and a Windows symbolic link carry in
# ``st_reparse_tag``. The names exist in ``stat`` on Windows only.
_LINK_TAGS = frozenset(
    getattr(stat, name) for name in ("IO_REPARSE_TAG_SYMLINK", "IO_REPARSE_TAG_MOUNT_POINT") if hasattr(stat, name)
)


def _is_link(path: Path) -> bool:
    """Is ``path`` a symbolic link or a Windows junction? False when nothing is there."""
    # A path that cannot be looked at is not called a link: the mailbox call
    # that comes next fails on it by itself, with the real reason.
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return getattr(info, "st_reparse_tag", 0) in _LINK_TAGS


def _require_own_directory(path: Path) -> None:
    """Refuse a channel whose directory is really somewhere else.

    The name check keeps separators and dots out of the path, and it cannot
    see what the path already is on disk. A link at ``channels/<name>`` (or
    at ``channels`` itself) would send one program's prompts and answers to
    wherever it points: outside the relay root, or into another channel's
    mailbox (#856).

    The two places are looked at; the path is not resolved and compared.
    On Windows ``Path.resolve`` answers in the extended-length spelling for
    a path whose directories appear while it runs, so the comparison refused
    a channel to the agent that polled it in the moment its first request
    created it.
    """
    if any(_is_link(place) for place in (path.parent, path)):
        raise ValueError(
            f"channel '{path.name}' is refused: "
            "its directory is a link that leads out of its place under the relay root"
        )


def _inside_channels(root: Path, name: str) -> Path:
    """The directory of channel ``name``, after the part below the root was required to stay inside ``channels/``."""
    # The name has been checked by now (`_require_channel_name`), so this
    # cannot fail today. It is here so that the place of a mailbox does not
    # rest on one regular expression: whatever the name is, a path that is
    # not under `channels/` once it is normalised is refused. It is also the
    # form of the check that CodeQL follows (py/path-injection): the name of
    # a channel now also comes from the arguments of the MCP relay tools
    # (#855).
    #
    # Only the part below the root is normalised. The root is used as it
    # was configured: `normpath` is textual, and a root spelled
    # `/srv/link/../state` with `link` a symbolic link is one directory for
    # the system and another one once the text is folded. A mailbox must
    # be where `list_channels` and every other reader of the root look.
    below = os.path.normpath(os.path.join(CHANNELS_DIR, name))
    if not below.startswith(CHANNELS_DIR + os.sep):
        raise ValueError(f"channel '{name}' is refused: its directory would be outside the channels of the relay")
    return root / below


def channel_root(root: Path, channel: Any = "") -> Path:
    """Directory holding one channel's mailbox.

    Raises ``ValueError`` for a malformed name and for a channel whose
    directory, or ``channels`` itself, is a link.
    """
    name = normalize_channel(channel)
    if not name:
        return root
    path = _inside_channels(root, name)
    _require_own_directory(path)
    return path


def slug_channel(value: Any, *, fallback: str = DEFAULT_CHANNEL) -> str:
    """Turn a free-form label (an OpenAI ``model`` id) into a channel name.

    A label that already is a channel name is returned untouched, so
    ``gpt-4o`` stays ``gpt-4o`` and ``team_`` stays ``team_``: an agent that
    polls ``channel=team_`` and a program that sends ``model: "team_"`` have
    to meet in one mailbox. Anything that has to be folded is given a suffix
    of eight hex digits of the whole label: ``gateway/Andy.v2`` becomes
    ``andy-v2-26d9513a``.

    The suffix is the part that keeps lanes apart. Without it ``foo.bar``
    and ``foo-bar`` are the same directory, ``gateway/Andy.v2`` and
    ``tool/Andy.v2`` are the same directory, and two long ids are the same
    directory once both are cut at 32 characters -- and one mailbox shared
    by two programs is exactly the cross-talk this module exists to
    prevent (#856, cubic P2).

    What the suffix does not promise: 32 bits make a shared mailbox between
    two folded labels unlikely, not impossible; a label that is literally
    ``andy-v2-26d9513a`` is that channel too; and a label with nothing
    usable in it lands on ``fallback``, next to whoever names it outright.
    """
    label = str(value or "").strip().lower()
    if is_channel_name(label):
        return label
    leaf = label.rsplit("/", 1)[-1]
    slug = _UNSAFE_RE.sub("-", leaf).strip("-_")[:MAX_CHANNEL_LEN].rstrip("-_")
    if not slug:
        return fallback
    digest = hashlib.blake2b(label.encode("utf-8", "surrogatepass"), digest_size=UNIQUE_HEX // 2).hexdigest()
    return f"{slug[: MAX_CHANNEL_LEN - UNIQUE_HEX - 1].rstrip('-_')}-{digest}"


def list_channels(root: Path) -> list[str]:
    """Names of channels that exist on disk, sorted.

    No ``channels`` directory means no channels. Any other failure to read
    it is raised: an empty list would tell the caller "nothing exists" when
    the truth is "could not look" (#856).

    Only names that ``channel_root`` would accept are listed: a ``channels``
    that is a link has none, and a child that is a link or a junction is left
    out. Otherwise ``GET /openai/v1/models`` offers a channel that every
    request is then refused on.
    """
    base = root / CHANNELS_DIR
    if _is_link(base):
        return []
    try:
        entries = sorted(base.iterdir())
    except FileNotFoundError:
        return []
    return [p.name for p in entries if is_channel_name(p.name) and p.is_dir() and not _is_link(p)]
