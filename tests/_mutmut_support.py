"""#636, #655: stand-ins for mutmut shared by the tests of the mutation gate and of the sweep."""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import mutation_gate  # noqa: E402 -- needs the path line above
import mutation_sweep  # noqa: E402 -- same

SOURCE = "pkg.py"
TESTS = ("test_pkg.py",)
ORIGINAL = "VALUE = 1\n"


class Mutmut:
    """Stands in for `run_group` in a script: keeps the command and plays mutmut's part."""

    def __init__(self, part=None, printed: str = ""):
        """`part` is what mutmut does when it is run; `printed` is what it prints."""
        self.commands: list[list[str]] = []
        self.part = part
        self.printed = printed
        self.status = 0

    def group(self, argv, _cwd, _limit):
        """What `run_group` gives: the exit status and what was printed."""
        self.commands.append(list(argv))
        if self.part is not None:
            self.part()
        return self.status, self.printed

    def runner(self) -> str:
        (command,) = self.commands
        return command[command.index("--runner") + 1]


def stand_in_checkout(tmp_path, monkeypatch):
    """Make a checkout with one source file and one test, and point both scripts at it."""
    (tmp_path / SOURCE).write_text(ORIGINAL, encoding="utf-8")
    (tmp_path / TESTS[0]).write_text("def test_it():\n    assert True\n", encoding="utf-8")
    for script in (mutation_gate, mutation_sweep):
        monkeypatch.setattr(script, "ROOT", tmp_path)
        monkeypatch.setattr(script, "CACHE", tmp_path / ".mutmut-cache")
    return tmp_path


def results(root: Path, **statuses: int):
    """What mutmut leaves behind: one row per mutant with its status."""
    def write():
        con = sqlite3.connect(root / ".mutmut-cache")
        con.execute("create table Mutant (status text)")
        for status, count in statuses.items():
            con.executemany("insert into Mutant values (?)", [(status,)] * count)
        con.commit()
        con.close()
    return write


def play(monkeypatch, script, part=None, printed: str = "") -> Mutmut:
    mutmut = Mutmut(part, printed)
    monkeypatch.setattr(script, "run_group", mutmut.group)
    return mutmut


POSIX = pytest.mark.skipif(not hasattr(os, "killpg"), reason="process groups: POSIX only")

# A stand-in for the mutmut executable. Like mutmut it leaves the work to
# another process, which keeps writing a mutant into the source file.
WORKER = """
import pathlib, sys, time
pathlib.Path("worker-started").write_text("yes")
while True:
    pathlib.Path(sys.argv[1]).write_text("VALUE = 2\\n")
    time.sleep(0.01)
"""
HANGS_WITH_A_WORKER = f"""
subprocess.Popen([sys.executable, "-c", {WORKER!r}, {SOURCE!r}])
time.sleep(60)
"""
PRINTS_AND_EXITS = """
print("to stdout")
print("to stderr", file=sys.stderr)
sys.exit(6)
"""


MUTATES_AND_EXITS = f"""
pathlib.Path({SOURCE!r}).write_text("VALUE = 2\\n")
"""


def mutmut_on_path(checkout, monkeypatch):
    """Give a function that puts an executable called `mutmut` first on PATH; it records its group and plays `part`."""
    def install(part: str):
        bin_dir = checkout / "bin"
        bin_dir.mkdir()
        (bin_dir / "mutmut.py").write_text(
            "import os, pathlib, subprocess, sys, time\n"
            f"pathlib.Path('group').write_text(str(os.getpgid(0)))\n{part}", encoding="utf-8")
        launcher = bin_dir / "mutmut"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{bin_dir / "mutmut.py"}"\n', encoding="utf-8")
        launcher.chmod(0o700)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return install
