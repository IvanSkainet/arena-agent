"""#451: every bin/ entrypoint with a shebang is committed as executable (100755).

The release ZIP and a fresh clone keep the git mode, so a 100644 entrypoint
makes exec.exec fail with PermissionError (#419).
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tests._git_budget import git_timeout

ROOT = Path(__file__).resolve().parents[1]


def _tracked_bin_files() -> list[tuple[str, str]]:
    # Only a tree with no .git at all (a plain copy or a release ZIP) is skipped.
    # Any git failure in a real checkout -- a timeout, a broken index -- fails the test.
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    # Resolve git to an absolute path so the call does not depend on PATH order.
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    # Fixed argv list, no shell: nothing in the command comes from input.
    out = subprocess.run(  # nosec B603 - fixed argv, absolute git path
        [git, "ls-files", "-s", "bin"],
        cwd=ROOT, capture_output=True, text=True, check=True, timeout=git_timeout(),
    ).stdout
    rows = []
    for line in out.splitlines():
        meta, path = line.split("\t", 1)
        rows.append((meta.split()[0], path))
    if not rows:
        pytest.skip("no tracked bin/ files")
    return rows


def test_shebang_entrypoints_are_committed_executable():
    missing = []
    for mode, path in _tracked_bin_files():
        head = (ROOT / path).read_bytes()[:2]
        if head == b"#!" and mode != "100755":
            missing.append(f"{path} ({mode})")
    assert not missing, "bin/ entrypoints without the executable bit: " + ", ".join(missing)
