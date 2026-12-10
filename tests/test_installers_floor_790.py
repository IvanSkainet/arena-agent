"""The installers refuse an interpreter older than Python 3.11 instead of installing onto it (#790)."""
# The floor moved from 3.10 to 3.11 in this PR. `install.sh` and `install.bat` ask the interpreter they chose,
# and stop; `install_windows_service.ps1` used to warn and go on. The two blocks are run here, not read: an
# interpreter is made to report an older version, which is the only part that is not real.
from __future__ import annotations

import os
import subprocess  # nosec B404 -- fixed argv built below, never a shell string
import sys
from pathlib import Path

import pytest

from tests.test_install_termux import _bash_actually_runs as bash_actually_runs
from tests.test_installers_lite_790 import REPO, _block

SERVICE = REPO / "scripts" / "install_windows_service.ps1"
# Python imports `sitecustomize` at startup from PYTHONPATH: the interpreter of this test run then answers the
# installer's question as the minor version named here. Nothing else about it changes.
REPORTS_AS = "import sys\nsys.version_info = (3, {minor}, 0, 'final', 0)\n"


def _harness_sh() -> tuple[list[str], str]:
    """The command and the text of a script that runs the floor block of install.sh and says whether it went on."""
    text = ('set -u\nerr() { echo "ERR $*"; }\n'
            f"PY='{sys.executable}'\nPYVER=reported\n{_block('install.sh', 'python floor')}\necho WENT-ON\n")
    return ["bash"], text


def _harness_bat() -> tuple[list[str], str]:
    """The same for install.bat; `:end` is the label its refusal jumps to."""
    text = ("@echo off\nsetlocal enabledelayedexpansion\n"
            f"set \"PYTHON=\"{sys.executable}\"\"\n{_block('install.bat', 'python floor')}\necho WENT-ON\n:end\n")
    return ["cmd", "/d", "/c"], text.replace("\r\n", "\n").replace("\n", "\r\n")


def _harness_venv_sh() -> tuple[list[str], str]:
    """The same for the block of install.sh that asks the project venv it fell back to."""
    text = ('set -u\nerr() { echo "ERR $*"; }\n'
            f"VENV_PY='{sys.executable}'\nVENV_DIR=/the/project/.venv\n{_block('install.sh', 'venv floor')}\necho WENT-ON\n")
    return ["bash"], text


HARNESSES = [
    pytest.param(_harness_sh, id="install.sh", marks=pytest.mark.skipif(not bash_actually_runs(), reason="needs a working bash")),
    pytest.param(_harness_bat, id="install.bat", marks=pytest.mark.skipif(sys.platform != "win32", reason="needs cmd.exe")),
]


def _run(harness, tmp_path: Path, minor: int) -> str:
    """Run the floor block of one installer with an interpreter that reports Python 3.<minor>; return its output."""
    (tmp_path / "sitecustomize.py").write_text(REPORTS_AS.format(minor=minor), encoding="utf-8")
    command, text = harness()
    script = tmp_path / ("harness.bat" if command[0] == "cmd" else "harness.sh")
    script.write_text(text, encoding="utf-8", newline="")
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    # `bash` or `cmd` from PATH with a script this test wrote; no shell, no outside input. Running it IS the test.
    argv = [*command, str(script)]
    # nosemgrep: dangerous-subprocess-use-audit, dangerous-subprocess-use-tainted-env-args -- a script this test wrote, the environment of this test
    result = subprocess.run(  # nosec B603 B607 -- `bash` or `cmd` from PATH with a script this test wrote; no outside input
        argv, capture_output=True, text=True, timeout=60, env=env, cwd=str(tmp_path), check=False)
    return result.stdout + result.stderr


@pytest.mark.parametrize("harness", HARNESSES)
def test_an_interpreter_older_than_3_11_is_refused_before_anything_is_installed(harness, tmp_path: Path) -> None:
    """Python 3.10 was supported until this PR: the installer names the floor and does not reach the next step."""
    output = _run(harness, tmp_path, 10)
    assert "3.11+" in output
    assert "WENT-ON" not in output


@pytest.mark.parametrize("minor", [11, 14])
@pytest.mark.parametrize("harness", HARNESSES)
def test_the_floor_itself_and_a_newer_python_go_on(harness, tmp_path: Path, minor: int) -> None:
    """3.11 is the floor, not the first version refused."""
    output = _run(harness, tmp_path, minor)
    assert "WENT-ON" in output
    assert "3.11+" not in output


@pytest.mark.skipif(not bash_actually_runs(), reason="needs a working bash")
def test_a_project_venv_that_is_already_there_and_older_than_3_11_is_refused(tmp_path: Path) -> None:
    """`python -m venv` over an existing `.venv` keeps its interpreter, so the floor is asked of the venv too."""
    # A directory for each run: the two `sitecustomize.py` have the same size, and written within one second
    # the second would be read from the bytecode cache of the first (seen on Windows).
    (tmp_path / "older").mkdir()
    (tmp_path / "floor").mkdir()
    output = _run(_harness_venv_sh, tmp_path / "older", 10)
    assert "ERR The project venv /the/project/.venv runs Python" in output
    assert "needs 3.11+" in output
    assert "WENT-ON" not in output
    assert "WENT-ON" in _run(_harness_venv_sh, tmp_path / "floor", 11)


def test_the_service_installer_stops_on_a_python_older_than_3_11() -> None:
    """Read, not run (PowerShell is not on every runner): below 3.11 it says so and exits; it used to warn and go on."""
    text = SERVICE.read_text(encoding="utf-8-sig")
    gate = "if ([int]$PY_MINOR -lt 11) {"
    assert gate in text
    refusal = text.split(gate, 1)[1].split("}", 1)[0]
    assert "is unsupported" in refusal
    assert "exit 1" in refusal
    assert "Warn " not in refusal


def test_the_service_installer_passes_over_an_old_python_in_a_known_directory() -> None:
    """An old interpreter in a known directory must not hide a supported one that is on PATH."""
    text = SERVICE.read_text(encoding="utf-8-sig")
    assert "if ([int]$minor -ge 11) { $PYTHON = $p; break }" in text
