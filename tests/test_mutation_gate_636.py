"""#636: what the gate hands to mutmut, and what it does when mutmut goes wrong."""
from __future__ import annotations

import os
import subprocess  # nosec B404 -- its TimeoutExpired, and a stand-in for mutmut written by this file
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._mutmut_support import (
    HANGS_WITH_A_WORKER,
    MUTATES_AND_EXITS,
    ORIGINAL,
    POSIX,
    PRINTS_AND_EXITS,
    SOURCE,
    TESTS,
    mutmut_on_path,
    play,
    results,
    stand_in_checkout,
)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import mutation_cache  # noqa: E402 -- needs the path line above
import mutation_gate  # noqa: E402 -- same
import mutation_sweep  # noqa: E402 -- same
import mutmut_process  # noqa: E402 -- same


@pytest.fixture(name="checkout")
def _checkout(tmp_path, monkeypatch):
    return stand_in_checkout(tmp_path, monkeypatch)


@pytest.fixture(name="fake_mutmut")
def _fake_mutmut(checkout, monkeypatch):
    return mutmut_on_path(checkout, monkeypatch)


def _noting(limits: list):
    """Stand in for `Popen.wait`: note the limit it is given."""
    def wait(timeout):
        limits.append(timeout)
    return wait


def test_the_gate_hands_mutmut_the_runner_with_its_arguments_and_the_tests(checkout, monkeypatch):
    mutmut = play(monkeypatch, mutation_gate, results(checkout, ok_killed=1))
    mutation_gate._run_one(SOURCE, TESTS)
    assert mutmut.runner() == 'python3 scripts/mutation_runner.py -x -q -o addopts="" -p no:randomly test_pkg.py'
    assert mutmut.commands[0][:4] == ["mutmut", "run", "--paths-to-mutate", SOURCE]


def test_the_sweep_hands_mutmut_the_runner_with_its_arguments_and_the_tests(checkout, monkeypatch):
    mutmut = play(monkeypatch, mutation_sweep, results(checkout, ok_killed=1))
    mutation_sweep._run_one(SOURCE, TESTS, timeout=5, curated=True)
    assert mutmut.runner().startswith("python3 scripts/mutation_runner.py -x -q --no-cov -p no:randomly test_pkg.py")


def test_the_gate_counts_survivors_and_every_mutant(checkout, monkeypatch):
    play(monkeypatch, mutation_gate, results(checkout, ok_killed=3, bad_survived=1, bad_timeout=1))
    assert mutation_gate._run_one(SOURCE, TESTS) == (1, 5)


def test_tests_that_fail_on_the_unchanged_file_stop_the_gate(checkout, monkeypatch, capsys):
    """With a runner that calls every failure "caught", broken tests would catch every mutant."""
    printed = "RuntimeError: Tests don't run cleanly without mutations. Test command was: ..."
    play(monkeypatch, mutation_gate, results(checkout), printed)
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
    play(monkeypatch, mutation_gate, results(checkout, **statuses))
    with pytest.raises(SystemExit) as stopped:
        mutation_gate._run_one(SOURCE, TESTS)
    assert said in str(stopped.value)


def test_no_results_at_all_stop_the_gate(checkout, monkeypatch):
    play(monkeypatch, mutation_gate)
    with pytest.raises(SystemExit) as stopped:
        mutation_gate._run_one(SOURCE, TESTS)
    assert "produced no results" in str(stopped.value)


@pytest.mark.parametrize("status", [-15, -9, -2, 1, 3, 16, 137])
def test_a_mutmut_that_did_not_finish_stops_the_gate(checkout, monkeypatch, status):
    """Killed by a signal, a fatal error, or a status mutmut 2.5.1 does not have: the results are partial."""
    play(monkeypatch, mutation_gate, results(checkout, ok_killed=3)).status = status
    with pytest.raises(SystemExit) as stopped:
        mutation_gate._run_one(SOURCE, TESTS)
    assert f"exit status {status} for pkg.py" in str(stopped.value)


