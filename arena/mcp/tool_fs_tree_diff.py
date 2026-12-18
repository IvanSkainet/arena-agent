"""MCP filesystem tree and diff tools: fs.tree and fs.diff.

fs.tree — show directory tree structure with optional depth limit and
          glob filter. Returns a text tree like the `tree` command.

fs.diff — compare two text files and return unified diff. Uses Python's
          difflib.unified_diff for output.
"""
from __future__ import annotations

import difflib
import os
from dataclasses import dataclass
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
    if name not in {"fs.tree", "fs.diff"}:
        return None

    if name == "fs.tree":
        return _handle_fs_tree(args, ctx)
    if name == "fs.diff":
        return _handle_fs_diff(args, ctx)
    return None


def _handle_fs_tree(args: dict[str, Any], ctx) -> dict[str, Any]:
    """Show directory tree structure."""
    path_str = os.path.expanduser(args.get("path") or "")
    max_depth = int(args.get("max_depth", 3))
    max_depth = min(max(max_depth, 1), 10)  # clamp 1-10
    show_files = bool(args.get("show_files", True))
    glob_filter = args.get("glob", "")

    path, err = _validate_path(path_str, ctx)
    if err:
        return err
    assert path is not None  # pyrefly 1.2 does not narrow union-of-tuples

    if not path.exists():
        return {"isError": True, "content": [{"type": "text", "text": f"ERROR: path not found: {path}"}]}
    if path.is_file():
        return text_content(f"{path.name}  (file, {path.stat().st_size} bytes)")

    entries: list[str] = []
    _build_tree(path, "", 0, _TreeOptions(max_depth, show_files, glob_filter, ctx), entries)
    if not entries:
        return text_content(f"{path}\n(empty directory)")
    return text_content("\n".join(entries))


_SKIPPED_NAMES = frozenset({"__pycache__", "node_modules", "venv"})


@dataclass(frozen=True)
class _TreeOptions:
    """What one `fs.tree` call asked for, and the bridge context its checks need."""

    max_depth: int
    show_files: bool
    glob_filter: str
    ctx: Any

    def shows(self, item: Path) -> bool:
        """Whether the tree has a line for this entry."""
        if item.name.startswith(".") or item.name in _SKIPPED_NAMES:
            return False
        if item.is_dir():
            return True
        return self.show_files and (not self.glob_filter or item.match(self.glob_filter))

    def closed(self, directory: Path) -> bool:
        """Whether the tree must not go into this directory.

        The starting path was checked, but a directory met on the way need
        not be what its name says: `public` can be a link to `.ssh`, or to
        a place outside the home directory, and `is_dir()` follows links.
        The entry is asked the two questions the starting path was asked,
        about the directory it resolves to.
        """
        try:
            resolved = directory.resolve()
        except (OSError, RuntimeError):
            return True
        if not self.ctx.under_root(resolved, Path.home().resolve()):
            return True
        return fs_policy.refusal(directory, resolved=resolved) is not None


def _visible(dir_path: Path, options: _TreeOptions) -> list[Path] | None:
    """The entries of a directory the tree shows, directories first; None when it cannot be read."""
    try:
        items = sorted(dir_path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError:
        return None
    return [item for item in items if options.shows(item)]


def _label(item: Path, options: _TreeOptions) -> tuple[str, bool]:
    """The text for one entry, and whether the tree goes into it."""
    if not item.is_dir():
        size = item.stat().st_size
        return item.name + (f"  ({_format_size(size)})" if size > 0 else ""), False
    if options.closed(item):
        # Named, so the tree does not pretend it is not there; not entered.
        return item.name + "/  (closed: not listed)", False
    return item.name + "/", True


def _build_tree(dir_path: Path, prefix: str, depth: int, options: _TreeOptions, entries: list[str]) -> None:
    """Recursively build tree lines."""
    if depth >= options.max_depth or len(entries) >= _MAX_TREE_ENTRIES:
        return
    filtered = _visible(dir_path, options) or []
    for i, item in enumerate(filtered):
        is_last = i == len(filtered) - 1
        if len(entries) >= _MAX_TREE_ENTRIES:
            entries.append(prefix + "└── ... (truncated)")
            return
        label, enter = _label(item, options)
        entries.append(prefix + ("└── " if is_last else "├── ") + label)
        if enter:
            _build_tree(item, prefix + ("    " if is_last else "│   "), depth + 1, options, entries)


def _format_size(size: int) -> str:
    """Format file size in human-readable form."""
    if size < 1024:
        return f"{size}B"
    elif size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    else:
        return f"{size / (1024 * 1024):.1f}MB"


def _handle_fs_diff(args: dict[str, Any], ctx) -> dict[str, Any]:
    """Compare two files and return unified diff."""
    # `args.get(k, default)` returns None when the key EXISTS and holds null --
    # the default does not apply. A JSON body of {"path_a": null} therefore
    # reached expanduser() and raised TypeError from inside the handler
    # instead of the "missing path" answer below. `or` covers both shapes.
    path_a_str = os.path.expanduser(args.get("path_a") or args.get("old_path") or "")
    path_b_str = os.path.expanduser(args.get("path_b") or args.get("new_path") or "")

    if not path_a_str or not path_b_str:
        return {"isError": True, "content": [{"type": "text", "text": "ERROR: both 'path_a' and 'path_b' are required"}]}

    path_a, err_a = _validate_path(path_a_str, ctx)
    if err_a:
        return err_a
    path_b, err_b = _validate_path(path_b_str, ctx)
    if err_b:
        return err_b
    assert path_a is not None and path_b is not None

    # Read both files
    try:
        if path_a.stat().st_size > _MAX_DIFF_SIZE or path_b.stat().st_size > _MAX_DIFF_SIZE:
            return {"isError": True, "content": [{"type": "text", "text": f"ERROR: file too large (max {_MAX_DIFF_SIZE // 1024}KB per file)"}]}
    except OSError as e:
        return {"isError": True, "content": [{"type": "text", "text": f"ERROR: {e}"}]}

    try:
        lines_a = path_a.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    except FileNotFoundError:
        return {"isError": True, "content": [{"type": "text", "text": f"ERROR: file not found: {path_a}"}]}
    except PermissionError:
        return {"isError": True, "content": [{"type": "text", "text": f"ERROR: permission denied: {path_a}"}]}

    try:
        lines_b = path_b.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    except FileNotFoundError:
        return {"isError": True, "content": [{"type": "text", "text": f"ERROR: file not found: {path_b}"}]}
    except PermissionError:
        return {"isError": True, "content": [{"type": "text", "text": f"ERROR: permission denied: {path_b}"}]}

    diff = list(difflib.unified_diff(lines_a, lines_b, fromfile=str(path_a), tofile=str(path_b), lineterm=""))

    if not diff:
        return text_content(f"Files are identical:\n  {path_a}\n  {path_b}")

    return text_content("".join(diff))
