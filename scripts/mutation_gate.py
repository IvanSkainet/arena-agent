#!/usr/bin/env python3
"""Mutation gate: prove the security tests notice when the code changes.

Why this exists, in one measurement. On 2026-08-04 this repository had 406
test files. Six mentioned sabotage. AGENTS.md did not contain the word --
the "sabotage every new gate" rule lived only in a conversation.

The operator's argument settled it: a convention depends on an agent
choosing to follow it, a red CI job does not. Agents skip conventions they
were not forced into; they do not skip failing builds.

Pointed at ``arena/files/sandbox.py``, mutmut found 216 mutants and 95
survivors. Most were harmless -- error-message wording, or the second half
of a defence-in-depth pair (breaking the ``..`` check still leaves the
resolve-and-compare check; verified by applying that mutant and watching
traversal stay refused). One was not:

    -    if target_path.resolve() == bridge_py.resolve():
    +    if target_path.resolve() != bridge_py.resolve():

One flipped operator inverts the bridge's self-protection:

    edit the bridge itself  ->  200  (allowed)
    edit an ordinary file   ->  403  "cannot edit the bridge itself"

An agent could rewrite ``unified_bridge.py`` -- every policy and audit call
in it -- while ordinary work broke. All 406 test files passed, because
nothing asserted that the bridge protects itself in *either* direction.
``tests/test_bridge_self_protection.py`` now does; five of its tests catch
that mutant.

**Scope is narrow on purpose, and the number is measured.** Mutating one
file takes ~2 minutes; the whole ``arena/`` tree (41,436 statements) would
take ~13 hours and produce a figure nobody reads. This gate covers the file
where a surviving mutant most directly means "a security decision can be
silently wrong", and the baseline ratchets: the count may fall, never rise.

Usage:
    python scripts/mutation_gate.py                 # check against baseline
    python scripts/mutation_gate.py --write-baseline
    python scripts/mutation_gate.py --list          # show survivors
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mutation_cache  # noqa: E402 -- needs the path line above
from mutation_runner import GATE as RUNNER  # noqa: E402 -- same
from mutation_targets import TARGETS  # noqa: E402 -- same

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "scripts" / "mutation_baseline.json"
CACHE = ROOT / ".mutmut-cache"


# What mutmut 2.5.1 prints when the tests fail on the unchanged file.
BASELINE_FAILED = "Tests don't run cleanly without mutations"


# How long one file may take, and how often a killed group is looked at,
# 0.05 s apart, before the gate stops waiting for it to be gone.
LIMIT_SECONDS = 1800
GROUP_EXIT_CHECKS = 200

# mutmut 2.5.1 builds its exit status from bits (`compute_exit_code`): 1 a
# fatal error, 2 survivors, 4 timeouts, 8 suspicious mutants. The last three
# are what a whole run found.
RESULT_BITS = 2 | 4 | 8


# What `os.killpg` raises for a group with nothing left to run. macOS answers
# "not permitted" for a group in which only zombies are left; Linux answers
# "no such process" once they are reaped. The macOS half is from its reports,
# not measured here: the gate is run on Linux.
_GROUP_IS_GONE = (ProcessLookupError, PermissionError)


def _group_is_alive(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except _GROUP_IS_GONE:
        return False
    return True


def _end_group(proc: subprocess.Popen) -> None:
    """Kill what is left of the process group `proc` leads and wait until it is gone."""
    if not hasattr(os, "killpg"):  # Windows: no group to signal; end the one process
        proc.kill()
        return
    with contextlib.suppress(*_GROUP_IS_GONE):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    # A killed process still finishes the write it was in. Measured with the
    # file put back at once: in 16 runs of 150 it was written again afterwards;
    # with this wait, in none of 150.
    for _ in range(GROUP_EXIT_CHECKS):
        if not _group_is_alive(proc.pid):
            return
        time.sleep(0.05)


def _run_group(argv: list[str], limit: int) -> tuple[int, str]:
    """Run a command as the leader of a process group; return its exit status and what it printed."""
    # mutmut tests its mutants in worker processes. Killed alone, as a timeout
    # used to do, it leaves them running, and they go on writing mutants into
    # the source file: measured on a small file, four more after the timeout,
    # the last of them left on disk. So the whole group is ended, on every way
    # out, before the caller looks at the file.
    with subprocess.Popen(  # nosec B603  # nosemgrep: dangerous-subprocess-use-audit -- fixed argv, no shell
        argv, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    ) as proc:
        try:
            out, err = proc.communicate(timeout=limit)
        finally:
            _end_group(proc)
    return proc.returncode, (out or "") + (err or "")


def _mutmut(source: str, runner: str) -> tuple[int, str]:
    """Run mutmut on one file; return its exit status and what it printed."""
    # mutmut changes the file in place and puts it back afterwards. A timeout
    # or an interrupt leaves the mutant on disk, and the next run would then
    # measure, and fingerprint, the mutant. The original bytes go back whatever
    # happens, once nothing mutmut started is left to write to the file. Not
    # covered: this process being killed outright.
    target = ROOT / source
    original = target.read_bytes()
    argv = ["mutmut", "run", "--paths-to-mutate", source, "--runner", runner, "--no-progress"]
    try:
        return _run_group(argv, LIMIT_SECONDS)
    finally:
        if target.read_bytes() != original:
            target.write_bytes(original)


def _did_not_finish(status: int) -> bool:
    """Whether mutmut's exit status says its results are not those of a whole run."""
    # Anything outside the result bits: the fatal-error bit, a status mutmut
    # does not have, and a negative one (killed by a signal), which as a
    # Python integer has every higher bit set.
    return bool(status & ~RESULT_BITS)


