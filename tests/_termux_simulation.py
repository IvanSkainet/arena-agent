"""A fake Termux tree in which the real `scripts/install_termux.sh` runs: stub `pkg` and `pip`, a real copy of the bridge."""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install_termux.sh"


def bash_actually_runs() -> bool:
    """True only when `bash` on PATH is a working shell.

    v4.167.3: `shutil.which("bash")` is not the same question. On
    `windows-latest` GitHub ships `C:\\Windows\\System32\\bash.exe`, the
    **WSL launcher stub** -- `which` finds it, and every invocation
    prints "Windows Subsystem for Linux has no installed distributions."
    to *stdout* and exits 1. So `bash -n script.sh` returned 1 with an
    empty stderr and the assertion failed with a blank message on all
    five Windows jobs, which is exactly how it read in the CI log.

    Reproduced locally by stubbing a bash that exits 1 with an empty
    stderr; the signature matched the CI failure exactly.

    Asking "does bash work" instead of "does bash exist" is the fix.
    Anything that cannot parse a trivial script is not a shell this test
    can use.
    """
    if shutil.which("bash") is None:
        return False
    try:
        probe = subprocess.run(["bash", "-c", "exit 0"],
                               capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


SIMULATED = pytest.mark.skipif(
    not bash_actually_runs() or not sys.platform.startswith("linux"),
    reason="needs a POSIX shell on a Linux host: the installer's own "
           "self-check refuses to call a Darwin or Windows machine Android, "
           "which is correct behaviour and not something to stub out")
# Each stub appends its arguments, and the build directories it was given, to a log next to it.
LOGGING_STUB = '#!/bin/bash\necho "$(basename "$0") $* TMPDIR=${TMPDIR:-} CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-}" >> "$(dirname "$0")/calls.log"\n'
LOCKS = ("requirements-termux.txt", "requirements-termux-optional.txt", "requirements-termux-mcp.txt")


def run_in_simulated_termux(tmp_path, *, pip_tail="exit 0\n", locks=LOCKS[:1], extra_env=None):
    """Run the real installer in a fake Termux tree; return the finished process and the stub call log."""
    prefix = tmp_path / "com.termux" / "files" / "usr"
    binaries = prefix / "bin"
    binaries.mkdir(parents=True)
    for stub, tail in (("pkg", "exit 0\n"), ("pip", pip_tail)):
        path = binaries / stub
        path.write_text(LOGGING_STUB + tail, encoding="utf-8")
        path.chmod(0o755)

    bridge_dir = tmp_path / "arena-bridge"
    bridge_dir.mkdir()
    (bridge_dir / "unified_bridge.py").write_text(
        (ROOT / "unified_bridge.py").read_text(encoding="utf-8"),
        encoding="utf-8")
    shutil.copytree(ROOT / "arena", bridge_dir / "arena",
                    ignore=shutil.ignore_patterns("__pycache__"))
    # The release ships the pinned requirements files and the installer
    # refuses to run without the main one, so the simulated tree has them too.
    (bridge_dir / "scripts").mkdir()
    for lock in locks:
        shutil.copy2(ROOT / "scripts" / lock, bridge_dir / "scripts" / lock)

    env = dict(os.environ)
    env.pop("ARENA_LITE", None)
    env.update({
        "PREFIX": str(prefix),
        "ANDROID_ROOT": "/system",
        "ANDROID_DATA": "/data",
        "HOME": str(tmp_path),
        "ARENA_BRIDGE_DIR": str(bridge_dir),
        "PATH": f"{binaries}{os.pathsep}{os.environ.get('PATH', '')}",
        **(extra_env or {}),
    })

    result = subprocess.run(["bash", str(SCRIPT)], capture_output=True,
                            text=True, env=env, cwd=str(bridge_dir),
                            timeout=300)
    log = binaries / "calls.log"
    return result, bridge_dir, (log.read_text(encoding="utf-8").splitlines() if log.exists() else [])
