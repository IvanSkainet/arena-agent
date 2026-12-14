"""Which part of the bridge's tool catalogue a `/mcp` client is given (#828)."""
# A client that is not this project's own agent lets its user set a URL and headers, and the model behind it
# takes about 14 000 characters of tool text (or at most 128 functions). `/mcp?tools=core` answers with a
# catalogue that fits; `/mcp` without the parameter answers with the full catalogue, as it always has.
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

# A named set is a list of tool names. `core` is what a model needs to work on files, run a command, see and
# drive the desktop, and search and read the web: 16 tools, about 10 500 characters of JSON on the 4.172.0
# catalogue, so it stays under the 14 000 characters and 128 functions that clients allow (see the tests).
# Whole groups, named by the part of a tool name before its first dot (`fs` is every `fs.*` tool), can also be
# asked for directly, e.g. `tools=fs,exec`.
CORE_TOOLS = (
    "exec.exec",
    "fs.list",
    "fs.read",
    "fs.write",
    "fs.edit",
    "fs.grep",
    "fs.tree",
    "desktop.screenshot",
    "desktop.windows",
    "desktop.focus",
    "desktop.click",
    "desktop.type",
    "desktop.key",
    "desktop.wait",
    "browser.search",
    "browser.read",
)
NAMED_SETS: dict[str, tuple[str, ...]] = {
    "core": CORE_TOOLS,
}
PARAM = "tools"


@dataclass(frozen=True)
class Selection:
    """The tools one `/mcp` request asked for: the names it may return, and the names the client typed."""

    # `names`: every tool name and group the answer may contain (a named set expanded).
    # `asked`: what the client typed. A member of a named set that the bridge does not have is skipped;
    # a name the client typed that matches nothing is an error, so a typo is not answered with an empty list.
    names: frozenset[str]
    asked: frozenset[str]


def _group(name: str) -> str:
    return name.partition(".")[0]


def parse(value: str | None) -> Selection | None:
    """The selection the client asked for, or None for the full catalogue."""
    # `value` is the query parameter as sent: a comma-separated list of named sets, groups and tool names.
    if value is None:
        return None
    items = [item.strip() for item in value.split(",")]
    if not all(items):
        raise ValueError(f"{PARAM} must name at least one set, group or tool, separated by commas, with no empty part")
    names = {name for item in items for name in NAMED_SETS.get(item, (item,))}
    return Selection(frozenset(names), frozenset(item for item in items if item not in NAMED_SETS))


def selects(name: str, selection: Selection) -> bool:
    """Whether the tool `name` is part of the selection."""
    return name in selection.names or _group(name) in selection.names


def filter_tools(tools: Iterable[dict], selection: Selection | None) -> list[dict]:
    """The tools a client asked for; every tool when no selection was given."""
    if selection is None:
        return list(tools)
    return [tool for tool in tools if selects(tool["name"], selection)]


def unknown_names(selection: Selection, known: Iterable[str]) -> list[str]:
    """Names the client typed that match no tool and no group of this bridge (sorted, for the error text)."""
    names = set(known)
    groups = {_group(n) for n in names}
    return sorted(w for w in selection.asked if w not in names and w not in groups)
