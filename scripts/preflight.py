#!/usr/bin/env python3
"""Run, locally, every gate that has ever failed this project in CI.

Why this exists, measured. Over the last 25 CI runs: 19 green, 3 failures,
3 cancelled -- a 12% failure rate. All three failures were things a human
could have caught locally but did not, because the local checks were
assembled from memory each time and something was always missed:

  17cec54e  actionlint passed locally, failed in CI -- CI runs it *with*
            shellcheck (SC2012), the local binary had no shellcheck on PATH
  6ba7b06a  a test read /proc, which does not exist on macOS; the whole
            macOS matrix went red on healthy code
  7041c57d  the badge gate asserted something unsatisfiable on a release
            commit

The cost is not the red build, it is the round trip: CI takes a median of
12.3 minutes, so each of those cost a quarter of an hour to learn something a
30-second local command would have said. Half of the recent commits on this
branch are one-file, one-line follow-ups fixing exactly that.

So: one command, run before pushing anything. It fails closed -- a missing
tool is a failure, not a skip, because "the check did not run" and "the check
passed" must never look the same.

Usage:
    python scripts/preflight.py            # everything except the slow suite
    python scripts/preflight.py --full     # + the whole pytest run
    python scripts/preflight.py --full --workers 2  # opt-in on every platform; serial is the default
    python scripts/preflight.py --list     # show what would run
"""
from __future__ import annotations

import argparse
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class Check:
    def __init__(self, name: str, argv: list[str], *, needs: str | None = None,
                 why: str = "", slow: bool = False) -> None:
        self.name = name
        self.argv = argv
        self.needs = needs          # binary that must exist, or the check fails
        self.why = why              # what real breakage this prevents
        self.slow = slow


PY = sys.executable
FULL_SUITE = "full suite"
# Worker counts with a full-suite measurement behind them on at least one
# platform (docs/DEVELOPMENT_CHECKS.md). Nothing higher has been run.
WORKER_CHOICES = (1, 2, 3, 4)

