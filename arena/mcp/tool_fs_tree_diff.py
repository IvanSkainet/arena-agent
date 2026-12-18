"""MCP filesystem tree and diff tools: fs.tree and fs.diff.

fs.tree — show directory tree structure with optional depth limit and
          glob filter. Returns a text tree like the `tree` command.

fs.diff — compare two text files and return unified diff. Uses Python's
          difflib.unified_diff for output.
"""
from __future__ import annotations

import difflib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from arena.files.sandbox import SENSITIVE_FILE_BASENAMES
from arena.mcp import fs_policy
from arena.mcp.tool_utils import text_content

_MCP_BLOCKED_FILES = SENSITIVE_FILE_BASENAMES

# Safety limits
_MAX_TREE_ENTRIES = 1000
_MAX_DIFF_SIZE = 512 * 1024  # 512 KB per file for diff


def _validate_path(path_str: str, ctx) -> tuple[Path | None, dict[str, Any] | None]:
    """Validate that path is inside home and not a blocked file."""
    if not path_str:
        return None, {"isError": True, "content": [{"type": "text", "text": "ERROR: missing 'path' argument"}]}
    if Path(path_str).name in _MCP_BLOCKED_FILES:
        return None, {"isError": True, "content": [{"type": "text", "text": f"BLOCKED: accessing {Path(path_str).name} is not allowed"}]}
    resolved = Path(path_str).resolve()
    home = Path.home().resolve()
    if not ctx.under_root(resolved, home):
        return None, {"isError": True, "content": [{"type": "text", "text": "BLOCKED: path outside home directory"}]}
    reason = fs_policy.refusal(Path(path_str), resolved=resolved)
    if reason is not None:
        return None, {"isError": True, "content": [{"type": "text", "text": f"BLOCKED: {reason}"}]}
    return resolved, None


def handle_fs_tree_diff_tool(name: str, args: dict[str, Any], *, ctx) -> dict[str, Any] | None:
    """Handle fs.tree and fs.diff MCP tools."""
    if name == "fs.tree":
        return _handle_fs_tree(args, ctx)
    if name == "fs.diff":
        return _handle_fs_diff(args, ctx)
    return None


def _error(text: str) -> dict[str, Any]:
    """An MCP error result with this text."""
    return {"isError": True, "content": [{"type": "text", "text": text}]}


def _handle_fs_tree(args: dict[str, Any], ctx) -> dict[str, Any]:
    """Show directory tree structure."""
    path, err = _validate_path(os.path.expanduser(args.get("path") or ""), ctx)
    if path is None:
        return err or _error("ERROR: path could not be checked")

    if not path.exists():
        return _error(f"ERROR: path not found: {path}")
    if path.is_file():
        return text_content(f"{path.name}  (file, {path.stat().st_size} bytes)")

    walk = _TreeWalk.from_args(args, ctx)
    _build_tree(path, "", 0, walk)
    if not walk.lines:
        return text_content(f"{path}\n(empty directory)")
    return text_content("\n".join(walk.lines))


_SKIPPED_NAMES = frozenset({"__pycache__", "node_modules", "venv"})
_LAST = ("└── ", "    ")
_MIDDLE = ("├── ", "│   ")


@dataclass(frozen=True)
class _TreeWalk:
    """One `fs.tree` call: what it asked for, the bridge context its checks need, and the lines so far."""

    max_depth: int
    show_files: bool
    glob_filter: str
    ctx: Any
    lines: list[str] = field(default_factory=list)

    @classmethod
    def from_args(cls, args: dict[str, Any], ctx) -> _TreeWalk:
        """Read the arguments of the call; the depth is kept between 1 and 10."""
        max_depth = min(max(int(args.get("max_depth", 3)), 1), 10)
        return cls(max_depth, bool(args.get("show_files", True)), args.get("glob", ""), ctx)

    @property
    def full(self) -> bool:
        """Whether the tree has reached its limit of lines."""
        return len(self.lines) >= _MAX_TREE_ENTRIES

    def shows(self, item: Path) -> bool:
        """Whether the tree has a line for this entry."""
        if _skipped(item.name):
            return False
        if item.is_dir():
            return True
        return self.show_files and (not self.glob_filter or item.match(self.glob_filter))

    def closed(self, directory: Path) -> bool:
        """Whether the tree must not go into this directory: `is_dir()` follows links, so the target is asked."""
        # The starting path was checked, but a directory met on the way need
        # not be what its name says: `public` can be a link to `.ssh`, or to
        # a place outside the home directory. The entry is asked the two
        # questions the starting path was asked, about what it resolves to.
        try:
            resolved = directory.resolve()
        except (OSError, RuntimeError):
            return True
        if not self.ctx.under_root(resolved, Path.home().resolve()):
            return True
        return fs_policy.refusal(directory, resolved=resolved) is not None


