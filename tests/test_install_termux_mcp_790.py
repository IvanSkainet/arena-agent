"""The Android installers treat the MCP SDK as optional: its own lock, its own pip run, and an opt-out (#790)."""
from __future__ import annotations

import pathlib
import shutil
import subprocess  # nosec B404 -- this interpreter with a fixed program, never a shell string
import sys

import pytest

from tests.test_install_termux import (
    LOCKS,
    LOGGING_STUB,
    SIMULATED,
    _bash_in_simulated_termux,
    _run_in_simulated_termux,
    _simulated_termux,
    python_stub,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install_termux.sh"
BOOTSTRAP = ROOT / "scripts" / "bootstrap_android.sh"
MCP_LOCK = ROOT / "scripts" / "requirements-termux-mcp.txt"
FAILING_SDK_BUILD = LOGGING_STUB + 'case "$*" in *requirements-termux-mcp*) exit 1;; esac\nexit 0\n'
NEW_ENOUGH = {"python3": python_stub(older=False)}


def _pins(path):
    return {line.split("==")[0].strip(): line.split("==")[1].split()[0]
            for line in path.read_text(encoding="utf-8").splitlines()
            if "==" in line and not line.lstrip().startswith("#")}


@SIMULATED
def test_a_conflict_the_checker_reports_stops_the_sdk_step(tmp_path):
    """A non-zero checker report stops before Rust and pip, and the install says why (the refusal branch)."""
    result, _, calls = _run_in_simulated_termux(
        tmp_path, locks=LOCKS, stubs=NEW_ENOUGH, extra_env={"ARENA_SIM_CHECKER_EXIT": "3"})
    assert result.returncode == 0, result.stderr
    assert "another tool in this Python needs a different mcp" in result.stdout
    assert "give the bridge an interpreter of its own" in result.stdout
    assert not [call for call in calls if "requirements-termux-mcp.txt" in call]
    assert not [call for call in calls if "python-cryptography rust" in call]


@SIMULATED
@pytest.mark.parametrize("missing", ["scripts/mcp_sdk_conflict.py", "requirements.txt"])
def test_a_tree_that_cannot_be_checked_for_conflicts_gets_no_sdk(tmp_path, missing):
    """Without the checker or the pin file it reads, the step stops and names the file: it does not install unchecked."""
    # The mandatory step runs pip before the SDK step: this pip also takes the file away, as a release without it would.
    loses_the_file = LOGGING_STUB + f'rm -f "$ARENA_BRIDGE_DIR/{missing}"\nexit 0\n'
    result, bridge_dir, calls = _run_in_simulated_termux(tmp_path, locks=LOCKS, stubs={**NEW_ENOUGH, "pip": loses_the_file})
    assert result.returncode == 0, result.stderr
    assert "MCP SDK: cannot check for conflicts; missing:" in result.stdout
    assert str(bridge_dir / missing) in result.stdout
    assert not [call for call in calls if "requirements-termux-mcp.txt" in call]
    assert not [call for call in calls if "python-cryptography rust" in call]


def _refusal_command(bridge_dir, env) -> str:
    """What the gate of the bridge in `bridge_dir` names as the repair, asked of that checkout itself."""
    ask = "from arena.mcp import sdk_gate; print(sdk_gate.install_command())"
    # This interpreter with a fixed program; no shell, no outside input.
    # nosemgrep: dangerous-subprocess-use-audit, dangerous-subprocess-use-tainted-env-args
    answer = subprocess.run([sys.executable, "-c", ask], capture_output=True, text=True, timeout=60, env=env, cwd=str(bridge_dir), check=True)  # nosec B603
    return answer.stdout.strip()


@SIMULATED
def test_the_command_of_the_refusal_repairs_its_own_checkout_from_another_directory(tmp_path):
    """Run, not compared: the command the gate gives, from elsewhere, with ARENA_BRIDGE_DIR unset and a HOME that has no bridge."""
    bridge_dir, env, log = _simulated_termux(tmp_path, locks=LOCKS, stubs=NEW_ENOUGH)
    shutil.copy2(SCRIPT, bridge_dir / "scripts" / "install_termux.sh")
    # The installer's default is $HOME/arena-bridge. Here that is not the checkout, so only the command can name it.
    del env["ARENA_BRIDGE_DIR"]
    for name in ("home", "elsewhere"):
        (tmp_path / name).mkdir()
    env["HOME"] = str(tmp_path / "home")
    command = _refusal_command(bridge_dir, env)
    # The command is what an agent pastes into a shell. Running it IS the test.
    result = _bash_in_simulated_termux(command, env, tmp_path / "elsewhere")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "host class : android" in result.stdout
    sdk_step = [call for call in log.read_text(encoding="utf-8").splitlines() if "requirements-termux-mcp.txt" in call]
    assert sdk_step
    assert str(bridge_dir / "scripts" / "requirements-termux-mcp.txt") in sdk_step[0]
    assert (bridge_dir / "token.txt").is_file()


@SIMULATED
def test_the_command_of_the_refusal_installs_the_sdk_in_a_shell_that_still_exports_arena_lite(tmp_path):
    """The install was Lite because the shell exports ARENA_LITE=1. The repair is run in that shell: it must not skip again."""
    bridge_dir, env, log = _simulated_termux(tmp_path, locks=LOCKS, stubs=NEW_ENOUGH)
    shutil.copy2(SCRIPT, bridge_dir / "scripts" / "install_termux.sh")
    env["ARENA_LITE"] = "1"
    result = _bash_in_simulated_termux(_refusal_command(bridge_dir, env), env, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MCP SDK: skipped" not in result.stdout
    assert "MCP SDK: installed and hash-verified" in result.stdout
    assert [call for call in log.read_text(encoding="utf-8").splitlines() if "requirements-termux-mcp.txt" in call]


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def _sdk_block(script):
    text = script.read_text(encoding="utf-8")
    return text[text.index('MCP_LOCK="$BRIDGE_DIR'):text.index("Run this installer again to retry.")]


@SIMULATED
def test_the_mcp_sdk_is_installed_in_its_own_hash_verified_run(tmp_path):
    """The SDK lock goes to pip by itself, after the main lock."""
    result, _, calls = _run_in_simulated_termux(tmp_path, locks=LOCKS, stubs=NEW_ENOUGH)
    sdk_runs = [call for call in calls if call.startswith("pip ") and "requirements-termux-mcp.txt" in call]
    assert result.returncode == 0, result.stderr
    assert "MCP SDK: installed and hash-verified" in result.stdout
    assert len(sdk_runs) == 1
    assert "--require-hashes" in sdk_runs[0]
    assert "requirements-termux.txt" not in sdk_runs[0]


@SIMULATED
def test_the_sdk_build_gets_its_scratch_directories_under_home(tmp_path):
    """On the phone the default temp directory failed the Rust build; the installer must not rely on it."""
    _, _, calls = _run_in_simulated_termux(tmp_path, locks=LOCKS, stubs=NEW_ENOUGH)
    sdk_run = next(call for call in calls if call.startswith("pip ") and "requirements-termux-mcp.txt" in call)
    assert f"TMPDIR={tmp_path}/.cache/arena-mcp-build/tmp" in sdk_run
    assert f"CARGO_TARGET_DIR={tmp_path}/.cache/arena-mcp-build/cargo" in sdk_run
    assert not (tmp_path / ".cache" / "arena-mcp-build").exists()


@SIMULATED
def test_a_failed_sdk_build_does_not_fail_the_install(tmp_path):
    """Optional means the phone still gets a bridge, and is told what it lacks."""
    result, bridge_dir, _ = _run_in_simulated_termux(tmp_path, locks=LOCKS, stubs={**NEW_ENOUGH, "pip": FAILING_SDK_BUILD})
    assert result.returncode == 0, result.stderr
    assert "MCP SDK: not installed" in result.stdout
    # Conditional: this run installed nothing, and an SDK that was there before it still serves.
    assert "unless this Python already has the SDK, /mcp and /sse answer 503" in result.stdout
    assert (bridge_dir / "token.txt").is_file()


@SIMULATED
def test_a_python_older_than_3_11_gets_the_bridge_without_the_sdk_and_without_rust(tmp_path):
    """The SDK lock is for Python 3.11 and newer; an older one is told so before 621 MB of Rust is installed."""
    result, bridge_dir, calls = _run_in_simulated_termux(tmp_path, locks=LOCKS, stubs={"python3": python_stub(older=True)})
    assert result.returncode == 0, result.stderr
    assert "MCP SDK: needs Python 3.11 or newer" in result.stdout
    assert "MCP SDK: not installed" in result.stdout
    assert not [call for call in calls if "requirements-termux-mcp.txt" in call]
    assert not [call for call in calls if call.startswith("pkg ") and "rust" in call]
    assert (bridge_dir / "token.txt").is_file()


@pytest.mark.parametrize("script", [SCRIPT, BOOTSTRAP], ids=lambda path: path.name)
def test_the_python_version_is_checked_before_rust_is_installed(script):
    """Both installers ask first: the toolchain is useless to a Python the lock does not cover."""
    block = _sdk_block(script)
    assert block.index("sys.version_info < (3, 11)") < block.index("pkg install -y python-cryptography rust clang")


@SIMULATED
def test_arena_lite_installs_neither_the_sdk_nor_rust(tmp_path):
    """The opt-out skips the 621 MB toolchain, not only the pip run."""
    result, _, calls = _run_in_simulated_termux(tmp_path, locks=LOCKS, extra_env={"ARENA_LITE": "1"})
    assert result.returncode == 0, result.stderr
    assert "MCP SDK: skipped (ARENA_LITE=1)" in result.stdout
    assert "unless this Python already has the SDK, /mcp and /sse answer 503" in result.stdout
    assert not [call for call in calls if "requirements-termux-mcp.txt" in call]
    assert not [call for call in calls if call.startswith("pkg ") and "rust" in call]


@SIMULATED
def test_a_release_without_the_sdk_lock_still_installs(tmp_path):
    """A missing optional file is reported, and nothing is installed by name instead."""
    result, _, calls = _run_in_simulated_termux(tmp_path, locks=LOCKS[:1])
    assert result.returncode == 0, result.stderr
    assert "requirements-termux-mcp.txt is missing" in result.stdout
    assert not [call for call in calls if call.startswith("pip ") and " mcp" in call]


def test_the_mandatory_step_needs_no_rust_and_its_lock_has_no_sdk_package():
    """What every phone must install stays the aiohttp closure: no compiler toolchain, no SDK."""
    mandatory = _text()[:_text().index('MCP_LOCK="$BRIDGE_DIR')]
    assert "rust" not in [word for line in mandatory.splitlines() if "pkg install" in line for word in line.split()]
    assert not {"mcp", "pydantic-core", "rpds-py", "httpx2"} & set(_pins(ROOT / "scripts" / "requirements-termux.txt"))


def test_the_sdk_lock_pins_the_sdk_and_the_http_client_past_its_advisories():
    """The lock for Python 3.11+ takes httpx2 2.18 or newer; the 3.10 line stayed on 2.14.0."""
    pins = _pins(MCP_LOCK)
    assert pins["mcp"] == "2.3.0"
    assert tuple(int(part) for part in pins["httpx2"].split(".")[:2]) >= (2, 18)
    assert "cryptography" not in pins


def test_both_android_installers_install_the_sdk_the_same_way():
    """The one-command bootstrap and the installer share the step word for word."""
    assert _sdk_block(BOOTSTRAP) == _sdk_block(SCRIPT)
