"""#636: what the gate hands to mutmut, and what it does when mutmut goes wrong."""
from __future__ import annotations

import sqlite3
import subprocess  # nosec B404 -- only its TimeoutExpired is used; nothing is run
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import mutation_cache  # noqa: E402 -- needs the path line above
import mutation_gate  # noqa: E402 -- same
import mutation_sweep  # noqa: E402 -- same

SOURCE = "pkg.py"
TESTS = ("test_pkg.py",)
ORIGINAL = "VALUE = 1\n"


class _Mutmut:
    """Stands in for the `subprocess` module of a script: keeps the command and plays mutmut's part."""

    TimeoutExpired = subprocess.TimeoutExpired

    def __init__(self, part=None, printed: str = ""):
        self.commands: list[list[str]] = []
        self.part = part
        self.printed = printed

    def run(self, argv, **_kwargs):
        self.commands.append(list(argv))
        if self.part is not None:
            self.part()
        return SimpleNamespace(stdout=self.printed, stderr="", returncode=0)

    def runner(self) -> str:
        (command,) = self.commands
        return command[command.index("--runner") + 1]


@pytest.fixture(name="checkout")
def _checkout(tmp_path, monkeypatch):
    """A stand-in checkout with one source file and one test; both scripts are pointed at it."""
    (tmp_path / SOURCE).write_text(ORIGINAL, encoding="utf-8")
    (tmp_path / TESTS[0]).write_text("def test_it():\n    assert True\n", encoding="utf-8")
    for script in (mutation_gate, mutation_sweep):
        monkeypatch.setattr(script, "ROOT", tmp_path)
        monkeypatch.setattr(script, "CACHE", tmp_path / ".mutmut-cache")
    return tmp_path


def _results(root: Path, **statuses: int):
    """What mutmut leaves behind: one row per mutant with its status."""
    def write():
        con = sqlite3.connect(root / ".mutmut-cache")
        con.execute("create table Mutant (status text)")
        for status, count in statuses.items():
            con.executemany("insert into Mutant values (?)", [(status,)] * count)
        con.commit()
        con.close()
    return write


def _play(monkeypatch, script, part=None, printed: str = "") -> _Mutmut:
    mutmut = _Mutmut(part, printed)
    monkeypatch.setattr(script, "subprocess", mutmut)
    return mutmut


def test_the_gate_hands_mutmut_the_runner_with_its_arguments_and_the_tests(checkout, monkeypatch):
    mutmut = _play(monkeypatch, mutation_gate, _results(checkout, ok_killed=1))
    mutation_gate._run_one(SOURCE, TESTS)
    assert mutmut.runner() == 'python3 scripts/mutation_runner.py -x -q -o addopts="" -p no:randomly test_pkg.py'
    assert mutmut.commands[0][:4] == ["mutmut", "run", "--paths-to-mutate", SOURCE]


def test_the_sweep_hands_mutmut_the_runner_with_its_arguments_and_the_tests(checkout, monkeypatch):
    mutmut = _play(monkeypatch, mutation_sweep, _results(checkout, ok_killed=1))
    mutation_sweep._run_one(SOURCE, TESTS, timeout=5, curated=True)
    assert mutmut.runner().startswith("python3 scripts/mutation_runner.py -x -q --no-cov -p no:randomly test_pkg.py")


def test_the_gate_counts_survivors_and_every_mutant(checkout, monkeypatch):
    _play(monkeypatch, mutation_gate, _results(checkout, ok_killed=3, bad_survived=1, bad_timeout=1))
    assert mutation_gate._run_one(SOURCE, TESTS) == (1, 5)


def test_tests_that_fail_on_the_unchanged_file_stop_the_gate(checkout, monkeypatch, capsys):
    """With a runner that calls every failure "caught", broken tests would catch every mutant."""
    printed = "RuntimeError: Tests don't run cleanly without mutations. Test command was: ..."
    _play(monkeypatch, mutation_gate, _results(checkout), printed)
    with pytest.raises(SystemExit) as stopped:
        mutation_gate._run_one(SOURCE, TESTS)
    assert "do not pass on the unchanged file" in str(stopped.value)
    assert "Tests don't run cleanly" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("statuses", "said"),
    [({}, "zero mutants generated"), ({"bad_survived": 2}, "nothing was killed")],
)
def test_results_that_show_nothing_stop_the_gate(checkout, monkeypatch, statuses, said):
    _play(monkeypatch, mutation_gate, _results(checkout, **statuses))
    with pytest.raises(SystemExit) as stopped:
        mutation_gate._run_one(SOURCE, TESTS)
    assert said in str(stopped.value)


def test_no_results_at_all_stop_the_gate(checkout, monkeypatch):
    _play(monkeypatch, mutation_gate)
    with pytest.raises(SystemExit) as stopped:
        mutation_gate._run_one(SOURCE, TESTS)
    assert "produced no results" in str(stopped.value)


def test_a_missing_test_file_stops_the_gate_before_mutmut_is_run(checkout, monkeypatch):
    mutmut = _play(monkeypatch, mutation_gate)
    with pytest.raises(SystemExit) as stopped:
        mutation_gate._run_one(SOURCE, ("test_pkg.py", "test_gone.py"))
    assert "test_gone.py" in str(stopped.value)
    assert mutmut.commands == []


@pytest.mark.parametrize("interruption", [subprocess.TimeoutExpired("mutmut", 1800), KeyboardInterrupt()])
def test_an_interrupted_run_does_not_leave_the_mutant_in_the_file(checkout, monkeypatch, interruption):
    def mutate_and_be_interrupted():
        (checkout / SOURCE).write_text("VALUE = 2\n", encoding="utf-8")
        raise interruption

    _play(monkeypatch, mutation_gate, mutate_and_be_interrupted)
    with pytest.raises(type(interruption)):
        mutation_gate._run_one(SOURCE, TESTS)
    assert (checkout / SOURCE).read_text(encoding="utf-8") == ORIGINAL


def test_a_result_measured_with_another_runner_is_another_result(checkout, monkeypatch):
    monkeypatch.setattr(mutation_cache, "ROOT", checkout)
    (checkout / "scripts").mkdir()
    runner = checkout / mutation_cache.RUNNER_FILE
    runner.write_text("GATE = 'one way'\n", encoding="utf-8")
    before = mutation_cache.fingerprint(SOURCE, TESTS, tool="mutmut 2.5.1")
    assert mutation_cache.fingerprint(SOURCE, TESTS, tool="mutmut 2.5.1") == before

    runner.write_text("GATE = 'another way'\n", encoding="utf-8")
    assert mutation_cache.fingerprint(SOURCE, TESTS, tool="mutmut 2.5.1") != before


def test_the_runner_file_named_in_the_fingerprint_is_the_one_both_scripts_use():
    assert mutation_cache.RUNNER_FILE == "scripts/mutation_runner.py"
    assert (ROOT / mutation_cache.RUNNER_FILE).is_file()
    assert mutation_gate.RUNNER.startswith("python3 " + mutation_cache.RUNNER_FILE)
    assert mutation_sweep.RUNNER.startswith("python3 " + mutation_cache.RUNNER_FILE)
