"""#655: the sweep ends mutmut's whole process group and refuses a run that did not finish."""
from __future__ import annotations

import subprocess  # nosec B404 -- only its TimeoutExpired is used; nothing is run
import sys
import time
from pathlib import Path

import pytest

from tests._mutmut_support import (
    HANGS_WITH_A_WORKER,
    ORIGINAL,
    POSIX,
    SOURCE,
    TESTS,
    mutmut_on_path,
    play,
    results,
    stand_in_checkout,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import mutation_sweep  # noqa: E402 -- needs the path line above
import mutmut_process  # noqa: E402 -- same

STASH = ".mutation-sweep-original"


@pytest.fixture(name="checkout")
def _checkout(tmp_path, monkeypatch):
    return stand_in_checkout(tmp_path, monkeypatch)


@pytest.fixture(name="fake_mutmut")
def _fake_mutmut(checkout, monkeypatch):
    return mutmut_on_path(checkout, monkeypatch)


def _sweep(timeout: int = 5) -> dict:
    return mutation_sweep._run_one(SOURCE, TESTS, timeout=timeout, curated=True)


def _mutate_then(checkout: Path, raised: BaseException | None = None):
    """Play mutmut: leave a mutant in the source file, then end the way `raised` says."""
    def part():
        (checkout / SOURCE).write_text("VALUE = 2\n", encoding="utf-8")
        if raised is not None:
            raise raised
    return part


@pytest.mark.parametrize("status", [0, 2, 4, 8, 14])
def test_a_whole_run_is_a_result_whatever_it_found(checkout, monkeypatch, status):
    """Survivors, timeouts and suspicious mutants are in mutmut's exit status too; that is not a failure."""
    play(monkeypatch, mutation_sweep, results(checkout, ok_killed=3, bad_survived=1)).status = status

    found = _sweep()

    assert (found["survived"], found["killed"], found["total"]) == (1, 3, 4)
    assert "error" not in found


@pytest.mark.parametrize("status", [-15, -9, -2, 1, 3, 16, 137])
def test_a_mutmut_that_did_not_finish_is_an_error_not_a_result(checkout, monkeypatch, status):
    """Killed by a signal, a fatal error, or a status mutmut 2.5.1 does not have: the results are partial."""
    play(monkeypatch, mutation_sweep, results(checkout, ok_killed=3), "the last words").status = status

    found = _sweep()

    assert set(found) == {"error"}
    assert f"exit status {status}" in found["error"]
    assert "the last words" in found["error"]


def test_mutants_that_were_never_tested_are_an_error_not_a_result(checkout, monkeypatch):
    """What a mutmut that died half way leaves: it used to read as 0 survivors of 19."""
    play(monkeypatch, mutation_sweep, results(checkout, ok_killed=3, untested=16))

    assert _sweep() == {"error": "16 of 19 mutants were never tested"}


def test_no_results_at_all_are_an_error_that_says_what_mutmut_printed(checkout, monkeypatch):
    play(monkeypatch, mutation_sweep, printed="mutmut: no such option")

    assert _sweep() == {"error": "mutmut produced no cache; tail: mutmut: no such option"}


def test_a_timeout_is_an_error_and_the_file_is_put_back(checkout, monkeypatch):
    play(monkeypatch, mutation_sweep, _mutate_then(checkout, subprocess.TimeoutExpired("mutmut", 5)))

    assert _sweep() == {"error": "timed out after 5s"}
    assert (checkout / SOURCE).read_text(encoding="utf-8") == ORIGINAL
    assert not (checkout / STASH).exists()


@pytest.mark.parametrize("stopped", [KeyboardInterrupt(), mutmut_process.GroupStillThere("still there")])
def test_what_stops_the_sweep_still_puts_the_file_back(checkout, monkeypatch, stopped):
    """An interrupt, and a killed group that will not go: the next file must not be measured after either."""
    play(monkeypatch, mutation_sweep, _mutate_then(checkout, stopped))

    with pytest.raises(type(stopped)):
        _sweep()

    assert (checkout / SOURCE).read_text(encoding="utf-8") == ORIGINAL
    assert not (checkout / STASH).exists()


def test_the_original_is_set_aside_while_mutmut_runs(checkout, monkeypatch):
    """The copy `--restore` uses when the sweep itself is killed: there before mutmut starts, gone after."""
    seen = []
    play(monkeypatch, mutation_sweep, lambda: seen.append((checkout / STASH).read_text(encoding="utf-8")))

    _sweep()

    assert seen == [ORIGINAL]
    assert not (checkout / STASH).exists()


@POSIX
def test_after_a_timeout_nothing_mutmut_started_is_left_to_write_the_file(checkout, fake_mutmut):
    """With real processes: the worker of a stand-in mutmut keeps rewriting the file until its group is ended."""
    fake_mutmut(HANGS_WITH_A_WORKER)

    assert _sweep(timeout=4) == {"error": "timed out after 4s"}

    assert (checkout / "worker-started").exists(), "the worker never ran, so this showed nothing"
    assert (checkout / SOURCE).read_text(encoding="utf-8") == ORIGINAL
    assert not mutmut_process.group_is_alive(int((checkout / "group").read_text()))
    time.sleep(0.2)
    assert (checkout / SOURCE).read_text(encoding="utf-8") == ORIGINAL, "something wrote the file after it was put back"


# What follows pins what mutation of the changed lines left alive (19 of 54 on
# `6c6ccc8e`): the command, the tests it names, the wording of each refusal
# and the 800 characters of mutmut's output that go with it.
SWEEP_RUNNER = "python3 scripts/mutation_runner.py -x -q --no-cov -p no:randomly"
LONG_OUTPUT = "x" * 300 + "y" * 800


def test_mutmut_is_run_on_the_file_with_the_runner_and_every_test_that_exists(checkout, monkeypatch):
    (checkout / "test_more.py").write_text("def test_it():\n    assert True\n", encoding="utf-8")
    mutmut = play(monkeypatch, mutation_sweep, results(checkout, ok_killed=1))

    mutation_sweep._run_one(SOURCE, (TESTS[0], "test_absent.py", "test_more.py"), timeout=5)

    assert mutmut.commands == [[
        "mutmut", "run", "--paths-to-mutate", SOURCE,
        "--runner", f"{SWEEP_RUNNER} test_pkg.py test_more.py", "--no-progress",
    ]]


def test_with_no_test_that_exists_mutmut_is_not_run(checkout, monkeypatch):
    mutmut = play(monkeypatch, mutation_sweep)

    assert mutation_sweep._run_one(SOURCE, ("test_absent.py",), timeout=5) == {"error": "no guarding tests exist"}
    assert mutmut.commands == []


@pytest.fixture(name="guard")
def _guard(checkout, monkeypatch):
    """A cross-cutting guard for the stand-in source file; it exists in the checkout."""
    (checkout / "test_guard.py").write_text("def test_it():\n    assert True\n", encoding="utf-8")
    monkeypatch.setattr(mutation_sweep, "CROSS_CUTTING_GUARDS", (("test_guard.py", (SOURCE,)),))
    return "test_guard.py"


def test_a_whole_tree_sweep_runs_no_guard_unless_the_file_is_curated(checkout, monkeypatch, guard):
    mutmut = play(monkeypatch, mutation_sweep, results(checkout, ok_killed=1))

    mutation_sweep._run_one(SOURCE, TESTS, timeout=5)

    assert mutmut.runner() == f"{SWEEP_RUNNER} test_pkg.py"
    assert guard not in mutmut.runner()


@pytest.mark.parametrize("tests", [TESTS, TESTS + ("test_guard.py",)])
def test_a_curated_file_gets_its_guard_once(checkout, monkeypatch, guard, tests):
    """Added when it is missing, and not a second time when the tests already name it."""
    mutmut = play(monkeypatch, mutation_sweep, results(checkout, ok_killed=1))

    mutation_sweep._run_one(SOURCE, tests, timeout=5, curated=True)

    assert mutmut.runner() == f"{SWEEP_RUNNER} test_pkg.py {guard}"


def test_the_result_says_how_long_mutmut_took(checkout, monkeypatch):
    clock = iter([100.0, 107.9])
    monkeypatch.setattr(mutation_sweep.time, "time", lambda: next(clock, 107.9))
    play(monkeypatch, mutation_sweep, results(checkout, ok_killed=2))

    assert _sweep() == {"survived": 0, "killed": 2, "total": 2, "seconds": 7}


def test_no_results_carry_the_last_800_characters_mutmut_printed(checkout, monkeypatch):
    play(monkeypatch, mutation_sweep, printed=LONG_OUTPUT)

    assert _sweep() == {"error": "mutmut produced no cache; tail: " + "y" * 800}


def test_zero_mutants_carry_the_last_800_characters_mutmut_printed(checkout, monkeypatch):
    play(monkeypatch, mutation_sweep, results(checkout), LONG_OUTPUT)

    assert _sweep() == {"error": "zero mutants generated -- mutmut did not run properly; tail: " + "y" * 800}


def test_a_run_that_did_not_finish_says_so_in_these_words(checkout, monkeypatch):
    play(monkeypatch, mutation_sweep, results(checkout, ok_killed=3), LONG_OUTPUT).status = 1

    assert _sweep() == {"error": "mutmut ended with exit status 1; what it left is not the result of a whole run; "
                                 "tail: " + "y" * 800}


def test_the_killed_leader_gets_ten_seconds():
    """The number is the contract of #656: long enough for a kill to land, short next to a job limit."""
    assert mutmut_process.LEADER_EXIT_SECONDS == 10
