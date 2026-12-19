"""The declared floor of `requests` in requirements.txt must exclude the releases with known advisories.

requests 2.32.0 has GHSA-9hjg-9r4m-mvj7 (fixed in 2.32.4) and GHSA-gc5v-m9x4-r6x2 (fixed in 2.33.0).
Snyk tests the declared floor, so the floor has to be 2.33.0 or higher (#482).
"""

import re
from pathlib import Path

import pytest

REQUIREMENTS = Path(__file__).resolve().parents[1] / "requirements.txt"
FIRST_FIXED = (2, 33, 0)


def requests_floor(text: str) -> tuple[int, ...] | None:
    for line in text.splitlines():
        match = re.fullmatch(r"requests>=([0-9]+(?:\.[0-9]+)*)", line.strip())
        if match:
            return tuple(int(part) for part in match.group(1).split("."))
    return None


@pytest.mark.parametrize(
    ("text", "floor"),
    [
        ("requests>=2.32\n", (2, 32)),
        ("requests>=2.33.0\n", (2, 33, 0)),
        ("psutil>=5.9\n", None),
    ],
)
def test_requests_floor_parser(text: str, floor: tuple[int, ...] | None) -> None:
    assert requests_floor(text) == floor


def test_declared_requests_floor_excludes_advisories() -> None:
    floor = requests_floor(REQUIREMENTS.read_text(encoding="utf-8"))
    assert floor is not None, "requirements.txt must declare a requests floor"
    assert floor >= FIRST_FIXED
