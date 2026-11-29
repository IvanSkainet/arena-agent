"""Walk the checkout while other test workers create and remove directories in it."""
from __future__ import annotations

import os
import time
from collections.abc import Iterator
from pathlib import Path


def is_there(path: str) -> bool:
    """False only when the system says `path` does not exist."""
    # `os.path.lexists` answers False for every error. A path that cannot be
    # looked at, an ancestor without search permission for one, would then
    # count as removed, and the walk would pass over a directory that is there.
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def gone_soon(path: str | None, patience: float = 1.0) -> bool:
    """True when `path` is shown not to exist, now or within `patience` seconds."""
    if not path:
        return False
    deadline = time.monotonic() + patience
    while is_there(path):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


def gone_or_raise(error: OSError) -> None:
    """For `os.walk(onerror=...)`: pass over a directory that is gone, raise anything else."""
    # Without a handler os.walk passes over every error, and a directory that
    # cannot be read would look the same as one that is not there.
    if isinstance(error, FileNotFoundError):
        return
    # Windows can answer "access denied" for a directory that is being
    # removed. That is passed over once the directory is gone; a directory
    # that stays and cannot be read still stops the walk.
    if isinstance(error, PermissionError) and gone_soon(error.filename):
        return
    raise error


def files_under(root: Path, skip: frozenset[str] = frozenset({".git", ".hypothesis"})) -> Iterator[Path]:
    """Every path under `root` that is not a directory, without entering a directory named in `skip`."""
    # `Path.rglob` on Python 3.11 and older raises FileNotFoundError when a
    # directory it has listed is gone by the time it opens it. In a parallel
    # run that happens: Hypothesis creates and removes directories under
    # `.hypothesis/tmp` in the checkout. `os.walk` passes over such a directory.
    for folder, subfolders, names in os.walk(root, onerror=gone_or_raise):
        subfolders[:] = [name for name in subfolders if name not in skip]
        here = Path(folder)
        for name in names:
            yield here / name
