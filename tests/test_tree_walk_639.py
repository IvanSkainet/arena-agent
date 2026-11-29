"""#639: walking the checkout survives a directory that another worker removes meanwhile."""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import sys
import threading
from pathlib import Path

import pytest

from tests._threads import THREAD_BUDGET_S
from tests._tree_walk import files_under, gone_or_raise, gone_soon

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(name="tree")
def _tree(tmp_path: Path) -> Path:
    """One file at the top, and three directories with a file each."""
    (tmp_path / "first.py").write_text("first_name = 1\n", encoding="utf-8")
    for folder in ("gone", "kept", ".git"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "inside.py").write_text(f"{folder.strip('.')}_name = 1\n", encoding="utf-8")
    return tmp_path


@pytest.fixture(name="ratchet")
def _ratchet(tree: Path, monkeypatch):
    spec = importlib.util.spec_from_file_location("dead_ratchet_639", REPO / "scripts" / "dead_code_ratchet.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tree)
    return module


def _names(paths, root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in paths)


def test_the_walk_gives_every_file_and_stays_out_of_git(tree):
    assert _names(files_under(tree), tree) == ["first.py", "gone/inside.py", "kept/inside.py"]


def test_the_walk_enters_what_it_is_not_told_to_skip(tree):
    assert ".git/inside.py" in _names(files_under(tree, skip=frozenset()), tree)


def test_the_walk_stays_out_of_the_directory_hypothesis_writes_to(tree):
    (tree / ".hypothesis" / "tmp").mkdir(parents=True)
    (tree / ".hypothesis" / "tmp" / "scratch.py").write_text("", encoding="utf-8")
    assert _names(files_under(tree), tree) == ["first.py", "gone/inside.py", "kept/inside.py"]


def _unreadable(folder: Path, monkeypatch) -> None:
    """Make listing `folder` fail the way a directory without read permission does."""
    real_scandir = os.scandir

    def scandir(path):
        if Path(path) == folder:
            raise PermissionError(f"not allowed to list {path}")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)


def test_a_directory_that_cannot_be_read_stops_the_walk(tree, monkeypatch):
    """Passing over it would make an incomplete walk look like a complete one."""
    _unreadable(tree / "kept", monkeypatch)
    with pytest.raises(PermissionError):
        list(files_under(tree))


def test_a_directory_that_cannot_be_read_stops_the_ratchet(ratchet, tree, monkeypatch):
    _unreadable(tree / "kept", monkeypatch)
    with pytest.raises(PermissionError):
        ratchet.identifier_counts()


def _handlers(ratchet) -> list:
    """The walk's handler and the ratchet's copy of it: a script cannot import from tests."""
    return [gone_or_raise, ratchet._gone_or_raise]


def test_only_a_missing_directory_is_passed_over(ratchet):
    for handler in _handlers(ratchet):
        assert handler(FileNotFoundError("gone")) is None
        for error in (PermissionError("denied"), NotADirectoryError("a file now"), OSError("input/output error")):
            with pytest.raises(type(error)):
                handler(error)


def test_access_denied_for_a_directory_that_is_gone_is_passed_over(ratchet, tmp_path):
    """What Windows can answer for a directory another process is removing."""
    for handler in _handlers(ratchet):
        assert handler(PermissionError(13, "Access is denied", str(tmp_path / "removed"))) is None


def test_access_denied_for_a_directory_that_stays_stops_the_walk(ratchet, tmp_path):
    for handler in _handlers(ratchet):
        with pytest.raises(PermissionError):
            handler(PermissionError(13, "Access is denied", str(tmp_path)))


