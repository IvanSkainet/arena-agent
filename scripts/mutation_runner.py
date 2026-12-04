#!/usr/bin/env python3
"""pytest as mutmut's runner: every way of not passing exits 1."""
# mutmut 2.5.1 decides with `returncode != 1` that the tests pass. pytest
# exits 2 when a test module cannot be collected, 3 on an internal error, 4
# on a usage error and 5 when nothing was collected. Each of those is a
# mutant the tests did not let through, and each was counted as a survivor:
# the gate and the sweep gave 0/223 and 6/223 for the same file because one
# of them listed a test that failed while being collected (#636).
#
# Every non-zero exit of pytest counts as "caught", and that is meant: a
# mutant that stops a test module from importing has been noticed. What keeps
# this from hiding broken tests is that the tests must pass before the first
# mutant: mutmut runs them once on the unchanged file and stops if they do
# not, and the gate then fails closed.
#
# Not covered: a run that is killed from outside -- the kernel reclaiming
# memory -- never reaches the last line here and is still read as a survivor.
# That errs on the loud side, and is tracked on its own.
#
# This file is part of every cached result's fingerprint
# (`mutation_cache.fingerprint`): changing it, the arguments below included,
# makes every recorded result stale.
from __future__ import annotations

import os
import sys
from typing import SupportsInt

COMMAND = "python3 scripts/mutation_runner.py"

# What the gate and the sweep hand to mutmut as `--runner`, before the test
# files. The gate drops the project's addopts; the sweep keeps them and turns
# coverage off.
GATE = COMMAND + ' -x -q -o addopts="" -p no:randomly'
SWEEP = COMMAND + " -x -q --no-cov -p no:randomly"


def exit_code(pytest_code: SupportsInt) -> int:
    """0 when pytest passed, 1 for everything else."""
    return 0 if int(pytest_code) == 0 else 1


def main(argv: list[str]) -> int:
    # `python -m pytest` puts the working directory first on sys.path; a
    # script gets its own directory there. Left alone, the tests could import
    # an installed copy of the package instead of the checkout being mutated.
    sys.path[0] = os.getcwd()
    import pytest  # noqa: PLC0415 -- after the path line above

    return exit_code(pytest.main(argv))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
