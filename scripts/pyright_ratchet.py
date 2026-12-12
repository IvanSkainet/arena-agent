#!/usr/bin/env python3
"""Pyright typing ratchet: what Pyright reports in arena/ must not grow."""
# Pyright is pinned in package.json and installed by
# `npm ci --no-audit --no-fund --ignore-scripts` (node_modules/.bin/pyright);
# one found on PATH is used first.
#
# The gate fails closed (#409). Until v4.173.0 a missing Pyright printed
# `SKIP: pyright not installed on PATH`, counted as zero errors, and the step
# "Pyright typing ratchet (blocking)" was green in CI, where Pyright had never
# been installed. Now there are three results and three exit codes:
#
#     0  measured, and no file has more errors of any rule than the baseline
#     1  measured, and something grew
#     2  not measured: Pyright is missing, it crashed, it timed out, or its
#        report or the baseline cannot be read
#
# The baseline (scripts/pyright_baseline.json) counts errors per file and per
# rule, so an error fixed in one file does not pay for a new one in another.
# Pyright reads the packages of the interpreter that runs this script; the
# baseline is written with the packages of requirements-ci.txt.
#
# Usage:
#     python scripts/pyright_ratchet.py
#     python scripts/pyright_ratchet.py --write-baseline
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "scripts" / "pyright_baseline.json"
TARGET = "arena/"
TIMEOUT_S = 300
NO_RULE = "(no rule)"
INSTALL_HINT = "install it with `npm ci --no-audit --no-fund --ignore-scripts` in the repository root"

Counts = dict[str, dict[str, int]]


class CannotMeasure(Exception):
    """Pyright did not give a report that can be counted."""


def find_pyright(which: Callable[[str], str | None] = shutil.which, root: Path = ROOT) -> str | None:
    """Return the Pyright to run: the one on PATH, else the one `npm ci` installed."""
    return which("pyright") or which(str(root / "node_modules" / ".bin" / "pyright"))


def _relative(file: str, root: Path) -> str:
    """Return the path as the baseline spells it: relative to the repository, with `/`."""
    path = Path(file)
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _describe(item: dict[str, Any], root: Path) -> tuple[str, str, str]:
    """Return the file, the rule and a printable line of one diagnostic."""
    file = _relative(str(item.get("file", "")), root)
    rule = str(item.get("rule") or NO_RULE)
    row = int(item.get("range", {}).get("start", {}).get("line", -1)) + 1
    message = str(item.get("message") or "")
    first_line = message.splitlines()[0] if message else ""
    return file, rule, f"{file}:{row}: {rule}: {first_line}"


def _parse(stdout: str) -> tuple[list[Any], int, str]:
    """Return the diagnostics, the error count of the summary and the version of a report."""
    try:
        report = json.loads(stdout)
        summary = report["summary"]
        files_analyzed = int(summary["filesAnalyzed"])
        error_count = int(summary["errorCount"])
        diagnostics = report["generalDiagnostics"]
    except (ValueError, KeyError, TypeError) as exc:
        raise CannotMeasure(f"the report is not what `pyright --outputjson` writes ({exc!r})") from exc
    if not isinstance(diagnostics, list):
        raise CannotMeasure("the report's generalDiagnostics is not a list")
    if files_analyzed <= 0:
        raise CannotMeasure("Pyright analysed no file")
    return diagnostics, error_count, str(report.get("version", "unknown"))


def read_report(stdout: str, root: Path = ROOT) -> tuple[Counts, list[str], str]:
    """Count the errors of a report: counts per file and rule, a line per error, the version."""
    diagnostics, error_count, version = _parse(stdout)
    counts: Counts = {}
    lines: list[str] = []
    for item in diagnostics:
        if not isinstance(item, dict) or item.get("severity") != "error":
            continue
        file, rule, line = _describe(item, root)
        per_file = counts.setdefault(file, {})
        per_file[rule] = per_file.get(rule, 0) + 1
        lines.append(line)
    counted = sum(sum(per_file.values()) for per_file in counts.values())
    if counted != error_count:
        raise CannotMeasure(f"the summary says {error_count} errors and the list has {counted}")
    return counts, lines, version


