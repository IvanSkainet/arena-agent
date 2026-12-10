"""Name the installed distributions that the MCP SDK pin of requirements.txt would break (#790)."""
# The installers put the SDK into the interpreter that runs the bridge. Another tool in that interpreter can
# need a different `mcp`: serena-agent 1.6.1 requires `mcp==1.28.1`. pip would replace it and only print a
# warning, and the other tool would stop working. The installers run `scripts/mcp_sdk_conflict.py` first
# and leave the SDK out when it names anything.
#
# This module is imported before anything is installed, so it uses the standard library only (and the
# `packaging` that pip carries), and it lives outside `arena.mcp`, whose package imports aiohttp.
#
# A bridge that runs without the SDK (an install that updated itself from a release without it) names
# `--install` in its 503: the same check, and then pip, so the repair cannot break the other tool either.
from __future__ import annotations

import importlib.metadata
import re
import subprocess  # nosec B404 -- pip of this interpreter with an argv list, never a shell string
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

CONFLICT = 3
USAGE = 2
# The report could not be made: there is no pin to check against. Not 0: the installers take 0 for
# "nothing here objects" and install the SDK, and they leave it out for every other code.
NOT_CHECKED = 1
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


def _is_sdk(name: str | None) -> bool:
    """Whether a distribution name is `mcp`; a broken install with no name is not."""
    return re.sub(r"[-_.]+", "-", name or "").lower() == "mcp"


def _on_sdk(requirement_class: Any, text: str) -> Any:
    """The parsed requirement when it is one on `mcp`."""
    try:
        requirement = requirement_class(text)
    except ValueError:
        return None
    return requirement if _is_sdk(requirement.name) else None


def _in_force(requirement: Any, extras: Iterable[str], installed: str | None) -> bool:
    """Whether the requirement applies in this interpreter."""
    marker = requirement.marker
    if marker is None or marker.evaluate({"extra": ""}):
        return True
    # What is left is behind an extra, or for another platform. The metadata does not record which extras
    # were asked for at install time. An extra is taken to be in use when the `mcp` that is installed now
    # is one that it allows: replacing that `mcp` would break what works today. With no `mcp` installed,
    # or with one the extra does not allow, there is nothing working to break.
    if not installed or not requirement.specifier.contains(installed, prereleases=True):
        return False
    return any(marker.evaluate({"extra": extra}) for extra in extras)


def _extras(distribution: Any) -> list[str]:
    """The extras a distribution offers; a stand-in without that metadata offers none."""
    get_all = getattr(distribution.metadata, "get_all", None)
    return list(get_all("Provides-Extra") or ()) if get_all else []


def _requirement_target(requirement: Any, version: str, extras: Iterable[str], installed: str | None) -> str | None:
    """What one requirement line pins the SDK to, or None when it does not conflict with what is installed."""
    # Flat by design: CodeScene counts nested conditionals, and the three checks read in sequence say the
    # same thing as they did inside the loop. Four arguments, at the advisory limit.
    if requirement is None:
        return None
    # A direct-URL requirement (`mcp @ https://...whl`) has an empty specifier, which contains every version:
    # with the URL in the check an incompatible wheel would pass as compatible. An active URL requirement is
    # a conflict; nothing here resolves the URL to a version.
    if requirement.url is None and requirement.specifier.contains(version, prereleases=True):
        return None
    if not _in_force(requirement, extras, installed):
        return None
    return str(requirement) if requirement.url else f"{requirement.name}{requirement.specifier}"


def _excluded(distribution: Any, version: str, installed: str | None) -> set[str]:
    """The lines for one distribution; `version` is the pin and `installed` the `mcp` that is there now."""
    requirement_class = _requirement_class()
    extras = _extras(distribution)
    found = set()
    for text in distribution.requires or ():
        target = _requirement_target(_on_sdk(requirement_class, text), version, extras, installed)
        if target is not None:
            found.add(f"{distribution.metadata['Name']} {distribution.version} requires {target}")
    return found


def conflicts(version: str, distributions: Iterable[Any] | None = None) -> list[str]:
    """One line for each installed distribution whose requirement on `mcp` does not allow `version`."""
    if _requirement_class() is None:
        return []
    present = list(importlib.metadata.distributions() if distributions is None else distributions)
    installed = next((item.version for item in present if _is_sdk(item.metadata["Name"])), None)
    found: set[str] = set()
    for distribution in present:
        found |= _excluded(distribution, version, installed)
    return sorted(found)


def install(pins: Sequence[str]) -> int:
    """Install `pins` into this interpreter with pip, unless an `mcp` pin among them would break another tool here."""
    if not pins:
        print('Nothing to install. Usage: mcp_sdk_conflict.py --install "mcp==<version>" [<requirement> ...]')
        return USAGE
    version = next((found for found in map(pinned_sdk, pins) if found), None)
    if version and _requirement_class() is None:
        print("The check did not run: this interpreter has neither `packaging` nor pip's copy to borrow; nothing was installed.")
        return NOT_CHECKED
    lines = conflicts(version) if version else []
    for line in lines:
        print(line)
    if lines:
        print(f"Nothing was installed: mcp=={version} would replace the SDK that the above needs in {sys.executable}.")
        print("Give the bridge an interpreter of its own (a venv), or remove the other tool, and run this again.")
        return CONFLICT
    command = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--", *pins]
    # nosemgrep: dangerous-subprocess-use-audit, dangerous-subprocess-use-tainted-env-args -- an argv list, no shell; the pins are the caller's arguments
    return subprocess.call(command)  # nosec B603 -- fixed argv # nosemgrep: python_exec_rule-subprocess-call, subprocess-call -- fixed argv, no shell


def report() -> int:
    """Print the conflicts with the pin of the bridge's requirements.txt; without a pin to check against, say so."""
    try:
        version = pinned_sdk(REQUIREMENTS.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as error:
        print(f"The check did not run: {REQUIREMENTS} cannot be read ({error}).")
        return NOT_CHECKED
    if version is None:
        print(f"The check did not run: {REQUIREMENTS} has no `mcp==<version>` line.")
        return NOT_CHECKED
    if _requirement_class() is None:
        print("The check did not run: this interpreter has neither `packaging` nor pip's copy to borrow.")
        return NOT_CHECKED
    lines = conflicts(version)
    for line in lines:
        print(line)
    return CONFLICT if lines else 0


def main(argv: Sequence[str] | None = None) -> int:
    """Report the conflicts, or with `--install <pin>...` install those pins when there are none."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["--install"]:
        return install(arguments[1:])
    if arguments:
        # A misspelled option is not report mode: exiting 0 there would say the check ran when nothing ran.
        print('Unknown arguments. Usage: mcp_sdk_conflict.py --install "mcp==<version>" [<requirement> ...]')
        return USAGE
    return report()


if __name__ == "__main__":
    sys.exit(main())
