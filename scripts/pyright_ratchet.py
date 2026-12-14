#!/usr/bin/env python3
"""Pyright typing ratchet: what Pyright reports in arena/ must not grow."""
# Pyright is pinned in package.json and installed by
# `npm ci --no-audit --no-fund --ignore-scripts` (node_modules/.bin/pyright).
# That one is used; one found on PATH is used only when it is absent, and
# the version that ran is printed either way.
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
import os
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
# The severities `pyright --outputjson` gives a diagnostic. Only the first is counted.
SEVERITIES = ("error", "warning", "information")
# npm writes three launchers into node_modules/.bin. On Windows only the
# `.cmd` one can be started by CreateProcess; the one without an extension is
# a shell script.
LOCAL_LAUNCHER = "pyright.cmd" if os.name == "nt" else "pyright"
INSTALL_HINT = "install it with `npm ci --no-audit --no-fund --ignore-scripts` in the repository root"

Counts = dict[str, dict[str, int]]


class CannotMeasure(Exception):
    """Pyright did not give a report that can be counted."""


def find_pyright(
    which: Callable[[str], str | None] = shutil.which, root: Path = ROOT, launcher: str = LOCAL_LAUNCHER,
) -> str | None:
    """Return the Pyright to run: the pinned one `npm ci` installed, else one on PATH."""
    return which(str(root / "node_modules" / ".bin" / launcher)) or which("pyright")


def total(counts: Counts) -> int:
    """Return the number of errors in the counts."""
    return sum(sum(per_file.values()) for per_file in counts.values())


def _relative(file: str, root: Path) -> str:
    """Return the path as the baseline spells it: relative to the repository, with `/`."""
    path = Path(file)
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _is_error(item: Any) -> bool:
    """Say whether a diagnostic of the report is an error; one of no known severity is not a report."""
    if not isinstance(item, dict):
        raise CannotMeasure(f"the report has a diagnostic that is not an object ({item!r:.80})")
    # A diagnostic without a severity, or with one this script does not know, may be an error: it is not
    # passed over as "not an error".
    severity = item.get("severity")
    if severity not in SEVERITIES:
        raise CannotMeasure(f"the report has a diagnostic of an unknown severity ({severity!r:.80})")
    return severity == "error"


def _whole(value: Any) -> bool:
    """Whether a JSON value is a whole number; `true` is an `int` to Python and is not one here."""
    return isinstance(value, int) and not isinstance(value, bool)


def _count(value: Any) -> int:
    """Return a count read from JSON; `true`, a text, a fraction or a negative number is not one."""
    # `int()` would take all of them: `false` for no errors, `"0"` and `0.9` for zero.
    if not _whole(value) or value < 0:
        raise TypeError(f"{value!r} is not a count")
    return value


def _name(value: Any) -> str:
    """Return a name read from JSON; `null`, a number or an empty text is not one."""
    # `str()` would make the file `None` of a `null`, and the baseline would get that key.
    if not isinstance(value, str) or not value:
        raise TypeError(f"{value!r} is not a name")
    return value


def _describe(item: dict[str, Any], root: Path) -> tuple[str, str, str]:
    """Return the file, the rule and a printable line of one diagnostic."""
    try:
        file = _relative(_name(item["file"]), root)
        row = _count(item["range"]["start"]["line"]) + 1
        # Pyright gives no rule to some errors (a syntax error); one that is there is a name.
        rule = _name(item.get("rule", NO_RULE))
    except (KeyError, TypeError, ValueError) as exc:
        raise CannotMeasure(f"an error of the report has no file, line or rule ({exc!r})") from exc
    first_line = str(item.get("message", "")).partition("\n")[0]
    return file, rule, f"{file}:{row}: {rule}: {first_line}"


def _fields(stdout: str) -> tuple[Any, int, int, str]:
    """Return the diagnostics, the files analysed, the error count and the version of a report."""
    try:
        report = json.loads(stdout)
        summary = report["summary"]
        return (report["generalDiagnostics"], _count(summary["filesAnalyzed"]), _count(summary["errorCount"]),
                str(report.get("version", "unknown")))
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CannotMeasure(f"the report is not what `pyright --outputjson` writes ({exc!r})") from exc


def _parse(stdout: str) -> tuple[list[Any], int, str]:
    """Return the diagnostics, the error count of the summary and the version of a usable report."""
    diagnostics, files_analyzed, error_count, version = _fields(stdout)
    if not isinstance(diagnostics, list):
        raise CannotMeasure("the report's generalDiagnostics is not a list")
    if files_analyzed <= 0:
        raise CannotMeasure("Pyright analysed no file")
    return diagnostics, error_count, version