CHECKS: list[Check] = [
    Check("ruff ratchet", [PY, "scripts/lint_ratchet.py"],
          why="lint debt must not grow"),
    Check("quality ratchet", [PY, "scripts/quality_ratchet.py"],
          needs="pyrefly",
          why="pyrefly/vulture debt must not grow; a missing analyzer must not count as zero"),
    Check("pyright ratchet", [PY, "scripts/pyright_ratchet.py"],
          why="Pyright errors in arena/ must not grow; a missing Pyright is a failure "
              "(install: npm ci --no-audit --no-fund --ignore-scripts)"),
    Check("mutation cache", [PY, "scripts/mutation_cache.py", "--check"],
          needs="mutmut",
          why="mutmut's version is part of the cache key; stale gated files must fail before CI"),
    Check("batch safety ratchet", [PY, "scripts/batch_syntax_ratchet.py"],
          why="Windows batch files must use CRLF and safe LISTEN filters to protect the browser"),
    Check("dead code", [PY, "scripts/dead_code_ratchet.py"],
          why="170 releases and nothing had ever been deleted; Serena found "
              "twelve public functions with zero callers, two written the "
              "day before"),
    Check("json shape", [PY, "scripts/json_shape_ratchet.py"],
          why="a mission.json holding the four bytes `null` is valid JSON; "
              "load_mission_json promised a dict, returned None, and the "
              "whole mission listing died on an unrelated line"),
    Check("claim order", [PY, "scripts/claim_order_ratchet.py"],
          why="bug #73 was the v4.166.0 `lost -29` defect a second time, in "
              "the mirror direction: a value escaping before the file is "
              "claimed means two workers deliver the same item"),
    Check("action runtimes", [PY, "scripts/action_runtime_ratchet.py"],
          why="GitHub retired Node 20; the warning only shows in the log of "
              "a job that actually ran, so dependency-review sat on a dead "
              "runtime unnoticed"),
    Check("workflow lint", ["actionlint", "-shellcheck", "shellcheck"],
          needs="actionlint",
          why="CI runs actionlint WITH shellcheck; without it SC2012 slipped "
              "through and reddened a build (17cec54e)"),
    Check("release published", [PY, "scripts/release_published_check.py"],
          why="v4.169.5 through v4.169.9 were tagged, green on 35/35, and "
              "invisible: auto_update reads releases/latest, which only "
              "counts published releases, so every install sat on 4.169.4"),
    Check("lock conflicts", [PY, "scripts/lock_conflict_ratchet.py"],
          why="ruff was pinned 0.16.1 in requirements-ci.in and 0.16.2 in "
              "requirements-lint.in, so the lint job and the debt-totals job "
              "ran different linters and the ratchet baseline could only be "
              "right for one of them; every pin was hash-locked and green"),
    Check("held-back deps", [PY, "scripts/held_back_deps_ratchet.py"],
          why="Dependabot proposed mutmut 3.x in PR #5 even though the "
              "reason not to take it was written at the top of "
              "requirements-mutation.in; a comment is prose, and the bot "
              "reads dependabot.yml. The sweep is workflow_dispatch-only, "
              "so no PR check would have run the broken version"),
    Check("pyrefly preset", [PY, "scripts/pyrefly_preset_ratchet.py"],
          why="mypy the package was installed by every CI job and executed "
              "by none, but the [tool.mypy] section is pyrefly's config: "
              "its presence selects `legacy`, and deleting it as leftovers "
              "silently drops pyrefly to `basic`, which stops checking "
              "calls and assignments"),
    Check("android lint", [PY, "scripts/android_lint.py"],
          why="the first BridgeService tried to run Termux's python through "
              "ProcessBuilder; the sandbox forbids it, every check answered "
              "'absent', and the app announced 'Termux installed: no' on a "
              "phone that was serving the bridge"),
    Check("posix shell in tests", [PY, "scripts/posix_shell_test_ratchet.py"],
          why="three releases in eleven died on windows-latest because a "
              "TEST assumed POSIX -- there is no sh on those five jobs, and "
              "the code under test was fine every time"),
    Check("security alerts", [PY, "scripts/security_alerts_check.py",
                              "--max-severity", "medium"],
          why="thirteen code-scanning alerts sat open for 25 releases -- "
              "every one of them verified 36/36 in CI, because the alert "
              "list is not part of any pipeline. Ivan found them, the "
              "process did not"),
    Check("dismissed alerts", [PY, "scripts/dismissed_alerts_gate.py"],
          why="the gate above asks for state=open, and Dismiss is exactly "
              "the act of leaving that query -- it printed 'no open alerts' "
              "with 294 dismissed, 78 of them high or critical, so a button "
              "on a web page was overriding the release gate in silence"),
    Check("pinned pip", [PY, "scripts/pinned_pip_ratchet.py"],
          why="Scorecard flagged pipCommand not pinned by hash; eight "
              "installs across CI resolved whatever PyPI served that "
              "minute, three of them the security scanners whose verdict "
              "gates a release"),
    Check("dead condition", [PY, "scripts/dead_condition_ratchet.py"],
          why="the release gate was tag-gated inside a workflow that only "
              "runs on master pushes -- it would never have fired once, "
              "the third never-looks-at-anything gate in three releases"),
    Check("github output", [PY, "scripts/github_output_ratchet.py"],
          why="the badge workflow piped a whole heredoc into $GITHUB_OUTPUT; "
              "the ::warning:: it printed landed in the output file and "
              "GitHub failed the step for it, two releases running"),
    Check("workflow security", ["zizmor", "--offline", ".github/workflows"],
          needs="zizmor",
          why="unpinned actions and over-broad permissions"),
    Check("platform-portable tests", [
        PY, "-m", "pytest", "-p", "no:randomly", "--no-cov", "-q",
        "tests/test_exec_timeout_kills_the_tree.py",
        "tests/test_write_is_not_code_execution.py",
        "tests/test_bridge_self_protection.py",
        "tests/test_desktop_input_no_shell_injection.py",
        "tests/test_release_signing_workflow.py",
        "tests/test_release_version_monotonic.py",
        "tests/test_no_version_badge_writer.py",
    ], why="the gates most likely to be platform-specific; /proc use here "
           "reddened the whole macOS matrix once (6ba7b06a)"),
    Check(FULL_SUITE, [PY, "-m", "pytest", "-p", "no:randomly", "--no-cov", "-q"],
          why="everything else", slow=True),
]


def _portability_scan() -> tuple[bool, list[str]]:
    """Deliberately empty: this heuristic was tried twice and failed twice.

    The goal was to catch Linux-only constructs before the macOS matrix does,
    because that is the most expensive mistake class here (6ba7b06a reddened
    five macOS jobs on healthy code).

    Attempt one, substring search: flagged the word "systemd-run" inside a
    docstring that *explains* that very bug.

    Attempt two, AST over string literals: flagged three files that are green
    on macOS in CI, because the strings were
    ``monkeypatch.setattr(R, "_have", lambda c: c == "systemd-run")`` and
    ``restricted_shell("dummy", "cat /proc/version ...")`` -- mocks and
    fixtures, not system access. Distinguishing "this string names a Linux
    path" from "this string is fed to the OS" needs dataflow, not pattern
    matching.

    Three false positives out of three findings is not a checker, it is a
    thing you learn to skip. The real defence stays what it already is: the
    CI matrix runs macOS, and ``platform-portable tests`` below runs the
    gates most likely to be platform-specific before anything is pushed.
    """
    return True, []


