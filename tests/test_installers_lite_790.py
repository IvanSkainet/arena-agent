"""`install.sh` and `install.bat` leave the MCP SDK out on request, and when it would break another tool (#790)."""
# Two things are held here. ARENA_LITE=1 installs every line of requirements.txt except the SDK's, so the
# version floors of the core packages still apply. And an interpreter in which another distribution needs a
# different `mcp` (serena-agent 1.6.1 requires mcp==1.28.1) is not given the bridge's pin over it.
from __future__ import annotations

import os
import re
import subprocess  # nosec B404 -- fixed argv built below, never a shell string
import sys
import types
from pathlib import Path

import pytest

from arena.mcp import sdk_gate
from tests.test_install_termux import _bash_actually_runs as bash_actually_runs

REPO = Path(__file__).resolve().parents[1]
REQUIREMENTS = REPO / "requirements.txt"
HELPER = REPO / "scripts" / "mcp_sdk_conflict.py"
SDK_NAMES = {re.split(r"[=<>~!]", pin)[0] for pin in sdk_gate.SDK_REQUIREMENTS}

sys.path.insert(0, str(REPO / "scripts"))
import mcp_sdk_conflict  # noqa: E402


def _block(installer: str) -> str:
    """The lines of an installer between the two `requirements selection` marks."""
    text = (REPO / installer).read_text(encoding="utf-8")
    return text.split(">>> requirements selection", 1)[1].split("\n", 1)[1].split("<<< requirements selection", 1)[0].rsplit("\n", 1)[0]


def _names(lines: list[str]) -> list[str]:
    return [re.split(r"[=<>~!;\s]", line)[0] for line in lines if line.strip() and not line.startswith("#")]


def _requirement_lines() -> list[str]:
    return REQUIREMENTS.read_text(encoding="utf-8").splitlines()


def _core_names() -> list[str]:
    return [name for name in _names(_requirement_lines()) if name not in SDK_NAMES]


def _tree(tmp_path: Path, *, conflicting: str | None = None) -> tuple[Path, dict[str, str]]:
    """A stand-in install directory, and an environment in which `conflicting` (a requirement) is installed."""
    root = tmp_path / "bridge"
    (root / "scripts").mkdir(parents=True)
    (root / "requirements.txt").write_text(REQUIREMENTS.read_text(encoding="utf-8"), encoding="utf-8")
    (root / "scripts" / "mcp_sdk_conflict.py").write_text(HELPER.read_text(encoding="utf-8"), encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if key not in ("ARENA_LITE", "PYTHONPATH")}
    if conflicting:
        site = tmp_path / "site"
        info = site / "other_tool-1.0.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: other-tool\nVersion: 1.0\nRequires-Dist: {conflicting}\n", encoding="utf-8")
        env["PYTHONPATH"] = str(site)
    return root, env


def _harness_sh(root: Path) -> tuple[list[str], str]:
    """The command and the text of a script that runs the block of install.sh and prints the file chosen for pip."""
    text = ("set -u\ninfo() { echo \"INFO $*\"; }\nwarn() { echo \"WARN $*\"; }\n"
            f"PY='{sys.executable}'\nINSTALL_DIR='{root}'\nREQ_FILE=\"$INSTALL_DIR/requirements.txt\"\n"
            f"{_block('install.sh')}\necho \"===\"\ncat \"$REQ_FILE\"\n")
    return ["bash"], text


def _harness_bat(root: Path) -> tuple[list[str], str]:
    """The same for install.bat, with the line ends that cmd.exe needs."""
    text = ("@echo off\nsetlocal enabledelayedexpansion\n"
            f"set \"PYTHON=\"{sys.executable}\"\"\nset \"BRIDGE_DIR={root}\"\nset \"REQ_FILE=!BRIDGE_DIR!\\requirements.txt\"\n"
            f"{_block('install.bat')}\necho ===\ntype \"!REQ_FILE!\"\n")
    return ["cmd", "/d", "/c"], text.replace("\r\n", "\n").replace("\n", "\r\n")


def _run(harness, tmp_path: Path, *, lite: bool = False, conflicting: str | None = None) -> tuple[str, list[str]]:
    """Run the selection block of one installer; return its output and the lines of the file it would give to pip."""
    root, env = _tree(tmp_path, conflicting=conflicting)
    if lite:
        env["ARENA_LITE"] = "1"
    command, text = harness(root)
    script = tmp_path / ("harness.bat" if command[0] == "cmd" else "harness.sh")
    script.write_text(text, encoding="utf-8", newline="")
    # `bash` or `cmd` from PATH with a script this test wrote; no shell, no outside input. Running it IS the test.
    argv = [*command, str(script)]
    # nosemgrep: dangerous-subprocess-use-audit, dangerous-subprocess-use-tainted-env-args
    result = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=env, cwd=str(tmp_path), check=False)  # nosec B603 B607
    assert result.returncode == 0, result.stdout + result.stderr
    output, _, chosen = result.stdout.partition("===\n")
    return output, chosen.splitlines()


def _needs_an_interpreter_without_a_real_conflict() -> None:
    """Two tests describe an interpreter in which nothing objects to the pin; the owner's own Python is not one."""
    real = mcp_sdk_conflict.conflicts(mcp_sdk_conflict.pinned_sdk(REQUIREMENTS.read_text(encoding="utf-8")) or "")
    if real:
        pytest.skip(f"this interpreter has a real conflict: {'; '.join(real)}")


