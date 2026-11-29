"""#639: walking the checkout survives a directory that another worker removes meanwhile."""
from __future__ import annotations

import importlib.util
import re
import shutil
import sys
from pathlib import Path

import pytest

from tests._tree_walk import files_under

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """One file at the top, and three directories with a file each."""
    (tmp_path / "first.py").write_text("first_name = 1\n", encoding="utf-8")
    for folder in ("gone", "kept", ".git"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "inside.py").write_text(f"{folder.strip('.')}_name = 1\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def ratchet(tree: Path, monkeypatch):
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


def test_no_test_or_script_walks_the_checkout_root_with_rglob():
    """`arena/` and other fixed subtrees may be globbed; the root is where other workers write."""
    root_walk = re.compile(r"\b(?:ROOT|REPO|REPO_ROOT)\.rglob\(")
    found = []
    for folder in ("tests", "scripts"):
        for path in sorted((REPO / folder).glob("*.py")):
            if path.name == Path(__file__).name:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if root_walk.search(line):
                    found.append(f"{folder}/{path.name}:{number}")
    assert not found, f"walk the checkout with tests._tree_walk.files_under or os.walk instead: {found}"