def test_a_directory_that_cannot_be_looked_at_is_not_taken_for_a_removed_one(ratchet, tmp_path, monkeypatch):
    """An ancestor without search permission: listing fails, and so does asking whether the path exists."""
    hidden = str(tmp_path / "behind-a-closed-door")

    def lstat(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(os, "lstat", lstat)
    assert gone_soon(hidden, patience=0.05) is False
    assert ratchet._gone_soon(hidden, patience=0.05) is False
    for handler in _handlers(ratchet):
        with pytest.raises(PermissionError):
            handler(PermissionError(13, "Permission denied", hidden))


def test_a_directory_on_its_way_out_is_waited_for(tmp_path):
    leaving = tmp_path / "leaving"
    leaving.mkdir()
    removal = threading.Timer(0.1, leaving.rmdir)
    removal.start()
    try:
        assert gone_soon(str(leaving), patience=THREAD_BUDGET_S) is True
    finally:
        removal.join(THREAD_BUDGET_S)


def test_a_directory_that_stays_is_not_reported_gone(tmp_path):
    assert gone_soon(str(tmp_path), patience=0.05) is False
    assert gone_soon(None) is False


def test_a_directory_removed_during_the_walk_is_passed_over(tree):
    walk = files_under(tree)
    assert next(walk).name == "first.py"       # the top is listed; no directory is open yet
    shutil.rmtree(tree / "gone")
    assert _names(walk, tree) == ["kept/inside.py"]


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="pathlib passes over a removed directory from Python 3.12")
def test_rglob_is_what_fails_when_a_directory_is_removed_during_the_walk(tree):
    """The failure of #639, made on purpose: this is why the walks do not use rglob."""
    walk = tree.rglob("*")
    inside = next(path for path in walk if path.name == "inside.py")   # one directory is being read
    for other in ("gone", "kept", ".git"):                             # the others are listed, not yet opened
        if other != inside.parent.name:
            shutil.rmtree(tree / other)
    with pytest.raises(FileNotFoundError):
        list(walk)


def test_the_ratchet_reads_reference_files_and_stays_out_of_skipped_directories(ratchet, tree):
    (tree / ".hypothesis").mkdir()
    (tree / ".hypothesis" / "notes.md").write_text("hypothesis_name\n", encoding="utf-8")
    (tree / "kept" / "picture.png").write_bytes(b"png_name")
    (tree / "kept" / "page.html").write_text("html_name\n", encoding="utf-8")
    (tree / "node_modules.json").write_text('"skipped_by_its_name"\n', encoding="utf-8")

    assert _names(ratchet.reference_files(), tree) == ["first.py", "gone/inside.py", "kept/inside.py", "kept/page.html"]
    counts = ratchet.identifier_counts()
    assert counts["first_name"] == 1
    assert counts["html_name"] == 1
    assert counts["git_name"] == 0
    assert counts["hypothesis_name"] == 0
    assert counts["png_name"] == 0
    assert counts["skipped_by_its_name"] == 0


def test_the_ratchet_passes_over_a_directory_removed_during_its_walk(ratchet, tree):
    walk = ratchet.reference_files()
    assert next(walk).name == "first.py"
    shutil.rmtree(tree / "gone")
    assert _names(walk, tree) == ["kept/inside.py"]


def test_the_ratchet_does_not_enter_the_directory_hypothesis_writes_to():
    spec = importlib.util.spec_from_file_location("dead_ratchet_639b", REPO / "scripts" / "dead_code_ratchet.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert "/.hypothesis/" in module.SKIP_DIR_PARTS


ROOT_WALK = re.compile(r"\b(?:ROOT|REPO|REPO_ROOT)\.rglob\(")


def _root_walks(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    where = path.relative_to(REPO).as_posix() if path.is_relative_to(REPO) else path.name
    return [f"{where}:{number}" for number, line in enumerate(lines, 1) if ROOT_WALK.search(line)]


def _python_files(checkout: Path) -> list[Path]:
    return [path for folder in ("tests", "scripts") for path in sorted(files_under(checkout / folder)) if path.suffix == ".py"]


def test_the_search_reads_python_files_at_any_depth_below_tests_and_scripts(tmp_path):
    for place in ("tests/test_top.py", "tests/below/deeper/helper.py", "scripts/tool.py", "scripts/notes.md", "arena/code.py"):
        (tmp_path / place).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / place).write_text("", encoding="utf-8")
    assert _names(_python_files(tmp_path), tmp_path) == ["scripts/tool.py", "tests/below/deeper/helper.py", "tests/test_top.py"]


def test_the_search_for_root_walks_finds_one_and_names_its_line(tmp_path):
    script = tmp_path / "walker.py"
    script.write_text("ROOT = 1\nfor path in ROOT.rglob('*.py'):\n    pass\nfor path in SCAN_ROOT.rglob('*.py'):\n    pass\n", encoding="utf-8")
    assert _root_walks(script) == ["walker.py:2"]


def test_no_test_or_script_walks_the_checkout_root_with_rglob():
    """`arena/` and other fixed subtrees may be globbed; the root is where other workers write."""
    # This finds a call written on one line through the names ROOT, REPO or
    # REPO_ROOT, in any directory below tests/ and scripts/. It does not find
    # the root under another name, or a call split over lines.
    this_file = Path(__file__).resolve()
    files = [path for path in _python_files(REPO) if path.resolve() != this_file]
    assert len(files) > 100
    found = [place for path in files for place in _root_walks(path)]
    assert not found, f"walk the checkout with tests._tree_walk.files_under or os.walk instead: {found}"
