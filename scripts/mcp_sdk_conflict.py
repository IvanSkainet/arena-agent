#!/usr/bin/env python3
"""Name the installed distributions that the MCP SDK pin of requirements.txt would break (#790)."""
# The installers put the SDK into the interpreter that runs the bridge. Another tool in that interpreter can
# need a different `mcp`: serena-agent 1.6.1 requires `mcp==1.28.1`. pip would replace it and only print a
# warning, and the other tool would stop working. The installers run this script first and leave the SDK out
# when it names anything.
#
#     python scripts/mcp_sdk_conflict.py
#
# It reads the pin from the requirements.txt next to this directory and prints one line per distribution.
# Exit 3: there is at least one. Exit 0: none, or it cannot be told. Standard library only, because it runs
# before anything is installed.
from __future__ import annotations

import importlib.metadata
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

CONFLICT = 3
REQUIREMENTS = Path(__file__).resolve().parents[1] / "requirements.txt"
_PIN = re.compile(r"^mcp==([^\s#;]+)", re.MULTILINE)


def _requirement_class() -> Any:
    """The parser of requirement strings: `packaging`, or the copy that pip carries."""
    try:
        from packaging.requirements import Requirement
    except ImportError:
        try:
            from pip._vendor.packaging.requirements import Requirement
        except ImportError:
            return None
    return Requirement


def pinned_sdk(text: str) -> str | None:
    """The version that the `mcp==` line of a requirements file names."""
    found = _PIN.search(text)
    return found.group(1) if found else None


def _excludes(requirement_class: Any, text: str, version: str) -> str | None:
    """The requirement, when it is a requirement on `mcp` that applies here and does not allow `version`."""
    try:
        requirement = requirement_class(text)
    except ValueError:
        return None
    if re.sub(r"[-_.]+", "-", requirement.name).lower() != "mcp":
        return None
    if requirement.marker is not None and not requirement.marker.evaluate({"extra": ""}):
        return None
    if requirement.specifier.contains(version, prereleases=True):
        return None
    return f"{requirement.name}{requirement.specifier}"


def conflicts(version: str, distributions: Iterable[Any] | None = None) -> list[str]:
    """One line for each installed distribution whose requirement on `mcp` does not allow `version`."""
    requirement_class = _requirement_class()
    if requirement_class is None:
        return []
    found = set()
    for distribution in importlib.metadata.distributions() if distributions is None else distributions:
        for text in distribution.requires or ():
            excluded = _excludes(requirement_class, text, version)
            if excluded:
                found.add(f"{distribution.metadata['Name']} {distribution.version} requires {excluded}")
    return sorted(found)


def main() -> int:
    """Print the conflicts with the pin of the bridge's requirements.txt."""
    try:
        version = pinned_sdk(REQUIREMENTS.read_text(encoding="utf-8"))
    except OSError:
        return 0
    lines = conflicts(version) if version else []
    for line in lines:
        print(line)
    return CONFLICT if lines else 0


if __name__ == "__main__":
    raise SystemExit(main())
