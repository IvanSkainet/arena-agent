"""#636: what the gate hands to mutmut, and what it does when mutmut goes wrong."""
from __future__ import annotations

import os
import sqlite3
import subprocess  # nosec B404 -- its TimeoutExpired, and a stand-in for mutmut written by this file
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import mutation_cache  # noqa: E402 -- needs the path line above
import mutation_gate  # noqa: E402 -- same
import mutation_sweep  # noqa: E402 -- same
import mutmut_process  # noqa: E402 -- same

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
        self.status = 0

    def run(self, argv, **_kwargs):
        self.commands.append(list(argv))
        if self.part is not None:
            self.part()
        return SimpleNamespace(stdout=self.printed, stderr="", returncode=self.status)

    def group(self, argv, _cwd, _limit):
        """The gate's way of running it: the exit status and what was printed."""
        done = self.run(argv)
        return done.returncode, done.stdout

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
    if script is mutation_gate:
        monkeypatch.setattr(script, "run_group", mutmut.group)
    else:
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
    [
        ({}, "zero mutants generated"),
        ({"bad_survived": 2}, "nothing was killed"),
        ({"ok_killed": 3, "untested": 16}, "16 of 19 mutants of pkg.py were never tested"),
    ],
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


@pytest.mark.parametrize("status", [-15, -9, -2, 1, 3, 16, 137])
def test_a_mutmut_that_did_not_finish_stops_the_gate(checkout, monkeypatch, status):
    """Killed by a signal, a fatal error, or a status mutmut 2.5.1 does not have: the results are partial."""
    _play(monkeypatch, mutation_gate, _results(checkout, ok_killed=3)).status = status
    with pytest.raises(SystemExit) as stopped:
        mutation_gate._run_one(SOURCE, TESTS)
    assert f"exit status {status} for pkg.py" in str(stopped.value)


@pytest.mark.parametrize("status", [0, 2, 4, 8, 14])
def test_survivors_timeouts_and_suspicious_mutants_are_results(checkout, monkeypatch, status):
    """Their bits in mutmut's exit status say what a whole run found, not that it failed."""
    _play(monkeypatch, mutation_gate, _results(checkout, ok_killed=3, bad_survived=1)).status = status
    assert mutation_gate._run_one(SOURCE, TESTS) == (1, 4)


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


_POSIX = pytest.mark.skipif(not hasattr(os, "killpg"), reason="process groups: POSIX only")

# A stand-in for the mutmut executable. Like mutmut it leaves the work to
# another process, which keeps writing a mutant into the source file.
_WORKER = """
import pathlib, sys, time
pathlib.Path("worker-started").write_text("yes")
while True:
    pathlib.Path(sys.argv[1]).write_text("VALUE = 2\\n")
    time.sleep(0.01)
"""
_HANGS_WITH_A_WORKER = f"""
subprocess.Popen([sys.executable, "-c", {_WORKER!r}, {SOURCE!r}])
time.sleep(60)
"""
_PRINTS_AND_EXITS = """
print("to stdout")
print("to stderr", file=sys.stderr)
sys.exit(6)
"""


@pytest.fixture(name="fake_mutmut")
def _fake_mutmut(checkout, monkeypatch):
    """Put an executable called `mutmut` first on PATH; it records its process group and plays `part`."""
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


@_POSIX
def test_after_a_timeout_nothing_mutmut_started_is_left_to_write_the_file(checkout, monkeypatch, fake_mutmut):
    fake_mutmut(_HANGS_WITH_A_WORKER)
    monkeypatch.setattr(mutation_gate, "LIMIT_SECONDS", 4)

    with pytest.raises(subprocess.TimeoutExpired):
        mutation_gate._mutmut(SOURCE, "runner")

    assert (checkout / "worker-started").exists(), "the worker never ran, so this showed nothing"
    assert (checkout / SOURCE).read_text(encoding="utf-8") == ORIGINAL
    assert not mutmut_process.group_is_alive(int((checkout / "group").read_text()))
    time.sleep(0.2)
    assert (checkout / SOURCE).read_text(encoding="utf-8") == ORIGINAL, "something wrote the file after it was put back"


@_POSIX
def test_the_gate_gets_the_exit_status_of_mutmut_and_both_of_its_streams(checkout, fake_mutmut):
    fake_mutmut(_PRINTS_AND_EXITS)

    assert mutation_gate._mutmut(SOURCE, "runner") == (6, "to stdout\nto stderr\n")


