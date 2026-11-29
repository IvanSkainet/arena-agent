"""mutmut's runner reports every way of not passing as exit code 1 (#636)."""
from __future__ import annotations

import subprocess  # nosec B404 -- fixed argv, no shell; running the runner as a process is the test
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
RUNNER = ROOT / "scripts" / "mutation_runner.py"

sys.path.insert(0, str(ROOT / "scripts"))
import mutation_runner  # noqa: E402 -- needs the path line above

_QUIET = ["-q", "-o", "addopts=", "-p", "no:cacheprovider", "-p", "no:randomly"]


def _run(argv: list[str], cwd: Path) -> int:
    proc = subprocess.run(  # nosec B603  # nosemgrep: dangerous-subprocess-use-audit
        [sys.executable, *argv, *_QUIET],
        cwd=cwd, capture_output=True, text=True, timeout=120, check=False,
    )
    return proc.returncode


@pytest.mark.parametrize("pytest_code", [1, 2, 3, 4, 5, 137, -9])
def test_every_code_but_zero_is_one(pytest_code):
    assert mutation_runner.exit_code(pytest_code) == 1


def test_a_passing_run_is_zero():
    assert mutation_runner.exit_code(0) == 0


def test_a_module_that_cannot_be_collected_exits_one_where_pytest_exits_two(tmp_path):
    """The case behind #636: a mutant that breaks an import is caught, not let through."""
    (tmp_path / "test_broken.py").write_text("import no_such_module_636\n", encoding="utf-8")
    assert _run(["-m", "pytest", "test_broken.py"], tmp_path) == 2
    assert _run([str(RUNNER), "test_broken.py"], tmp_path) == 1


def test_nothing_collected_exits_one_where_pytest_exits_five(tmp_path):
    (tmp_path / "test_empty.py").write_text("", encoding="utf-8")
    assert _run(["-m", "pytest", "test_empty.py"], tmp_path) == 5
    assert _run([str(RUNNER), "test_empty.py"], tmp_path) == 1


def test_a_failing_test_exits_one_and_a_passing_one_zero(tmp_path):
    (tmp_path / "test_fails.py").write_text("def test_it():\n    assert 0\n", encoding="utf-8")
    (tmp_path / "test_passes.py").write_text("def test_it():\n    assert 1\n", encoding="utf-8")
    assert _run([str(RUNNER), "test_fails.py"], tmp_path) == 1
    assert _run([str(RUNNER), "test_passes.py"], tmp_path) == 0


def test_the_working_directory_comes_first_on_the_path_as_with_dash_m(tmp_path):
    """Otherwise the tests could import an installed package instead of the mutated checkout."""
    # The test module sits in a subdirectory, because pytest puts the directory
    # of a test module on the path itself; the probe is only in the working directory.
    (tmp_path / "probe_636.py").write_text("WHERE = 'working directory'\n", encoding="utf-8")
    (tmp_path / "below").mkdir()
    (tmp_path / "below" / "test_probe.py").write_text(
        "import os\nimport sys\n\nimport probe_636\n\n\n"
        "def test_it():\n"
        "    assert os.getcwd() in sys.path\n"
        "    assert probe_636.WHERE == 'working directory'\n",
        encoding="utf-8",
    )
    (tmp_path / "elsewhere").mkdir()
    bare = tmp_path / "elsewhere" / "bare_runner.py"
    bare.write_text("import sys\n\nimport pytest\n\nraise SystemExit(pytest.main(sys.argv[1:]))\n", encoding="utf-8")

    assert _run([str(bare), "below/test_probe.py"], tmp_path) == 2, "a script that leaves the path alone cannot import the probe"
    assert _run([str(RUNNER), "below/test_probe.py"], tmp_path) == 0


def test_the_command_is_this_script_run_from_the_checkout():
    assert mutation_runner.COMMAND == "python3 scripts/mutation_runner.py"
    assert mutation_runner.GATE == 'python3 scripts/mutation_runner.py -x -q -o addopts="" -p no:randomly'
    assert mutation_runner.SWEEP == "python3 scripts/mutation_runner.py -x -q --no-cov -p no:randomly"