def read_report(stdout: str, root: Path = ROOT) -> tuple[Counts, list[str], str]:
    """Count the errors of a report: counts per file and rule, a line per error, the version."""
    diagnostics, error_count, version = _parse(stdout)
    counts: Counts = {}
    lines: list[str] = []
    for item in [found for found in diagnostics if _is_error(found)]:
        file, rule, line = _describe(item, root)
        per_file = counts.setdefault(file, {})
        per_file[rule] = per_file.get(rule, 0) + 1
        lines.append(line)
    if total(counts) != error_count:
        raise CannotMeasure(f"the summary says {error_count} errors and the list has {total(counts)}")
    return counts, lines, version


def _allowed(baseline: Counts, file: str, rule: str) -> int:
    """Return how many errors of the rule the baseline allows in the file."""
    return baseline.get(file, {}).get(rule, 0)


def growth(current: Counts, baseline: Counts) -> list[str]:
    """Name every file and rule that has more errors than the baseline."""
    pairs = [(file, rule) for file in sorted(current) for rule in sorted(current[file])]
    return [
        f"{file}: {rule}: {_allowed(baseline, file, rule)} -> {current[file][rule]}"
        for file, rule in pairs
        if current[file][rule] > _allowed(baseline, file, rule)
    ]


def read_baseline(path: Path = BASELINE) -> Counts:
    """Read the baseline; one that is missing or malformed cannot be compared with."""
    try:
        errors = json.loads(path.read_text(encoding="utf-8"))["errors"]
        return {str(file): {str(rule): _count(n) for rule, n in rules.items()} for file, rules in errors.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CannotMeasure(f"{path.name} cannot be read ({exc!r}); write it with --write-baseline") from exc


def _start(pyright: str, run: Callable[..., Any], root: Path) -> Any:
    """Run Pyright on arena/ with this interpreter's packages and return the finished process."""
    try:
        return run(
            [pyright, "--pythonpath", sys.executable, "--outputjson", TARGET],
            cwd=str(root), capture_output=True, text=True, encoding="utf-8", timeout=TIMEOUT_S, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CannotMeasure(f"Pyright did not finish in {TIMEOUT_S} s") from exc
    except OSError as exc:
        raise CannotMeasure(f"Pyright could not be started ({exc!r})") from exc
    except UnicodeDecodeError as exc:
        raise CannotMeasure(f"Pyright's output is not UTF-8 ({exc!r})") from exc


def measure(
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., Any] = subprocess.run,
    root: Path = ROOT,
) -> tuple[Counts, list[str], str]:
    """Run Pyright and count its errors."""
    pyright = find_pyright(which, root)
    if pyright is None:
        raise CannotMeasure(f"Pyright is not on PATH and not in node_modules/.bin; {INSTALL_HINT}")
    proc = _start(pyright, run, root)
    # 0: no errors; 1: errors reported. Anything else is a crash or a bad configuration.
    if proc.returncode not in (0, 1):
        raise CannotMeasure(f"Pyright exited with {proc.returncode}: {str(proc.stderr).strip()[-400:]}")
    return read_report(proc.stdout, root)


def write_baseline(counts: Counts, path: Path = BASELINE) -> None:
    """Write the counts as the new baseline."""
    payload = {
        "errorCount": total(counts),
        "errors": {file: dict(sorted(counts[file].items())) for file in sorted(counts)},
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _print_growth(grown: list[str], lines: list[str], header: str) -> None:
    """Print what grew, and every error of the measurement, to stderr."""
    print("\n  ".join([header, *grown]), file=sys.stderr)
    print("\n  ".join(["Every error Pyright reports now:", *lines]), file=sys.stderr)


def compare(current: Counts, baseline: Counts, lines: list[str], version: str) -> int:
    """Print the result of a measurement against the baseline: 0 nothing grew, 1 something grew."""
    grown = growth(current, baseline)
    counted = f"{total(current)} errors, baseline {total(baseline)}"
    if grown:
        _print_growth(grown, lines, f"PYRIGHT TYPING DEBT GREW (Pyright {version}; {counted}):")
        return 1
    print(f"OK: Pyright {version} reports {counted} in arena/; nothing grew.")
    if total(current) < total(baseline):
        print("The baseline allows more: lock the lower count with --write-baseline.")
    return 0


def _rewrite(current: Counts, version: str, path: Path) -> int:
    """Write the measurement as the baseline and say so."""
    write_baseline(current, path)
    print(f"Pyright {version}: baseline written, {total(current)} errors in {len(current)} files")
    return 0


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
            return _rewrite(current, version, baseline_path)
        return compare(current, read_baseline(baseline_path), lines, version)
    except CannotMeasure as exc:
        print(f"FAIL-CLOSED: Pyright did not measure arena/: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
