"""Architecture regression tests for the modular v3 bridge layout."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ARENA = ROOT / "arena"
MAX_RUNTIME_LINES = 1000
# Modules under `arena/` that may be longer than MAX_RUNTIME_LINES. Empty since
# #757, where the limit went from 600 to 1000 lines by the owner's decision and
# every former entry came under it. An entry is a `Path` relative to the
# repository with a comment that says why the file cannot be split.
# `arena/input_helper/helper_server.py` stays one file whatever its length: it
# is started as `python helper_server.py` outside the package and cannot import
# a sibling module. If it passes the limit, it gets an entry, not a split.
LINE_ALLOWLIST: set[Path] = set()
MAX_UNIFIED_BRIDGE_LINES = 150


def _py_files() -> list[Path]:
    return [p for p in ARENA.rglob("*.py") if "__pycache__" not in p.parts]


def _line_count(path: Path) -> int:
    return sum(1 for _ in path.open(encoding="utf-8"))


def test_unified_bridge_is_thin_entrypoint():
    assert _line_count(ROOT / "unified_bridge.py") <= MAX_UNIFIED_BRIDGE_LINES


def test_arena_modules_do_not_import_unified_bridge():
    offenders: list[str] = []
    for path in _py_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import) and any(alias.name == "unified_bridge" for alias in node.names):
                offenders.append(str(path.relative_to(ROOT)))
            elif isinstance(node, ast.ImportFrom) and node.module == "unified_bridge":
                offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def modules_over(limit: int, allowlist: set[Path]) -> list[tuple[str, int]]:
    """Modules under `arena/` with more than `limit` lines that `allowlist` does not name."""
    offenders = []
    for path in _py_files():
        rel = path.relative_to(ROOT)
        if rel in allowlist:
            continue
        lines = _line_count(path)
        if lines > limit:
            offenders.append((str(rel), lines))
    return offenders


def test_runtime_modules_stay_below_mini_monolith_threshold():
    assert modules_over(MAX_RUNTIME_LINES, LINE_ALLOWLIST) == []


def stale_allowlist_entries(allowlist: set[Path], limit: int) -> list[str]:
    """Entries that no longer need the exception: the file is gone, or it is within the limit."""
    stale = []
    for rel in sorted(allowlist):
        path = ROOT / rel
        if not path.is_file() or _line_count(path) <= limit:
            stale.append(rel.as_posix())
    return stale


def test_the_allowlist_holds_only_modules_that_are_over_the_limit():
    assert stale_allowlist_entries(LINE_ALLOWLIST, MAX_RUNTIME_LINES) == []


def _longest_module() -> tuple[Path, int]:
    longest = max((p.relative_to(ROOT) for p in _py_files()), key=lambda rel: _line_count(ROOT / rel))
    return longest, _line_count(ROOT / longest)


def test_a_module_over_the_limit_is_an_offender_unless_the_allowlist_names_it():
    longest, lines = _longest_module()
    assert (str(longest), lines) in modules_over(lines - 1, set())
    assert modules_over(lines, set()) == []
    assert modules_over(lines - 1, {longest}) == [
        found for found in modules_over(lines - 1, set()) if found[0] != str(longest)]


@pytest.mark.parametrize("entry", [Path("arena/__init__.py"), Path("arena/no_such_module.py")])
def test_an_allowlist_entry_within_the_limit_or_without_a_file_is_reported(entry: Path):
    assert stale_allowlist_entries({entry}, MAX_RUNTIME_LINES) == [entry.as_posix()]


def test_an_allowlist_entry_is_stale_from_the_line_count_of_the_limit_down():
    longest, lines = _longest_module()
    assert stale_allowlist_entries({longest}, lines - 1) == []
    assert stale_allowlist_entries({longest}, lines) == [longest.as_posix()]


def test_core_modular_directories_exist():
    expected = [
        "contexts",
        "route_registry",
        "wiring",
        "runtime_deps",
        "browser",
        "desktop",
        "service",
        "system",
        "memory",
        "observability",
        "mcp",
    ]
    missing = [name for name in expected if not (ARENA / name).is_dir()]
    assert missing == []
