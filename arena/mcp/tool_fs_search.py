"""MCP filesystem search tools: fs.search and fs.grep.

fs.search — search file contents by regex pattern, with optional glob filter
            and context lines. Returns matches with file path, line number,
            and matching line content.

fs.grep   — alias for fs.search (same behavior, different name for users
            familiar with grep).
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from arena.mcp import fs_policy
from arena.mcp.tool_utils import text_content

# Safety limits
_MAX_FILES_SCANNED = 500
_MAX_FILE_SIZE = 512 * 1024  # 512 KB per file
_MAX_RESULTS = 200


def _validate_search_path(path: str, ctx) -> tuple[Path | None, dict[str, Any] | None]:
    """Validate that path is inside home and not a blocked file or directory."""
    if not path:
        return None, {"isError": True, "content": [{"type": "text", "text": "ERROR: missing 'path' argument"}]}
    resolved = Path(path).resolve()
    home = Path.home().resolve()
    if not ctx.under_root(resolved, home):
        return None, {"isError": True, "content": [{"type": "text", "text": "BLOCKED: path outside home directory"}]}
    reason = fs_policy.refusal(Path(path), resolved=resolved)
    if reason is not None:
        return None, {"isError": True, "content": [{"type": "text", "text": f"BLOCKED: {reason}"}]}
    return resolved, None


def _readable(fpath: Path, ctx) -> Path | None:
    """The resolved file to open for an entry the walk found; None when it is closed.

    The walk starts inside the home directory, but what it finds need not
    stay there: a link met on the way can point at a listed file, into a
    credential directory, or out of the home directory altogether. Each
    entry is therefore asked the same two questions as the starting path,
    and the answer is about the resolved path, which is the one that is
    then opened. An entry that cannot be resolved (a link to itself) is
    closed too; the walk goes on without it.
    """
    try:
        resolved = fpath.resolve()
    except (OSError, RuntimeError):
        return None
    if not ctx.under_root(resolved, Path.home().resolve()):
        return None
    if fs_policy.refusal(fpath, resolved=resolved) is not None:
        return None
    return resolved


@dataclass
class _Found:
    """What a walk found: the files to search, as (name to show, file to open), and how many it left out."""

    files: list[tuple[Path, Path]] = field(default_factory=list)
    closed: int = 0

    def add(self, fpath: Path, ctx) -> None:
        """Keep the entry when it may be opened and there is room; count it when it is closed."""
        target = _readable(fpath, ctx)
        if target is None:
            self.closed += 1
        elif not self.full:
            self.files.append((fpath, target))

    @property
    def full(self) -> bool:
        """Whether the limit of files to search is reached."""
        return len(self.files) >= _MAX_FILES_SCANNED

    def note(self) -> str:
        """A line for the answer when files were left out, so a search that skipped them does not read as complete."""
        if not self.closed:
            return ""
        return f"\n({self.closed} file(s) were not searched: the sensitive-path rule closes them.)"


def _scan(found: _Found, regex: re.Pattern, request: _Request) -> tuple[list[dict[str, Any]], int]:
    """Search the files that were found; returns the matches and how many files were read."""
    results: list[dict[str, Any]] = []
    scanned = 0
    for shown, target in found.files:
        scanned += 1
        for match in _search_file(target, regex, request.context):
            match["file"] = str(shown)
            results.append(match)
        if len(results) >= request.max_results:
            return results[: request.max_results], scanned
    return results, scanned


def _error(text: str) -> dict[str, Any]:
    """An MCP error result with this text."""
    return {"isError": True, "content": [{"type": "text", "text": text}]}


@dataclass(frozen=True)
class _Request:
    """The arguments of one search call, with their defaults and limits."""

    path: str
    pattern: str
    glob: str
    max_results: int
    context: int
    ignore_case: bool

    @classmethod
    def from_args(cls, args: dict[str, Any]) -> _Request:
        """Read the arguments; `query` and `file_pattern` are the older names of `pattern` and `glob`."""
        return cls(
            path=os.path.expanduser(args.get("path") or ""),
            pattern=args.get("pattern", args.get("query", "")),
            glob=str(args.get("glob") or args.get("file_pattern") or ""),
            max_results=min(int(args.get("max_results", 50)), _MAX_RESULTS),
            context=int(args.get("context", 0)),
            ignore_case=bool(args.get("ignore_case", False)),
        )

    def regex(self) -> re.Pattern:
        """The compiled pattern; raises `re.error` when it is not a regular expression."""
        return re.compile(self.pattern, re.IGNORECASE if self.ignore_case else 0)


def _files_under(path: Path, glob_filter: str, ctx) -> _Found | None:
    """The files to search for a starting path: the file, or what the directory holds; None when it is neither."""
    if path.is_file():
        return _Found(files=[(path, path)])
    if path.is_dir():
        return _collect_files(path, glob_filter, ctx)
    return None


def _rows(match: dict[str, Any]) -> list[str]:
    """The lines of the answer for one match: the context before it, the match, the context after it."""
    shown = [*match.get("context_before", ()), match, *match.get("context_after", ())]
    return [f"{match['file']}:{row['line']}:  {row['text']}" for row in shown]


def handle_fs_search_tool(name: str, args: dict[str, Any], *, ctx) -> dict[str, Any] | None:
    """Handle fs.search and fs.grep MCP tools."""
    if name not in {"fs.search", "fs.grep"}:
        return None

    request = _Request.from_args(args)
    if not request.pattern:
        return _error("ERROR: missing 'pattern' argument")

    path, err = _validate_search_path(request.path, ctx)
    if path is None:
        return err or _error("ERROR: path could not be checked")

    try:
        regex = request.regex()
    except re.error as e:
        return _error(f"ERROR: invalid regex pattern: {e}")

    found = _files_under(path, request.glob, ctx)
    if found is None:
        return _error(f"ERROR: path not found: {path}")

    results, files_scanned = _scan(found, regex, request)
    lines = [f"No matches found for '{request.pattern}' in {path}"]
    if results:
        lines = [f"Found {len(results)} match(es) for '{request.pattern}' in {path} ({files_scanned} files scanned):\n"]
    for match in results:
        lines.extend(_rows(match))
    return text_content("\n".join(lines) + found.note())


_SKIPPED_DIRS = frozenset({"__pycache__", "node_modules", "venv"})


def _collect_files(root: Path, glob_filter: str, ctx) -> _Found:
    """Collect the files under root that may be opened, optionally filtered by glob pattern.

    The limit counts files that will be searched. Files the rule closes
    are counted apart and take none of the room, so a directory full of
    them cannot crowd out the files after it.
    """
    found = _Found()
    for fpath in _matching(root, glob_filter) if glob_filter else _walked(root):
        if found.full:
            break
        found.add(fpath, ctx)
    return found


def _matching(root: Path, glob_filter: str) -> Iterator[Path]:
    """The files under root whose name matches the pattern, in order."""
    return (fpath for fpath in sorted(root.rglob(glob_filter)) if fpath.is_file())


def _entered(name: str) -> bool:
    """Whether the walk goes into a directory of this name: not hidden ones, not common junk."""
    return not name.startswith(".") and name not in _SKIPPED_DIRS


def _walked(root: Path) -> Iterator[Path]:
    """The files under root, in the order the walk meets them."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if _entered(name)]
        yield from (Path(dirpath) / fname for fname in sorted(filenames))


def _search_file(fpath: Path, regex: re.Pattern, context_lines: int) -> list[dict[str, Any]]:
    """Search a single file for regex matches. Returns list of match dicts."""
    results = []
    try:
        if fpath.stat().st_size > _MAX_FILE_SIZE:
            return results
        content = fpath.read_text(encoding="utf-8", errors="replace")
    except (PermissionError, OSError):
        return results

    lines = content.split("\n")
    for i, line in enumerate(lines, start=1):
        if regex.search(line):
            match: dict[str, Any] = {"file": str(fpath), "line": i, "text": line.rstrip()}
            if context_lines > 0:
                match["context_before"] = [
                    {"line": j, "text": lines[j - 1].rstrip()}
                    for j in range(max(1, i - context_lines), i)
                ]
                match["context_after"] = [
                    {"line": j, "text": lines[j - 1].rstrip()}
                    for j in range(i + 1, min(len(lines) + 1, i + 1 + context_lines))
                ]
            results.append(match)
    return results
