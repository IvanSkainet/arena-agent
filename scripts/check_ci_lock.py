#!/usr/bin/env python3
"""Sanity-check requirements-ci.txt for environment-marker coverage.

Why this exists: uv's --universal resolver (0.12.1 observed) can drop
marker-forked dependencies on cold caches. The project now supports Python
3.11 and newer, so the lock is deliberately resolved at that floor; marker
pins needed only by older Python versions are no longer required. The lock
still has to retain pins selected by markers active at Python 3.11. Generation
alone cannot be trusted; the artifact must be verified.

Checks are cheap and stdlib-only; run before every hash-mode install.
"""
from __future__ import annotations

import re
from pathlib import Path

LOCK = Path(__file__).resolve().parent.parent / "requirements-ci.txt"

# Pins selected by markers that are active on the minimum supported Python 3.11.
# async-timeout and exceptiongroup were only required below the project floor.
REQUIRED_MARKER_PINS = {
    # coverage's tomli dependency is active on Python 3.11.
    "tomli": r"tomli==[\d.]+\s*;\s*python.*<=\s*'3\.11'",
}
# packages that must simply be present (no marker expectation)
REQUIRED_PINS = ["aiohttp", "pytest", "colorama", "requests", "ruff"]


def main() -> int:
    text = LOCK.read_text(encoding="utf-8")
    pin_lines = [ln for ln in text.splitlines() if re.match(r"^[a-zA-Z0-9_-]+==", ln)]
    problems = []

    for name, pattern in REQUIRED_MARKER_PINS.items():
        if not any(re.search(pattern, ln) for ln in pin_lines):
            problems.append(
                f"missing/wrong marker pin: {name} (expect `{pattern}`). "
                "The lock likely suffered the cold-cache marker-drop; "
                "regenerate it for Python 3.11 (see requirements-ci.in header) and rerun this check."
            )
    for name in REQUIRED_PINS:
        if not any(ln.startswith(f"{name}==") for ln in pin_lines):
            problems.append(f"missing pin: {name}")

    if problems:
        print("requirements-ci.txt FAILED marker-coverage check:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"OK: lock has {len(pin_lines)} pins incl. all marker-guarded deps")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
