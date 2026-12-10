"""`install.sh` and `install.bat` leave the MCP SDK out on request, and when it would break another tool (#790)."""
# Two things are held here. ARENA_LITE=1 installs every line of requirements.txt except the SDK's, so the
# version floors of the core packages still apply. And an interpreter in which another distribution needs a
# different `mcp` (serena-agent 1.6.1 requires mcp==1.28.1) is not given the bridge's pin over it.
from __future__ import annotations

import functools
import importlib.util
import os
import re
import subprocess  # nosec B404 -- fixed argv built below, never a shell string
import sys
import types
import zipfile
from pathlib import Path

import pytest

from arena import sdk_conflict
from arena.mcp import sdk_gate
from tests.test_install_termux import _bash_actually_runs as bash_actually_runs

REPO = Path(__file__).resolve().parents[1]
REQUIREMENTS = REPO / "requirements.txt"
HELPER = REPO / "scripts" / "mcp_sdk_conflict.py"
SDK_NAMES = {re.split(r"[=<>~!]", pin)[0] for pin in sdk_gate.SDK_REQUIREMENTS}


def _block(installer: str, mark: str = "requirements selection") -> str:
    """The lines of an installer between the two marks of that name."""
    text = (REPO / installer).read_text(encoding="utf-8")
    return text.split(f">>> {mark}", 1)[1].split("\n", 1)[1].split(f"<<< {mark}", 1)[0].rsplit("\n", 1)[0]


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
    (root / "arena").mkdir()
    for name in ("scripts/mcp_sdk_conflict.py", "arena/__init__.py", "arena/sdk_conflict.py"):
        (root / name).write_text((REPO / name).read_text(encoding="utf-8"), encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if key not in ("ARENA_LITE", "PYTHONPATH")}
    if conflicting:
        site = tmp_path / "site"
        info = site / "other_tool-1.0.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: other-tool\nVersion: 1.0\nRequires-Dist: {conflicting}\n", encoding="utf-8")
        env["PYTHONPATH"] = str(site)
    return root, env


def _harness_sh(root: Path, venv: str = "") -> tuple[list[str], str]:
    """The command and the text of a script that runs the block of install.sh and prints the file chosen for pip."""
    # `venv` adds the fallback to the project venv: "clean" is an interpreter without the other tool, "same" has
    # it, and "only" is a venv that has it when the first Python does not.
    fallback = ""
    first = "KEPT_PYTHONPATH=\"${PYTHONPATH:-}\"\nunset PYTHONPATH\n" if venv == "only" else ""
    if venv:
        forget = {"clean": "unset PYTHONPATH\n", "only": "export PYTHONPATH=\"$KEPT_PYTHONPATH\"\n"}.get(venv, "")
        fallback = f"{forget}VENV_PY=\"$PY\"\n{_block('install.sh', 'venv requirements')}\n"
    text = ("set -u\ninfo() { echo \"INFO $*\"; }\nwarn() { echo \"WARN $*\"; }\n"
            f"PY='{sys.executable}'\nINSTALL_DIR='{root}'\nREQ_FILE=\"$INSTALL_DIR/requirements.txt\"\n"
            f"{first}{_block('install.sh')}\n{fallback}echo \"===\"\ncat \"$REQ_FILE\"\n")
    return ["bash"], text


def _harness_bat(root: Path, venv: str = "") -> tuple[list[str], str]:
    """The same for install.bat, with the line ends that cmd.exe needs."""
    fallback = ""
    first = "set \"KEPT_PYTHONPATH=!PYTHONPATH!\"\nset \"PYTHONPATH=\"\n" if venv == "only" else ""
    if venv:
        forget = {"clean": "set \"PYTHONPATH=\"\n", "only": "set \"PYTHONPATH=!KEPT_PYTHONPATH!\"\n"}.get(venv, "")
        fallback = f"{forget}{_block('install.bat', 'venv requirements')}\n"
    text = ("@echo off\nsetlocal enabledelayedexpansion\n"
            f"set \"PYTHON=\"{sys.executable}\"\"\nset \"BRIDGE_DIR={root}\"\nset \"REQ_FILE=!BRIDGE_DIR!\\requirements.txt\"\n"
            f"{first}{_block('install.bat')}\n{fallback}echo ===\ntype \"!REQ_FILE!\"\n")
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
    # nosemgrep: dangerous-subprocess-use-audit, dangerous-subprocess-use-tainted-env-args -- a script this test wrote, the environment of this test
    result = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=env, cwd=str(tmp_path), check=False)  # nosec B603 B607 -- the test's script
    assert result.returncode == 0, result.stdout + result.stderr
    output, _, chosen = result.stdout.partition("===\n")
    return output, chosen.splitlines()


