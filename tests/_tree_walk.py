"""Walk the checkout while other test workers create and remove directories in it."""
from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path


def files_under(root: Path, skip: frozenset[str] = frozenset({".git"})) -> Iterator[Path]:
    """Every path under `root` that is not a directory, without entering a directory named in `skip`.

    `Path.rglob` on Python 3.11 and older raises FileNotFoundError when a
    directory it has listed is gone by the time it opens it. In a parallel
    run that happens: Hypothesis creates and removes directories under
    `.hypothesis/tmp` in the checkout. `os.walk` passes over such a directory.
    """
    for folder, subfolders, names in os.walk(root):
        subfolders[:] = [name for name in subfolders if name not in skip]
        here = Path(folder)
        for name in names:
            yield here / name