def _counts() -> dict[str, int]:
    con = sqlite3.connect(CACHE)
    try:
        rows = con.execute("select status, count(*) from Mutant group by status").fetchall()
    finally:
        con.close()
    return {str(status): int(count) for status, count in rows}


def _run_one(source: str, tests: tuple[str, ...]) -> tuple[int, int]:
    """Return (survived, total). Fails closed on any tooling problem."""
    missing = [t for t in tests if not (ROOT / t).exists()]
    if missing:
        raise SystemExit(f"FAIL-CLOSED: guarding tests missing for {source}: {missing}")

    CACHE.unlink(missing_ok=True)
    status, printed = _mutmut(source, f"{RUNNER} " + " ".join(tests))
    if BASELINE_FAILED in printed:
        # The runner reports every failure as "caught". If the tests fail
        # with no mutant at all, every mutant would look caught.
        sys.stderr.write(printed[-2000:])
        raise SystemExit(
            f"FAIL-CLOSED: the tests listed for {source} do not pass on the "
            "unchanged file, so they cannot show that a mutant was caught.")
    if not CACHE.exists():
        sys.stderr.write(printed[-4000:])
        raise SystemExit(f"FAIL-CLOSED: mutmut produced no results for {source}")
    if _did_not_finish(status):
        # A run that died half way leaves the mutants it tested as "killed"
        # and the rest as "untested": that would read as no survivors.
        sys.stderr.write(printed[-4000:])
        raise SystemExit(
            f"FAIL-CLOSED: mutmut ended with exit status {status} for {source}, "
            "so what it left behind is not the result of a whole run.")
    return _survived_and_total(source, _counts())


def _survived_and_total(source: str, counts: dict[str, int]) -> tuple[int, int]:
    """Read (survived, total) out of mutmut's counts; refuse counts that show nothing."""
    total = sum(counts.values())
    if total == 0:
        raise SystemExit(f"FAIL-CLOSED: zero mutants generated for {source}")
    if counts.get("untested", 0):
        raise SystemExit(
            f"FAIL-CLOSED: {counts['untested']} of {total} mutants of {source} were never tested.")
    if counts.get("ok_killed", 0) == 0:
        raise SystemExit(
            f"FAIL-CLOSED: nothing was killed in {source}. The listed tests "
            "probably do not exercise this file, which makes the survival "
            "count meaningless rather than alarming.")
    return counts.get("bad_survived", 0), total


def _list_survivors() -> None:
    if not CACHE.exists():
        raise SystemExit("no .mutmut-cache; run the gate first")
    con = sqlite3.connect(CACHE)
    rows = con.execute(
        "select m.id, l.line_number, l.line from Mutant m "
        "join Line l on m.line = l.id where m.status='bad_survived' "
        "order by l.line_number").fetchall()
    con.close()
    print(f"{len(rows)} surviving mutants (inspect one with: mutmut show <id>)")
    for mid, lineno, line in rows:
        print(f"  #{mid:<5} L{lineno:<5} {(line or '').strip()[:88]}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    if args.list:
        _list_survivors()
        return 0

    if shutil.which("mutmut") is None:
        # Optional dependency: skipping is honest, silently passing is not.
        print("SKIP: mutmut is not installed (pip install mutmut==2.5.1)")
        return 1 if args.write_baseline else 0

    results: dict[str, int] = {}
    for source, tests in TARGETS.items():
        if not (ROOT / source).exists():
            raise SystemExit(f"FAIL-CLOSED: target {source} does not exist")

        # v4.163.0: skip work that would re-prove an unchanged result.
        # The key covers the source, its guarding tests, the mutmut
        # version and the runner script, because a change to any of the
        # four can change the verdict. A miss always means "run it" -- never "assume fine" --
        # and a hit is still checked against the baseline below, so the
        # cache can save time but cannot lower the bar.
        cached = None if args.write_baseline else mutation_cache.lookup(source, tests)
        if cached is not None:
            survived, total = int(cached["survived"]), int(cached["total"])
            print(f"  {source:38s} survived {survived:4d} / {total}  (cached)")
        else:
            survived, total = _run_one(source, tests)
            mutation_cache.record(source, tests, survived=survived, total=total)
            print(f"  {source:38s} survived {survived:4d} / {total}")
        results[source] = survived

    if args.write_baseline:
        BASELINE.write_text(json.dumps(results, indent=1, sort_keys=True) + "\n",
                            encoding="utf-8")
        print(f"baseline written: {BASELINE.relative_to(ROOT)}")
        return 0

    if not BASELINE.exists():
        raise SystemExit("FAIL-CLOSED: no baseline; run --write-baseline and "
                         "review the number before committing it")
    floor = json.loads(BASELINE.read_text(encoding="utf-8"))

    grew = {k: (floor.get(k, 0), v) for k, v in results.items() if v > floor.get(k, 0)}
    if grew:
        print("\nMUTATION DEBT GREW (ratchet blocks this):")
        for k, (was, now) in sorted(grew.items()):
            print(f"  {k}: {was} -> {now} (+{now - was})")
        print("\nA new surviving mutant means the tests cannot distinguish your "
              "code from a broken version of it.\n"
              "Inspect with: python scripts/mutation_gate.py --list")
        return 1

    for k, v in sorted(results.items()):
        if k in floor and v < floor[k]:
            print(f"  improved: {k} {floor[k]} -> {v}; lower the floor with "
                  "--write-baseline")
    print("OK: surviving mutants at/below baseline.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