def _needs_an_interpreter_without_a_real_conflict() -> None:
    """Two tests describe an interpreter in which nothing objects to the pin; the owner's own Python is not one."""
    real = sdk_conflict.conflicts(sdk_conflict.pinned_sdk(REQUIREMENTS.read_text(encoding="utf-8")) or "")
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
    # Lite installs nothing and removes nothing: an SDK that is already there keeps answering, and the message says so.
    assert "ARENA_LITE=1: installing the core packages only; unless this Python already has the SDK, MCP over HTTP answers 503" in output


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


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_project_venv_without_the_other_tool_gets_the_sdk_after_all(harness, tmp_path: Path) -> None:
    """The first Python refused pip and the installer fell back to its own venv: the conflict was not there."""
    _needs_an_interpreter_without_a_real_conflict()
    output, chosen = _run(functools.partial(harness, venv="clean"), tmp_path, conflicting="mcp==1.28.1")
    assert "The MCP SDK is NOT installed" in output
    assert "the MCP SDK is installed into it after all" in output
    assert _names(chosen) == _names(_requirement_lines())


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_project_venv_that_has_the_other_tool_too_stays_lite(harness, tmp_path: Path) -> None:
    """An existing `.venv` can hold the same tool; the second check is run in that interpreter, not assumed."""
    output, chosen = _run(functools.partial(harness, venv="same"), tmp_path, conflicting="mcp==1.28.1")
    assert "after all" not in output
    assert _names(chosen) == _core_names()


@pytest.mark.parametrize("harness", HARNESSES)
def test_lite_asked_for_by_the_owner_holds_in_the_project_venv(harness, tmp_path: Path) -> None:
    """ARENA_LITE=1 is a decision, not a conflict: the fallback venv does not undo it."""
    output, chosen = _run(functools.partial(harness, venv="clean"), tmp_path, lite=True)
    assert "after all" not in output
    assert _names(chosen) == _core_names()


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_project_venv_that_holds_the_other_tool_goes_lite_though_the_first_python_had_none(harness, tmp_path: Path) -> None:
    """The first Python had nothing against the pin and refused pip; an existing `.venv` holds the tool. It keeps its `mcp`."""
    _needs_an_interpreter_without_a_real_conflict()
    output, chosen = _run(functools.partial(harness, venv="only"), tmp_path, conflicting="mcp==1.28.1")
    assert "other-tool 1.0 requires mcp==1.28.1" in output
    assert "The MCP SDK is NOT installed" in output
    assert "project venv" in output
    assert _names(chosen) == _core_names()
    assert [line for line in chosen if line.startswith("aiohttp")] == [line for line in _requirement_lines() if line.startswith("aiohttp")]


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_project_venv_with_nothing_against_the_pin_gets_the_whole_file_and_no_warning(harness, tmp_path: Path) -> None:
    """Neither interpreter objects: the second check changes nothing and says nothing."""
    _needs_an_interpreter_without_a_real_conflict()
    output, chosen = _run(functools.partial(harness, venv="clean"), tmp_path)
    assert "NOT installed" not in output
    assert "after all" not in output
    assert _names(chosen) == _names(_requirement_lines())


@pytest.mark.parametrize("harness", HARNESSES)
def test_lite_asked_for_by_the_owner_holds_in_a_project_venv_that_was_never_checked(harness, tmp_path: Path) -> None:
    """With ARENA_LITE=1 the venv is not asked at all: the warning about its tool would be noise, the file stays lite."""
    output, chosen = _run(functools.partial(harness, venv="only"), tmp_path, lite=True, conflicting="mcp==1.28.1")
    assert "NOT installed" not in output
    assert _names(chosen) == _core_names()


