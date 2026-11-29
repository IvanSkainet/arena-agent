"""Mission identifier parsing shared by every mission GET endpoint (#130).

Three surfaces disagreed about how a mission is named, and the
disagreement was load-bearing rather than cosmetic:

* the MCP tools declare ``{"mission_id": ..., "name": ...}`` in their
  input schemas and normalise one to the other before calling the
  bridge (``arena/mcp/tool_mission.py``);
* the REST handlers read ``name`` only;
* the REST 400 body says ``missing required parameter 'name' (or
  'mission_id')`` and offers ``mission_id`` as an accepted key.

So a client that followed the error message it had just been handed got
another 400 with the same message -- an unbreakable loop, and the worst
kind of API defect, because the API itself is the thing telling the
client to do the failing action.

``scenario.list`` deepened it: it reports every scenario twice, as a
short ``name`` (``armed-posture-live-proof-41470``) and a prefixed
``mission_id`` (``scenario-armed-posture-live-proof-41470``). Only the
prefixed spelling exists on disk, so the field literally called ``name``
404s against the endpoint whose parameter is literally called ``name``.

This module is the single place that answers "which mission did the
caller mean". Both aliases are accepted, and a short scenario name is
resolved to its stored directory. Keeping it in one module (rather than
in each handler) is deliberate: the previous state of the world *was*
per-handler parsing, and that is how the three surfaces drifted apart.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

logger = logging.getLogger(__name__)

#: Query keys accepted for a mission identifier, in priority order.
#: ``name`` wins when both are supplied and disagree -- it is the
#: parameter the endpoint documents in its own hint, so honouring it
#: keeps the documented spelling authoritative.
IDENTIFIER_KEYS: tuple[str, ...] = ("name", "mission_id")

#: Prefix the scenario templates prepend when they persist a mission.
#: ``scenario.list`` exposes the unprefixed form as ``name``; the store
#: only ever holds the prefixed one.
SCENARIO_PREFIX = "scenario-"


def parse_mission_identifier(query_string: str) -> str:
    """Return the mission identifier from a raw query string.

    Accepts either ``name`` or ``mission_id``. Returns ``""`` when
    neither is present or both are blank, which callers turn into the
    400 that names both spellings.
    """
    query = parse_qs(query_string)
    for key in IDENTIFIER_KEYS:
        value = query.get(key, [""])[0]
        if value:
            return value
    return ""


# What a single path component may weigh. 255 of them either way, but the
# unit differs: ext4 and APFS count bytes of UTF-8, NTFS counts UTF-16 code
# units, so `"\U0001f600" * 64` is 256 bytes (refused on Linux) and 128
# units (accepted on Windows). Measuring in the local unit rather than the
# strictest one keeps the bridge from refusing ids that its own filesystem
# would have taken (cubic, sourcery).
NAME_MAX_UNITS = 255


def _on_windows() -> bool:
    """Whether this process runs on Windows; a function so a test can replace it and leave ``os.name`` alone."""
    return os.name == "nt"


def _component_units(name: str) -> int:
    """How long this name is in the unit the local filesystem counts in."""
    if _on_windows():
        return len(name.encode("utf-16-le", "surrogatepass")) // 2
    return len(name.encode("utf-8", "surrogatepass"))


# What Windows refuses in a path component, and Linux does not. `mkdir`
# answers each of these with an exception rather than a False, measured on
# the bridge's own host: `q?x` and `x|y` are WinError 123, `CON` is
# WinError 267, `a:b` is WinError 3, and `"t "` silently becomes `t`, which
# is worse than a refusal because two ids then name one directory (cubic).
_NT_FORBIDDEN_CHARS = frozenset('<>:"/\\|?*')
_NT_DEVICE_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    # Superscript digits are the forms `COM¹` takes on a keyboard that has
    # them; Windows treats them as the reserved device just the same.
    *(f"COM{d}" for d in "123456789¹²³"),
    *(f"LPT{d}" for d in "123456789¹²³"),
})


def _nt_refusal(name: str) -> str | None:
    """Why NTFS will not take this component, or None. Only asked on nt.

    Checked per-platform for the same reason the length is: `report?` is a
    perfectly good directory name on ext4, and refusing it everywhere would
    have the bridge turn down ids its own filesystem accepts.
    """
    if any(ch in _NT_FORBIDDEN_CHARS for ch in name):
        return "contains a character Windows forbids in a name: <>:\"/\\|?*"
    if any(ord(ch) < 32 for ch in name):
        return "contains a control character Windows forbids in a name"
    if name[-1] in ". " if name else False:
        # Windows strips these silently, so `mission.` and `mission` would
        # be the same directory -- a rename the caller never asked for.
        return "ends with a dot or a space, which Windows drops silently"
    # `CON .txt` is still the console: Windows ignores trailing spaces and
    # dots in the stem when it matches a device name (cubic).
    if name.partition(".")[0].rstrip(" .").upper() in _NT_DEVICE_NAMES:
        return "is a reserved DOS device name on Windows"
    return None


def escapes_the_root(path: Path, root: Path) -> bool:
    """Does *path* land anywhere other than directly under *root*?

    Two separate escapes, both raised in review on #350:

    * out of the tree -- `missions_dir/plain` is a symlink to somewhere
      else, so the name passes every string check and the path still
      resolves outside;
    * sideways within the tree -- `missions_dir/alias` links to
      `missions_dir/real`, which *is* contained, so a containment test
      alone lets a write land on another mission's files.

    So containment is checked against the resolved root, and the final
    component must additionally not be a link: a mission directory is
    a directory, never an alias for one.

    `RuntimeError` is caught alongside `OSError` because a symlink loop
    is reported differently across the versions in the CI matrix --
    3.13 raises `OSError`, earlier ones `RuntimeError`. Either way the
    answer is "this escapes", not a traceback.
    """
    try:
        if _aliases_another_entry(path):
            return True
        return not path.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError, RuntimeError):
        return True


def _aliases_another_entry(path: Path) -> bool:
    """Is this entry a stand-in for something else on disk?

    `is_symlink()` alone is a POSIX answer. Windows has a second kind
    of alias -- a directory junction -- and Python reports it as a
    plain directory: `stat` only sets the symlink bit for
    `IO_REPARSE_TAG_SYMLINK`, while a junction carries
    `IO_REPARSE_TAG_MOUNT_POINT`. `resolve()` follows it all the same,
    so an in-root junction resolves to another mission and passes a
    containment test. Raised in review on #350; this repository's CI
    runs the suite on Windows, which is where it would land.

    `st_reparse_tag` is a Windows-only field, so it is read through
    `getattr` with a default of "no tag": elsewhere the platform has
    one kind of link and `is_symlink` already answered for it. A
    missing entry has no tag to read and is not an alias; whether it
    may be written is the caller's containment check.
    """
    if path.is_symlink():
        return True
    try:
        stat_result = path.lstat()
    except OSError:
        return False
    return bool(getattr(stat_result, "st_reparse_tag", 0))


def contained_child(directory: Path, name: str) -> Path | None:
    """Return `directory/name` when it exists and is really inside it.

    Containment of the mission directory says nothing about what lives
    *inside* it. Raised in review on the second revision of #350: a
    perfectly legitimate `missions/real/` whose `mission.json` is a
    symlink to a file elsewhere passed the directory check, and
    `summarize_mission_dir` then read the linked file -- status, report
    and history returned its contents. The escape moved one level
    deeper than the check, exactly as it did in
    `arena/resources/listing.py` under #120, which is where this
    remedy comes from.

    The root here is the mission's own directory, not `missions_dir`:
    a mission's files belong to that mission, so a link sideways into
    a sibling mission is refused for the same reason as a link out of
    the tree.
    """
    child = directory / name
    if not child.exists():
        return None
    if escapes_the_root(child, directory):
        return None
    return child


def contained_entries(directory: Path, pattern: str = "*") -> list[Path]:
    """Entries of *directory* matching *pattern*, aliases dropped.

    Four places walked the missions root with their own `iterdir()` and
    their own `(path / "mission.json").exists()` -- the catalog, the
    lineage index, the family view and `log_count`. Each followed a
    symlinked or junctioned mission directory straight out of the tree,
    because `is_dir()` follows the alias and says yes.

    One function for the whole shape, for the reason this issue keeps
    teaching: a rule with four copies is a rule that four places can
    disagree about. Sorted, so callers that relied on `sorted(...)`
    keep their order.
    """
    if not directory.exists():
        return []
    try:
        entries = sorted(directory.glob(pattern))
    except OSError:
        return []
    return [entry for entry in entries if not escapes_the_root(entry, directory)]


def not_a_single_directory_name(name: str, *, label: str = "mission name") -> str | None:
    """Why this identifier is not a plain name inside its directory.

    Separate from `unusable_directory_name`, which asks whether the
    filesystem can *hold* the name. This asks the earlier question:
    does the name address one directory directly under the root, or
    does it navigate somewhere else?

    #350: the reader has always refused these -- `mission_dir` raised
    `ValueError("invalid mission name")` for `..`, a separator, or a
    leading dot -- while the writer refused nothing, so
    `mission_id="../../secrets"` created a mission outside
    `missions_dir` and overwrote whatever `mission.json` it found
    there, answering `ok: True`. Both sides now ask the same function,
    because two independent opinions about the same string is how they
    drifted apart.

    `..` is rejected anywhere in the name, not only as a whole
    component. That is stricter than containment requires -- `a..b`
    navigates nowhere -- but it is the rule the reader already
    enforced, and a mission the writer accepts and the reader cannot
    open is its own bug (a title of `Ship v2..final` produced exactly
    that).
    """
    if not name:
        return f"{label} cannot be empty"
    if "/" in name or "\\" in name:
        return f"{label} cannot contain a path separator"
    if ".." in name:
        return f"{label} cannot contain '..'"
    if name.startswith("."):
        return f"{label} cannot start with a dot"
    return None


def unusable_directory_name(name: str, *, label: str = "mission name") -> str | None:
    """Why this identifier cannot be a directory name, or None if it can.

    Asked before anything touches the filesystem, because the filesystem's
    own answers arrive as exceptions from places no caller expects one --
    `Path.exists()` raising `OSError: [Errno 36]` for an over-long name,
    `mkdir` raising `ValueError` for an embedded NUL, `os.fsencode`
    raising `UnicodeEncodeError` for a lone surrogate, and on Windows
    `WinError 123` for `?` or `|` and `WinError 267` for `CON`. All of
    them left as 500s (#286, then sourcery and cubic over two reviews).

    `label` names the field in the message, because the writer calls its
    parameter `mission_id` and the readers call it `name`; rewriting the
    string afterwards coupled the caller to this function's wording
    (cubic).

    `surrogatepass` on the measurement so that counting a lone surrogate
    does not raise on the way to refusing it.
    """
    if "\x00" in name:
        return f"{label} contains a NUL character"
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in name):
        # A lone surrogate survives JSON decoding and dies at `fsencode`.
        return f"{label} contains an unpaired surrogate"
    if _component_units(name) > NAME_MAX_UNITS:
        unit = "UTF-16 code units" if _on_windows() else "bytes"
        return f"{label} is too long: {NAME_MAX_UNITS} {unit} at most"
    if _on_windows():
        nt_reason = _nt_refusal(name)
        if nt_reason:
            return f"{label} {nt_reason}"
    return None


def index_missions_by_id(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index summaries by identifier, first writer winning.

    A plain dict comprehension lets the last item with a given id
    overwrite the earlier one. That was harmless while ids were
    compared verbatim, because two directories had to store the very
    same string to collide. Stripping made collisions reachable from
    ids that merely look alike -- `"dup"` and `" dup "` -- and review
    caught that the index would then silently answer with whichever
    happened to be walked last.

    Two missions claiming one canonical id is a fact about the stored
    data, not something this function can resolve, so it does not
    pretend to: the first one wins, deterministically, because
    `contained_entries` sorts, and the loser is logged rather than
    disappearing quietly. Callers that need to detect the clash can
    compare `len(index)` against `len(items)`.
    """
    index: dict[str, dict[str, Any]] = {}
    for item in items:
        key = mission_item_id(item)
        if not key:
            continue
        if key in index:
            logger.warning(
                "[missions] %r and %r both resolve to the id %r; keeping the first",
                index[key].get("name"), item.get("name"), key)
            continue
        index[key] = item
    return index


def mission_item_id(item: dict[str, Any], *, prefer_root: bool = False) -> str:
    """The identifier of a summarised mission, computed one way everywhere.

    The expression `str(item.get("id") or item.get("name") or "")` was
    written thirteen times across the mission modules and was not the
    same expression thirteen times: some copies called `.strip()` and
    some did not. That is not a style difference. `mission_family`
    stripped the root's id and then compared unstripped ids against it,
    so a mission whose stored id carries a trailing space fell out of
    its own family -- while its children, which reference the id as
    written, stayed in. `mission_lineage` had the same split between
    the parent id it indexed by and the key it looked children up with.

    #350 was about one rule living in several places and those places
    disagreeing. This is the same shape with a quieter symptom, so it
    gets the same answer: one function, always stripped.

    `prefer_root` is for the one caller that means a different question
    -- "which family does this belong to" rather than "what is this" --
    and says so at the call site instead of by reordering a chain of
    `or`s that reads identically to the others.
    """
    keys = ("root_mission_id", "id", "name") if prefer_root else ("id", "name")
    for key in keys:
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return ""


def resolve_mission_name(missions_dir: Path, name: str) -> str:
    """Map a caller-supplied identifier onto the stored mission name.

    Returns ``name`` unchanged when it already exists on disk, or when
    no prefixed variant exists -- an unknown mission must still produce
    the 404 that names what the caller actually asked for, not a
    silently rewritten identifier.

    The only rewrite is the scenario prefix: ``scenario.list`` hands out
    a short ``name`` that the mission store does not have, and resolving
    it here is what makes the discovery-to-status flow work.
    """
    if not name or _looks_unsafe(name):
        return name
    try:
        if (missions_dir / name).exists():
            return name
        candidate = f"{SCENARIO_PREFIX}{name}"
        if not name.startswith(SCENARIO_PREFIX) and (missions_dir / candidate).exists():
            return candidate
    except OSError:
        # A stat failure (permissions, a vanished mount) must not turn a
        # lookup into a 500: fall through and let the caller's own
        # not-found path report it.
        return name
    return name


def _looks_unsafe(name: str) -> bool:
    """Reject traversal before touching the filesystem.

    ``mission_dir`` validates too, but this module stats paths *before*
    that check runs, so it must not be the weak link: a ``name`` of
    ``../../etc`` would otherwise have its existence probed here.
    """
    return not_a_single_directory_name(name) is not None