@pytest.mark.parametrize("status", [0, 2, 4, 8, 14])
def test_survivors_timeouts_and_suspicious_mutants_are_results(checkout, monkeypatch, status):
    """Their bits in mutmut's exit status say what a whole run found, not that it failed."""
    play(monkeypatch, mutation_gate, results(checkout, ok_killed=3, bad_survived=1)).status = status
    assert mutation_gate._run_one(SOURCE, TESTS) == (1, 4)


def test_a_missing_test_file_stops_the_gate_before_mutmut_is_run(checkout, monkeypatch):
    mutmut = play(monkeypatch, mutation_gate)
    with pytest.raises(SystemExit) as stopped:
        mutation_gate._run_one(SOURCE, ("test_pkg.py", "test_gone.py"))
    assert "test_gone.py" in str(stopped.value)
    assert mutmut.commands == []


@pytest.mark.parametrize("interruption", [subprocess.TimeoutExpired("mutmut", 1800), KeyboardInterrupt()])
def test_an_interrupted_run_does_not_leave_the_mutant_in_the_file(checkout, monkeypatch, interruption):
    def mutate_and_be_interrupted():
        (checkout / SOURCE).write_text("VALUE = 2\n", encoding="utf-8")
        raise interruption

    play(monkeypatch, mutation_gate, mutate_and_be_interrupted)
    with pytest.raises(type(interruption)):
        mutation_gate._run_one(SOURCE, TESTS)
    assert (checkout / SOURCE).read_text(encoding="utf-8") == ORIGINAL


@POSIX
def test_after_a_timeout_nothing_mutmut_started_is_left_to_write_the_file(checkout, monkeypatch, fake_mutmut):
    fake_mutmut(HANGS_WITH_A_WORKER)
    monkeypatch.setattr(mutation_gate, "LIMIT_SECONDS", 4)

    with pytest.raises(subprocess.TimeoutExpired):
        mutation_gate._mutmut(SOURCE, "runner")

    assert (checkout / "worker-started").exists(), "the worker never ran, so this showed nothing"
    assert (checkout / SOURCE).read_text(encoding="utf-8") == ORIGINAL
    assert not mutmut_process.group_is_alive(int((checkout / "group").read_text()))
    time.sleep(0.2)
    assert (checkout / SOURCE).read_text(encoding="utf-8") == ORIGINAL, "something wrote the file after it was put back"


@POSIX
def test_the_gate_gets_the_exit_status_of_mutmut_and_both_of_its_streams(checkout, fake_mutmut):
    fake_mutmut(PRINTS_AND_EXITS)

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


@POSIX
def test_a_killed_group_is_waited_for_until_it_is_gone(group_looks):
    """A killed process finishes the write it was in, so the file is not put back while one is left."""
    asked, naps = group_looks([True, True, False])

    command = [sys.executable, "-c", "pass"]
    # nosemgrep: dangerous-subprocess-use-audit -- fixed argv (this interpreter and a literal), no shell, no input
    with subprocess.Popen(  # nosec B603 -- fixed argv, no shell
        command, start_new_session=True,
    ) as proc:
        mutmut_process.end_group(proc)

    assert asked == [proc.pid] * 3
    assert naps == [0.05, 0.05]


@POSIX
def test_a_group_that_will_not_go_stops_the_gate_and_the_file_is_put_back(checkout, fake_mutmut, group_looks):
    """Whatever is left may write again: that is an error, and a mutant left in the file would be no better."""
    fake_mutmut(MUTATES_AND_EXITS)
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


@POSIX
@pytest.mark.parametrize(("answer", "alive"), [(ProcessLookupError(), False), (PermissionError(), True), (None, True)])
def test_only_no_such_process_shows_that_a_group_is_gone(monkeypatch, answer, alive):
    """A refused signal is a member that cannot be signalled, or on macOS zombies not yet reaped: not gone."""
    _answering(monkeypatch, answer)

    assert mutmut_process.group_is_alive(4242) is alive


@POSIX
def test_a_group_that_refuses_the_signal_until_it_is_reaped_is_waited_for(monkeypatch):
    """The kill and the first look are refused, then the group is gone: the leader is reaped and that is the end."""
    _answering(monkeypatch, PermissionError(), PermissionError(), ProcessLookupError())
    waited = []

    mutmut_process.end_group(SimpleNamespace(pid=4242, wait=_noting(waited)))

    assert waited == [mutmut_process.LEADER_EXIT_SECONDS]