def _where_the_check_cannot_run(harness):
    """The harness, in which the interpreter that has the other tool stops before the check starts (exit code 1)."""
    def build(root: Path) -> tuple[list[str], str]:
        # A `sitecustomize` that exits: Python ends with code 1 wherever PYTHONPATH names this directory.
        (root.parent / "site" / "sitecustomize.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
        return harness(root)
    return build


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_check_that_did_not_run_leaves_the_sdk_out_and_says_so(harness, tmp_path: Path) -> None:
    """Exit 1 is neither "nothing objects" (0) nor "a tool does" (3): the installer knows nothing, and pip could replace a tool's `mcp`."""
    output, chosen = _run(_where_the_check_cannot_run(harness), tmp_path, conflicting="mcp>=1.0")
    assert "The MCP SDK is NOT installed: the check for a tool that needs another version of it" in output
    assert "failed in this Python" in output
    assert "exit code 1" in output
    assert "mcp_sdk_conflict.py" in output
    assert _names(chosen) == _core_names()


def _where_the_checker_is_missing(harness):
    """The harness, in a checkout that came without `scripts/mcp_sdk_conflict.py`."""
    def build(root: Path) -> tuple[list[str], str]:
        (root / "scripts" / "mcp_sdk_conflict.py").unlink()
        return harness(root)
    return build


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_checkout_without_the_checker_gets_no_sdk_and_is_told(harness, tmp_path: Path) -> None:
    """No script is no answer either: Python exits 2 for a file it cannot open, and the SDK stays out."""
    output, chosen = _run(_where_the_checker_is_missing(harness), tmp_path, conflicting="mcp>=1.0")
    assert "failed in this Python" in output
    assert "exit code 2" in output
    assert _names(chosen) == _core_names()


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_project_venv_of_a_checkout_without_the_checker_gets_no_sdk_and_is_told(harness, tmp_path: Path) -> None:
    """The fallback asks the venv as well, and there is still nothing to ask with."""
    output, chosen = _run(_where_the_checker_is_missing(functools.partial(harness, venv="clean")), tmp_path)
    assert "failed in the project venv" in output
    assert "exit code 2" in output
    assert _names(chosen) == _core_names()


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_check_that_did_not_run_in_the_project_venv_leaves_the_sdk_out_of_it(harness, tmp_path: Path) -> None:
    """The first Python answered that nothing objects and refused pip; the venv could not answer."""
    _needs_an_interpreter_without_a_real_conflict()
    output, chosen = _run(_where_the_check_cannot_run(functools.partial(harness, venv="only")), tmp_path, conflicting="mcp>=1.0")
    assert "failed in this Python" not in output
    assert "failed in the project venv" in output
    assert "exit code 1" in output
    assert _names(chosen) == _core_names()


@pytest.mark.parametrize("harness", HARNESSES)
def test_a_project_venv_in_which_the_check_runs_gets_the_sdk_after_a_check_that_did_not(harness, tmp_path: Path) -> None:
    """A check that failed in the first Python says nothing about the venv: the venv is asked, and its answer decides."""
    _needs_an_interpreter_without_a_real_conflict()
    output, chosen = _run(_where_the_check_cannot_run(functools.partial(harness, venv="clean")), tmp_path, conflicting="mcp>=1.0")
    assert "failed in this Python" in output
    assert "nothing there objects: the MCP SDK is installed into it after all" in output
    assert _names(chosen) == _names(_requirement_lines())


def test_install_bat_filters_the_sdk_lines_the_same_way_in_both_places() -> None:
    """cmd.exe has no function to share: the filter is written twice, and the two copies have to stay one filter."""
    pattern = r"findstr /v /b /i (.+?) \"!(?:REQ_FILE|FULL_REQ)!\""
    first = re.findall(pattern, _block("install.bat"))
    second = re.findall(pattern, _block("install.bat", "venv requirements"))
    assert len(first) == 1
    assert second == first


def test_the_filters_of_both_installers_remove_exactly_the_sdk_lines() -> None:
    """Checked on every platform by reading the two patterns; the tests above run them."""
    sh = re.search(r"grep -v -i -E '([^']+)' \"\$FULL_REQ\"", _block("install.sh"))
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


class _Metadata(dict):
    """The part of a distribution's metadata that the helper reads."""

    def get_all(self, key: str) -> list[str] | None:
        return self.get(key)


def _with_extra(installed_sdk: str | None, requirement: str = 'mcp<2; extra == "server"') -> list[types.SimpleNamespace]:
    """A tool whose `server` extra carries the requirement, in an interpreter with that `mcp` (or none)."""
    tool = types.SimpleNamespace(metadata=_Metadata({"Name": "tool", "Provides-Extra": ["server"]}), version="1.0", requires=[requirement])
    sdk = [types.SimpleNamespace(metadata=_Metadata({"Name": "mcp"}), version=installed_sdk, requires=[])] if installed_sdk else []
    return [tool, *sdk]


def test_a_requirement_behind_an_extra_counts_when_the_installed_sdk_is_one_it_allows() -> None:
    """The metadata does not say which extras were asked for; an `mcp` that the extra allows says it is in use."""
    assert sdk_conflict.conflicts("2.3.0", _with_extra("1.28.1")) == ["tool 1.0 requires mcp<2"]


@pytest.mark.parametrize(("installed_sdk", "requirement"), [
    (None, 'mcp<2; extra == "server"'),
    ("2.3.0", 'mcp<2; extra == "server"'),
    ("1.28.1", 'mcp<2; extra == "client"'),
    ("1.28.1", 'mcp<2; sys_platform == "no-such-platform"'),
    ("1.28.1", 'mcp>=1; extra == "server"'),
])
def test_a_requirement_behind_an_extra_that_is_not_in_use_is_not_a_conflict(installed_sdk: str | None, requirement: str) -> None:
    """No `mcp` to break, an `mcp` the extra already rejects, an extra the tool does not offer, another platform, a pin it allows."""
    assert sdk_conflict.conflicts("2.3.0", _with_extra(installed_sdk, requirement)) == []


def test_the_installers_run_a_thin_script_and_the_logic_is_importable() -> None:
    """`AGENTS.md`: scripts stay thin. The script only finds the checkout and calls `arena.sdk_conflict.main`."""
    script = HELPER.read_text(encoding="utf-8")
    assert "from arena.sdk_conflict import main" in script
    assert "importlib.metadata" not in script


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
    assert sdk_conflict.conflicts("2.3.0", [_distribution("tool", *requires)]) == expected


def test_a_direct_url_requirement_on_mcp_is_a_conflict_named_with_its_url() -> None:
    """`mcp @ https://...whl` has an empty specifier, which contains every version; the URL does not say which one it is."""
    url = "https://example.invalid/mcp-1.28.1-py3-none-any.whl"
    found = sdk_conflict.conflicts("2.3.0", [_distribution("tool", f"mcp @ {url}")])
    assert len(found) == 1
    assert found[0].startswith("tool 1.0 requires mcp")
    assert found[0].endswith(url)


def test_a_direct_url_requirement_that_is_not_in_force_is_not_a_conflict() -> None:
    """The marker is still read: a URL requirement for another platform holds nothing here."""
    requirement = 'mcp @ https://example.invalid/mcp-1.28.1-py3-none-any.whl ; sys_platform == "no-such-platform"'
    assert sdk_conflict.conflicts("2.3.0", [_distribution("tool", requirement)]) == []


def test_the_helper_reads_the_pin_that_the_bridge_needs() -> None:
    """One pin: the helper takes it from the requirements.txt beside it, the gate names the same one."""
    assert sdk_conflict.REQUIREMENTS == REQUIREMENTS
    assert sdk_gate.SDK_REQUIREMENTS[0] == f"mcp=={sdk_conflict.pinned_sdk(REQUIREMENTS.read_text(encoding='utf-8'))}"


def test_without_a_pin_to_check_against_the_helper_does_not_answer_that_nothing_objects(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A missing file and a file without the pin: the check did not run. 0 would let an installer install over another tool's SDK."""
    monkeypatch.setattr(sdk_conflict, "REQUIREMENTS", tmp_path / "absent.txt")
    assert sdk_conflict.main([]) == sdk_conflict.NOT_CHECKED
    assert "The check did not run" in capsys.readouterr().out
    without_pin = tmp_path / "requirements.txt"
    without_pin.write_text("aiohttp>=3.14.4\n", encoding="utf-8")
    monkeypatch.setattr(sdk_conflict, "REQUIREMENTS", without_pin)
    assert sdk_conflict.main([]) == sdk_conflict.NOT_CHECKED
    assert "has no `mcp==<version>` line" in capsys.readouterr().out
    without_pin.write_bytes(b"mcp==2.3.0\n\xff\xfe not UTF-8\n")
    assert sdk_conflict.main([]) == sdk_conflict.NOT_CHECKED
    assert "cannot be read" in capsys.readouterr().out
    assert (sdk_conflict.CONFLICT, sdk_conflict.NOT_CHECKED) == (3, 1)


def test_a_parser_that_is_not_there_is_not_a_clean_check(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Neither `packaging` nor pip's copy to borrow: the scan cannot run. A0 here would let an
    installer install over another tool's SDK, and `--install` would run pip with no check at all."""
    monkeypatch.setattr(sdk_conflict, "_requirement_class", lambda: None)
    assert sdk_conflict.main([]) == sdk_conflict.NOT_CHECKED
    assert "The check did not run" in capsys.readouterr().out
    ran = _installing(monkeypatch, [])
    assert sdk_conflict.main(["--install", "mcp==2.3.0"]) == sdk_conflict.NOT_CHECKED
    assert "nothing was installed" in capsys.readouterr().out
    assert ran == []
    # No mcp pin among the pins, so no SDK can be replaced: the install goes ahead unchecking.
    assert sdk_conflict.main(["--install", "aiohttp==3.14.4"]) == 0
    assert len(ran) == 1 and ran[0][1:3] == ["-m", "pip"]


def _installing(monkeypatch: pytest.MonkeyPatch, present: list[types.SimpleNamespace], pip_exit: int = 0) -> list[list[str]]:
    """Make `present` the installed distributions, and record what would be run instead of running it."""
    ran: list[list[str]] = []

    def call(argv: list[str]) -> int:
        ran.append(argv)
        return pip_exit

    monkeypatch.setattr(sdk_conflict.importlib.metadata, "distributions", lambda: present)
    monkeypatch.setattr(sdk_conflict.subprocess, "call", call)
    return ran


def test_install_runs_no_pip_when_another_tool_needs_a_different_sdk(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The repair that a bridge without the SDK names must not break the other tool either."""
    ran = _installing(monkeypatch, [_distribution("other-tool", "mcp==1.28.1")])
    assert sdk_conflict.main(["--install", *sdk_gate.SDK_REQUIREMENTS]) == sdk_conflict.CONFLICT
    assert ran == []
    said = capsys.readouterr().out
    assert "other-tool 1.0 requires mcp==1.28.1" in said
    assert "Nothing was installed" in said


def test_install_gives_the_pins_to_the_pip_of_this_interpreter_and_returns_its_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing objects: pip runs, as arguments and not through a shell, and its failure is the failure of the command."""
    ran = _installing(monkeypatch, [_distribution("other-tool", "mcp>=2")], pip_exit=7)
    assert sdk_conflict.main(["--install", *sdk_gate.SDK_REQUIREMENTS]) == 7
    assert ran == [[sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--", *sdk_gate.SDK_REQUIREMENTS]]


def test_without_install_the_helper_still_only_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    """The installers call it with no arguments; that path must never reach pip."""
    ran = _installing(monkeypatch, [_distribution("other-tool", "mcp==1.28.1")])
    assert sdk_conflict.main([]) == sdk_conflict.CONFLICT
    assert ran == []


def test_install_with_no_pins_says_how_to_call_it_and_runs_no_pip(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """With no requirement pip would print its own error about a command that the owner never typed."""
    ran = _installing(monkeypatch, [])
    assert sdk_conflict.main(["--install"]) == sdk_conflict.USAGE
    assert ran == []
    assert "Usage: mcp_sdk_conflict.py --install" in capsys.readouterr().out


def test_an_unknown_argument_is_not_report_mode(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """A misspelled option exits with the usage and runs nothing: report mode would claim the check ran."""
    ran = _installing(monkeypatch, [])
    assert sdk_conflict.main(["--instal"]) == sdk_conflict.USAGE
    assert ran == []
    assert "Unknown arguments. Usage: mcp_sdk_conflict.py --install" in capsys.readouterr().out


def _wheels(directory: Path) -> None:
    """Empty wheels with the names and versions of the SDK pins, so that pip can install them without a network."""
    directory.mkdir()
    for pin in sdk_gate.SDK_REQUIREMENTS:
        name, version = re.split(r"[=<>~!]+", pin)
        stem = f"{name.replace('-', '_')}-{version}"
        with zipfile.ZipFile(directory / f"{stem}-py3-none-any.whl", "w") as wheel:
            wheel.writestr(f"{stem}.dist-info/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
            wheel.writestr(f"{stem}.dist-info/WHEEL", "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            wheel.writestr(f"{stem}.dist-info/RECORD", f"{stem}.dist-info/RECORD,,\n")


def _shell(command: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run the command the way an agent that read it in the 503 would: as one string, through the shell."""
    # On Windows a string is handed to CreateProcess as it is; this is the line that `shell=True` builds there.
    argv: str | list[str] = f'{os.environ.get("COMSPEC", "cmd.exe")} /d /s /c "{command}"' if os.name == "nt" else ["sh", "-c", command]
    # nosemgrep: dangerous-subprocess-use-audit, dangerous-subprocess-use-tainted-env-args -- the command the gate built, the environment of this test
    return subprocess.run(argv, capture_output=True, text=True, timeout=120, env=env, cwd=str(cwd), check=False)  # nosec B603 B607 -- the shell is under test


def test_the_command_of_the_refusal_installs_the_pins_when_run_through_a_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The quoting of the interpreter, the script and `>=` survives the shell, and pip gets exactly the pins."""
    _needs_an_interpreter_without_a_real_conflict()
    if importlib.util.find_spec("pip") is None:
        pytest.skip("this interpreter has no pip")
    monkeypatch.setattr(sdk_gate.hostplatform, "is_termux", lambda: False)
    _, env = _tree(tmp_path)
    _wheels(tmp_path / "wheels")
    target = tmp_path / "target"
    # Into a directory of the test, never into the interpreter that runs it.
    env.update(PIP_NO_INDEX="1", PIP_FIND_LINKS=str(tmp_path / "wheels"), PIP_TARGET=str(target), PIP_NO_DEPS="1")
    result = _shell(sdk_gate.install_command(), env, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(path.name.split("-")[0] for path in target.glob("*.dist-info")) == ["mcp", "python_multipart"]


def test_the_command_of_the_refusal_installs_nothing_over_another_tool_when_run_through_a_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exit 3, the tool by name, and no pip: an agent that runs the command blindly cannot do harm with it."""
    monkeypatch.setattr(sdk_gate.hostplatform, "is_termux", lambda: False)
    _, env = _tree(tmp_path, conflicting="mcp==1.28.1")
    target = tmp_path / "target"
    env.update(PIP_NO_INDEX="1", PIP_FIND_LINKS=str(tmp_path), PIP_TARGET=str(target), PIP_NO_DEPS="1")
    result = _shell(sdk_gate.install_command(), env, tmp_path)
    assert result.returncode == sdk_conflict.CONFLICT, result.stdout + result.stderr
    assert "other-tool 1.0 requires mcp==1.28.1" in result.stdout
    assert "Nothing was installed" in result.stdout
    assert not target.exists()