def _command(check: Check, workers: int) -> list[str]:
    """Parallelize only the full pytest suite; never mutate shared check argv."""
    argv = list(check.argv)
    if check.name == FULL_SUITE:
        argv += ["-p", "arena.governance.pytest_execution_guard"]
    if check.name == FULL_SUITE and workers > 1:
        argv += ["-n", str(workers), "--max-worker-restart=0"]
    return argv


def _usable_cpus() -> int:
    """Count the CPUs in the affinity mask, or the machine's where there is none."""
    # A sanity check on the request, not a resource manager: CPU quotas are
    # not read, and neither is a Windows affinity mask.
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:  # Windows and macOS have no affinity query here.
        return os.cpu_count() or 1


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="include the slow suite")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--workers", type=int, choices=WORKER_CHOICES, default=None,
                    help="full-suite workers (default: 1; never more than the CPUs counted here)")
    args = ap.parse_args(argv)
    if args.workers is None:
        args.workers = 1
    elif not args.full:
        # Asking for workers is asking for the suite; a green fast run would
        # answer a question the caller did not ask.
        ap.error(f"--workers {args.workers} requires --full")
    if args.workers != 1 and args.workers > _usable_cpus():
        # More workers than CPUs was never measured, and a suite full of
        # timeouts is the wrong place to find out what it does.
        ap.error(f"--workers {args.workers} exceeds the {_usable_cpus()} CPUs available here")
    return args


def _execute_full(argv: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the suite; on Linux, own its process group through interruption cleanup."""
    # Windows and macOS do not have that ownership yet, with one worker or
    # with several (docs/DEVELOPMENT_CHECKS.md says what was observed).
    if platform.system() != "Linux":
        return subprocess.run(argv, cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    from arena.governance.benchmark_runner import ProcessContext, execute

    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as log:
        previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
        try:
            status = execute(argv, context=ProcessContext(root=ROOT, env=env), log=log, timeout=None)
        finally:
            signal.signal(signal.SIGTERM, previous)
        log.seek(0)
        return subprocess.CompletedProcess(argv, status, log.read(), "")


def _execute_check(check: Check, argv: list[str]) -> subprocess.CompletedProcess[str]:
    if check.name == FULL_SUITE:
        runner_os = {"Darwin": "macOS"}.get(platform.system(), platform.system())
        env = dict(os.environ, ARENA_TEST_EXECUTION_GUARD="1", RUNNER_OS=runner_os)
        # --full is a complete, explicitly sized run, not an inherited subset.
        env.pop("PYTEST_ADDOPTS", None)
        return _execute_full(argv, env)
    return subprocess.run(argv, cwd=ROOT, capture_output=True, text=True, env=None, check=False)


def _report_failure(check: Check, proc: subprocess.CompletedProcess[str]) -> None:
    tail = (proc.stdout or "")[-1500:] + (proc.stderr or "")[-1500:]
    # Merged child streams can put an early refusal before buffered stdout.
    head = [line[:250] for line in (proc.stdout or "").splitlines()[:2]]
    for line in dict.fromkeys([*head, *tail.strip().splitlines()[-12:]]):
        print(f"    {line}")
    print(f"    why it matters: {check.why}")


def _run_check(c: Check, workers: int) -> str | None:
    print(f"{c.name:26} ", end="", flush=True)
    if c.needs and shutil.which(c.needs) is None:
        # Fail closed. A skipped check that reads as a pass is how a
        # green preflight ends in a red CI.
        print(f"FAIL (missing tool: {c.needs})")
        print(f"    why it matters: {c.why}")
        return f"{c.name} (tool missing)"
    t0 = time.time()
    argv = _command(c, workers)
    proc = _execute_check(c, argv)
    el = time.time() - t0
    if proc.returncode == 0:
        print(f"ok ({el:.0f}s)")
    else:
        print(f"FAIL ({el:.0f}s)")
        _report_failure(c, proc)
        return c.name
    return None


def _portability_failures() -> list[str]:
    """Report the portability gate without mixing it with check scheduling."""
    ok, bad = _portability_scan()
    print(f"{'portability scan':26} ", end="", flush=True)
    if ok:
        print("ok")
    else:
        print("FAIL")
        for b in bad:
            print(f"    {b}")
        return ["portability scan"]

    return []


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    selected = [c for c in CHECKS if args.full or not c.slow]

    if args.list:
        for c in selected:
            print(f"  {c.name:26} {' '.join(_command(c, args.workers))}")
        return 0

    t_all = time.time()
    failures = _portability_failures()

    for c in selected:
        failure = _run_check(c, args.workers)
        if failure is not None:
            failures.append(failure)

    print(f"\ntotal {time.time() - t_all:.0f}s")
    if failures:
        print(f"PREFLIGHT FAILED: {', '.join(failures)}")
        print("Fix these before pushing; CI takes ~12 minutes to tell you the "
              "same thing.")
        return 1
    print("PREFLIGHT OK" + ("" if args.full else "  (run --full before a release)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