def _skipped(name: str) -> bool:
    """Whether the tree leaves this name out: hidden entries and common junk."""
    return name.startswith(".") or name in _SKIPPED_NAMES


def _visible(dir_path: Path, walk: _TreeWalk) -> list[Path]:
    """The entries of a directory the tree shows, directories first; none when it cannot be read."""
    try:
        items = sorted(dir_path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError:
        return []
    return [item for item in items if walk.shows(item)]


def _label(item: Path, walk: _TreeWalk) -> tuple[str, bool]:
    """The text for one entry, and whether the tree goes into it."""
    if not item.is_dir():
        size = item.stat().st_size
        return item.name + (f"  ({_format_size(size)})" if size > 0 else ""), False
    if walk.closed(item):
        # Named, so the tree does not pretend it is not there; not entered.
        return item.name + "/  (closed: not listed)", False
    return item.name + "/", True


def _build_tree(dir_path: Path, prefix: str, depth: int, walk: _TreeWalk) -> None:
    """Recursively build tree lines."""
    if depth >= walk.max_depth or walk.full:
        return
    shown = _visible(dir_path, walk)
    for i, item in enumerate(shown):
        if walk.full:
            walk.lines.append(prefix + "└── ... (truncated)")
            return
        connector, indent = _LAST if i == len(shown) - 1 else _MIDDLE
        label, enter = _label(item, walk)
        walk.lines.append(prefix + connector + label)
        if enter:
            _build_tree(item, prefix + indent, depth + 1, walk)


def _format_size(size: int) -> str:
    """Format file size in human-readable form."""
    if size < 1024:
        return f"{size}B"
    elif size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    else:
        return f"{size / (1024 * 1024):.1f}MB"


def _named(args: dict[str, Any], *keys: str) -> str:
    """The first of these arguments that has a value, with `~` expanded; empty when none has."""
    # `args.get(k, default)` returns None when the key EXISTS and holds null --
    # the default does not apply. A JSON body of {"path_a": null} therefore
    # reached expanduser() and raised TypeError from inside the handler
    # instead of the "missing path" answer. Testing the value covers both.
    for key in keys:
        if args.get(key):
            return os.path.expanduser(args[key])
    return ""


def _too_large(paths: list[Path]) -> dict[str, Any] | None:
    """The refusal for a file above the size limit, or for one that cannot be measured."""
    try:
        if any(path.stat().st_size > _MAX_DIFF_SIZE for path in paths):
            return _error(f"ERROR: file too large (max {_MAX_DIFF_SIZE // 1024}KB per file)")
    except OSError as e:
        return _error(f"ERROR: {e}")
    return None


def _read_lines(path: Path) -> tuple[list[str], dict[str, Any] | None]:
    """The lines of one side of the diff, or why it cannot be read."""
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True), None
    except FileNotFoundError:
        return [], _error(f"ERROR: file not found: {path}")
    except PermissionError:
        return [], _error(f"ERROR: permission denied: {path}")


def _handle_fs_diff(args: dict[str, Any], ctx) -> dict[str, Any]:
    """Compare two files and return unified diff."""
    names = [_named(args, "path_a", "old_path"), _named(args, "path_b", "new_path")]
    if not all(names):
        return _error("ERROR: both 'path_a' and 'path_b' are required")

    paths: list[Path] = []
    for name in names:
        path, err = _validate_path(name, ctx)
        if path is None:
            return err or _error("ERROR: path could not be checked")
        paths.append(path)

    err = _too_large(paths)
    if err:
        return err

    sides: list[list[str]] = []
    for path in paths:
        lines, err = _read_lines(path)
        if err:
            return err
        sides.append(lines)

    diff = list(difflib.unified_diff(sides[0], sides[1], fromfile=str(paths[0]), tofile=str(paths[1]), lineterm=""))
    if not diff:
        return text_content(f"Files are identical:\n  {paths[0]}\n  {paths[1]}")
    return text_content("".join(diff))