HARNESSES = [
    pytest.param(_harness_sh, id="install.sh", marks=pytest.mark.skipif(not bash_actually_runs(), reason="needs a working bash")),
    pytest.param(_harness_bat, id="install.bat", marks=pytest.mark.skipif(sys.platform != "win32", reason="needs cmd.exe")),
]


@pytest.mark.parametrize("harness", HARNESSES)
def test_by_default_the_whole_requirements_file_is_installed(harness, tmp_path: Path) -> None:
    """Nothing in the interpreter objects, so the SDK is installed with the rest."""
    _needs_an_interpreter_without_a_real_conflict()
    output, chosen = _run(harness, tmp_path)
    assert _names(chosen) == _names(_requirement_lines())
    assert "ARENA_LITE" not in output
    assert "NOT installed" not in output


@pytest.mark.parametrize("harness", HARNESSES)
def test_lite_installs_every_core_line_with_its_floor_and_no_sdk(harness, tmp_path: Path) -> None:
    """Lite is requirements.txt without the SDK, not a bare list of names: `aiohttp>=3.14.4` keeps its floor."""
    output, chosen = _run(harness, tmp_path, lite=True)
    assert _names(chosen) == _core_names()
    assert [line for line in chosen if line.startswith("aiohttp")] == [line for line in _requirement_lines() if line.startswith("aiohttp")]
    assert not SDK_NAMES & set(_names(chosen))
    assert "ARENA_LITE=1: installing the core packages only" in output


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_tool_that_needs_another_sdk_keeps_it_and_the_bridge_goes_lite(harness, tmp_path: Path) -> None:
    """A plain pip run would replace the other tool's `mcp` and only warn; the installer leaves it and says so."""
    output, chosen = _run(harness, tmp_path, conflicting="mcp==1.28.1")
    assert "other-tool 1.0 requires mcp==1.28.1" in output
    assert "The MCP SDK is NOT installed" in output
    assert "answer 503" in output
    assert _names(chosen) == _core_names()


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_tool_that_accepts_the_pinned_sdk_changes_nothing(harness, tmp_path: Path) -> None:
    """A requirement that the pin satisfies is not a conflict."""
    _needs_an_interpreter_without_a_real_conflict()
    output, chosen = _run(harness, tmp_path, conflicting="mcp>=1.0")
    assert "NOT installed" not in output
    assert _names(chosen) == _names(_requirement_lines())


def test_the_filters_of_both_installers_remove_exactly_the_sdk_lines() -> None:
    """Checked on every platform by reading the two patterns; the tests above run them."""
    sh = re.search(r"grep -v -i -E '([^']+)' \"\$REQ_FILE\"", _block("install.sh"))
    bat = re.findall(r'/c:"([^"]+)"', re.search(r"findstr /v /b /i (.+?) \"!REQ_FILE!\"", _block("install.bat")).group(1))
    assert sh
    assert bat
    lines = _requirement_lines()
    by_sh = [line for line in lines if not re.search(sh.group(1), line, re.IGNORECASE)]
    by_bat = [line for line in lines if not line.lower().startswith(tuple(prefix.lower() for prefix in bat))]
    assert _names(by_sh) == _core_names()
    assert _names(by_bat) == _core_names()
    assert set(_names(lines)) - set(_names(by_sh)) == SDK_NAMES


def test_lite_never_falls_back_to_the_bare_package_names() -> None:
    """The first version cleared REQ_FILE, which installed `aiohttp psutil websockets` with no floors."""
    for installer in ("install.sh", "install.bat"):
        assert not re.search(r'REQ_FILE=""?\s*$', _block(installer), re.MULTILINE), installer


def _distribution(name: str, *requires: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(metadata={"Name": name}, version="1.0", requires=list(requires))


@pytest.mark.parametrize(("requires", "expected"), [
    (["mcp==1.28.1"], ["tool 1.0 requires mcp==1.28.1"]),
    (["MCP<2"], ["tool 1.0 requires MCP<2"]),
    (["mcp>=1.0"], []),
    (["mcp==2.3.0"], []),
    (["mcp==1.28.1; extra == 'mcp'"], []),
    (["mcp-types==1.0", "mcpx==1.0", "not a requirement !!"], []),
    ([], []),
])
def test_only_a_requirement_on_mcp_that_excludes_the_pin_is_a_conflict(requires: list[str], expected: list[str]) -> None:
    """Other names, extras that are not selected and specifiers that allow the pin are not conflicts."""
    assert mcp_sdk_conflict.conflicts("2.3.0", [_distribution("tool", *requires)]) == expected


def test_the_helper_reads_the_pin_that_the_bridge_needs() -> None:
    """One pin: the helper takes it from the requirements.txt beside it, the gate names the same one."""
    assert mcp_sdk_conflict.REQUIREMENTS == REQUIREMENTS
    assert sdk_gate.SDK_REQUIREMENTS[0] == f"mcp=={mcp_sdk_conflict.pinned_sdk(REQUIREMENTS.read_text(encoding='utf-8'))}"


def test_the_helper_cannot_block_an_install_by_failing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing file and a file without the pin both answer 0: only a named conflict is 3."""
    monkeypatch.setattr(mcp_sdk_conflict, "REQUIREMENTS", tmp_path / "absent.txt")
    assert mcp_sdk_conflict.main() == 0
    without_pin = tmp_path / "requirements.txt"
    without_pin.write_text("aiohttp>=3.14.4\n", encoding="utf-8")
    monkeypatch.setattr(mcp_sdk_conflict, "REQUIREMENTS", without_pin)
    assert mcp_sdk_conflict.main() == 0
    assert mcp_sdk_conflict.CONFLICT == 3