def growth(current: Counts, baseline: Counts) -> list[str]:
    """Name every file and rule that has more errors than the baseline."""
    grown = []
    for file in sorted(current):
        for rule in sorted(current[file]):
            now, before = current[file][rule], baseline.get(file, {}).get(rule, 0)
            if now > before:
                grown.append(f"{file}: {rule}: {before} -> {now}")
    return grown


def read_baseline(path: Path = BASELINE) -> Counts:
    """Read the baseline; one that is missing or malformed cannot be compared with."""
    try:
        errors = json.loads(path.read_text(encoding="utf-8"))["errors"]
        return {str(file): {str(rule): int(n) for rule, n in rules.items()} for file, rules in errors.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CannotMeasure(f"{path.name} cannot be read ({exc!r}); write it with --write-baseline") from exc


def measure(
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., Any] = subprocess.run,
    root: Path = ROOT,
) -> tuple[Counts, list[str], str]:
    """Run Pyright on arena/ with this interpreter's packages and count its errors."""
    pyright = find_pyright(which, root)
    if pyright is None:
        raise CannotMeasure(f"Pyright is not on PATH and not in node_modules/.bin; {INSTALL_HINT}")
    try:
        proc = run(
            [pyright, "--pythonpath", sys.executable, "--outputjson", TARGET],
            cwd=str(root), capture_output=True, text=True, timeout=TIMEOUT_S, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CannotMeasure(f"Pyright did not finish in {TIMEOUT_S} s") from exc
    except OSError as exc:
        raise CannotMeasure(f"Pyright could not be started ({exc!r})") from exc
    # 0: no errors; 1: errors reported. Anything else is a crash or a bad configuration.
    if proc.returncode not in (0, 1):
        tail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise CannotMeasure(f"Pyright exited with {proc.returncode}: {tail}")
    return read_report(proc.stdout, root)


def write_baseline(counts: Counts, path: Path = BASELINE) -> None:
    """Write the counts as the new baseline."""
    payload = {
        "errorCount": sum(sum(per_file.values()) for per_file in counts.values()),
        "errors": {file: dict(sorted(counts[file].items())) for file in sorted(counts)},
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main(
    argv: list[str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., Any] = subprocess.run,
    baseline_path: Path = BASELINE,
) -> int:
    """Run the gate: 0 nothing grew, 1 something grew, 2 not measured."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--write-baseline", action="store_true")
    args = parser.parse_args(argv)

    try:
        current, lines, version = measure(which, run)
        if args.write_baseline:
            write_baseline(current, baseline_path)
            total = sum(sum(per_file.values()) for per_file in current.values())
            print(f"Pyright {version}: baseline written, {total} errors in {len(current)} files")
            return 0
        baseline = read_baseline(baseline_path)
    except CannotMeasure as exc:
        print(f"FAIL-CLOSED: Pyright did not measure arena/: {exc}", file=sys.stderr)
        return 2

    return compare(current, baseline, lines, version)


def compare(current: Counts, baseline: Counts, lines: list[str], version: str) -> int:
    """Print the result of a measurement against the baseline: 0 nothing grew, 1 something grew."""
    total = sum(sum(per_file.values()) for per_file in current.values())
    allowed = sum(sum(per_file.values()) for per_file in baseline.values())
    grown = growth(current, baseline)
    if grown:
        print(f"PYRIGHT TYPING DEBT GREW (Pyright {version}; {total} errors, baseline {allowed}):", file=sys.stderr)
        for entry in grown:
            print(f"  {entry}", file=sys.stderr)
        print("Every error Pyright reports now:", file=sys.stderr)
        for line in lines:
            print(f"  {line}", file=sys.stderr)
        return 1
    note = "" if total == allowed else " The baseline allows more: lock the lower count with --write-baseline."
    print(f"OK: Pyright {version} reports {total} errors in arena/ (baseline {allowed}); nothing grew.{note}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