@POSIX
def test_a_group_that_refuses_the_signal_for_good_is_an_error(monkeypatch):
    _answering(monkeypatch, PermissionError())

    with pytest.raises(mutmut_process.GroupStillThere):
        mutmut_process.end_group(SimpleNamespace(pid=4242, wait=lambda timeout: None))


@POSIX
def test_a_group_that_was_gone_before_the_kill_needs_no_wait(monkeypatch):
    _answering(monkeypatch, ProcessLookupError())
    waited = []

    mutmut_process.end_group(SimpleNamespace(pid=4242, wait=_noting(waited)))

    assert waited == [mutmut_process.LEADER_EXIT_SECONDS]


@POSIX
def test_the_pipes_of_a_command_that_ran_out_of_time_are_closed(monkeypatch, tmp_path):
    """`run_group` does not leave it to a `with`: that would wait for the process without a limit."""
    ended = []
    end_group = mutmut_process.end_group

    def end_and_keep(proc):
        ended.append(proc)
        end_group(proc)

    monkeypatch.setattr(mutmut_process, "end_group", end_and_keep)

    with pytest.raises(subprocess.TimeoutExpired):
        mutmut_process.run_group([sys.executable, "-c", "import time; time.sleep(20)"], tmp_path, 1)

    (proc,) = ended
    assert (proc.stdout.closed, proc.stderr.closed) == (True, True)
    assert proc.returncode == -9


def _refusing_every_signal(monkeypatch):
    """Make `os.killpg` refuse: nothing is killed, as with a process the caller may not signal."""
    def killpg(_group, _signal):
        raise PermissionError

    monkeypatch.setattr(os, "killpg", killpg)
    monkeypatch.setattr(mutmut_process, "LEADER_EXIT_SECONDS", 0.3)


@POSIX
def test_a_leader_the_kill_does_not_reach_is_an_error_within_the_limit(monkeypatch):
    """#656: the wait for the leader had no limit, and a refused kill would have held the gate there for ever."""
    _refusing_every_signal(monkeypatch)
    command = [sys.executable, "-c", "import time; time.sleep(20)"]
    # nosemgrep: dangerous-subprocess-use-audit -- fixed argv (this interpreter and a literal), no shell, no input
    with subprocess.Popen(  # nosec B603 -- fixed argv, no shell
        command, start_new_session=True,
    ) as proc:
        try:
            began = time.monotonic()
            with pytest.raises(mutmut_process.GroupStillThere) as stopped:
                mutmut_process.end_group(proc)
            took = time.monotonic() - began
        finally:
            proc.kill()

    assert "is still running after 0.3 s" in str(stopped.value)
    assert took < 5


@POSIX
@pytest.mark.filterwarnings("ignore::ResourceWarning", "ignore::pytest.PytestUnraisableExceptionWarning")
def test_a_command_that_outlives_its_kill_does_not_hold_run_group(monkeypatch, tmp_path):
    """#656: the way out of `run_group` waits within the limit too."""
    _refusing_every_signal(monkeypatch)
    (tmp_path / "pid").write_text("")
    command = [sys.executable, "-c", "import os, time; open('pid', 'w').write(str(os.getpid())); time.sleep(20)"]
    began = time.monotonic()
    try:
        with pytest.raises(mutmut_process.GroupStillThere):
            mutmut_process.run_group(command, tmp_path, 2)
        took = time.monotonic() - began
    finally:
        monkeypatch.undo()
        os.killpg(int((tmp_path / "pid").read_text()), 9)

    assert took < 8


def test_where_there_are_no_process_groups_the_one_process_is_ended(monkeypatch):
    """Windows: `os.killpg` does not exist there."""
    monkeypatch.delattr(os, "killpg", raising=False)
    ended = []

    only_process = SimpleNamespace(kill=lambda: ended.append("killed"), wait=_noting(ended))
    mutmut_process.end_group(only_process)

    assert ended == ["killed", mutmut_process.LEADER_EXIT_SECONDS]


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