@pytest.fixture(name="group_looks")
def _group_looks(monkeypatch):
    """Script what a killed group looks like at each look; no real waiting. Returns the looks and the naps."""
    def install(alive: list[bool]):
        answers = iter(alive)
        asked, naps = [], []
        monkeypatch.setattr(mutmut_process, "GROUP_EXIT_CHECKS", 4)
        monkeypatch.setattr(mutmut_process, "group_is_alive", lambda group: asked.append(group) or next(answers))
        monkeypatch.setattr(mutmut_process, "time", SimpleNamespace(sleep=naps.append))
        return asked, naps
    return install


@_POSIX
def test_a_killed_group_is_waited_for_until_it_is_gone(group_looks):
    """A killed process finishes the write it was in, so the file is not put back while one is left."""
    asked, naps = group_looks([True, True, False])

    command = [sys.executable, "-c", "pass"]
    with subprocess.Popen(  # nosec B603  # nosemgrep: dangerous-subprocess-use-audit
        command, start_new_session=True,
    ) as proc:
        mutmut_process.end_group(proc)

    assert asked == [proc.pid] * 3
    assert naps == [0.05, 0.05]


_MUTATES_AND_EXITS = f"""
pathlib.Path({SOURCE!r}).write_text("VALUE = 2\\n")
"""


@_POSIX
def test_a_group_that_will_not_go_stops_the_gate_and_the_file_is_put_back(checkout, fake_mutmut, group_looks):
    """Whatever is left may write again: that is an error, and a mutant left in the file would be no better."""
    fake_mutmut(_MUTATES_AND_EXITS)
    asked, naps = group_looks([True] * 9)

    with pytest.raises(mutmut_process.GroupStillThere) as stopped:
        mutation_gate._mutmut(SOURCE, "runner")

    assert "is still there after 4 looks" in str(stopped.value)
    assert (len(asked), naps) == (4, [0.05] * 4)
    assert (checkout / SOURCE).read_text(encoding="utf-8") == ORIGINAL


def _answering(monkeypatch, *answers):
    """Make `os.killpg` give these answers in turn, the last one for ever; nothing is signalled."""
    left = list(answers)

    def killpg(_group, _signal):
        answer = left.pop(0) if len(left) > 1 else left[0]
        if answer is not None:
            raise answer

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(mutmut_process, "GROUP_EXIT_CHECKS", 3)
    monkeypatch.setattr(mutmut_process, "time", SimpleNamespace(sleep=lambda _seconds: None))


@_POSIX
@pytest.mark.parametrize(("answer", "alive"), [(ProcessLookupError(), False), (PermissionError(), True), (None, True)])
def test_only_no_such_process_shows_that_a_group_is_gone(monkeypatch, answer, alive):
    """A refused signal is a member that cannot be signalled, or on macOS zombies not yet reaped: not gone."""
    _answering(monkeypatch, answer)

    assert mutmut_process.group_is_alive(4242) is alive


@_POSIX
def test_a_group_that_refuses_the_signal_until_it_is_reaped_is_waited_for(monkeypatch):
    """The kill and the first look are refused, then the group is gone: the leader is reaped and that is the end."""
    _answering(monkeypatch, PermissionError(), PermissionError(), ProcessLookupError())
    waited = []

    mutmut_process.end_group(SimpleNamespace(pid=4242, wait=lambda: waited.append("leader")))

    assert waited == ["leader"]


@_POSIX
def test_a_group_that_refuses_the_signal_for_good_is_an_error(monkeypatch):
    _answering(monkeypatch, PermissionError())

    with pytest.raises(mutmut_process.GroupStillThere):
        mutmut_process.end_group(SimpleNamespace(pid=4242, wait=lambda: None))


@_POSIX
def test_a_group_that_was_gone_before_the_kill_needs_no_wait(monkeypatch):
    _answering(monkeypatch, ProcessLookupError())
    waited = []

    mutmut_process.end_group(SimpleNamespace(pid=4242, wait=lambda: waited.append("leader")))

    assert waited == ["leader"]


def test_where_there_are_no_process_groups_the_one_process_is_ended(monkeypatch):
    """Windows: `os.killpg` does not exist there."""
    monkeypatch.delattr(os, "killpg", raising=False)
    ended = []

    mutmut_process.end_group(SimpleNamespace(kill=lambda: ended.append("killed")))

    assert ended == ["killed"]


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
