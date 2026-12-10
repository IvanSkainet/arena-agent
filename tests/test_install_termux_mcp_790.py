"""The Android installers treat the MCP SDK as optional: its own lock, its own pip run, and an opt-out (#790)."""
from __future__ import annotations

import pathlib
import re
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
from tests.test_installers_lite_790 import _block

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
def test_a_checker_that_did_not_run_stops_the_sdk_step_and_is_not_called_a_conflict(tmp_path):
    """Exit 1 is "no pin to check against", not "another tool": no SDK, the code is named, and no advice about a tool that is not there."""
    result, _, calls = _run_in_simulated_termux(
        tmp_path, locks=LOCKS, stubs=NEW_ENOUGH, extra_env={"ARENA_SIM_CHECKER_EXIT": "1"})
    assert result.returncode == 0, result.stderr
    assert "the check for a tool that needs another mcp did not run (exit code 1)" in result.stdout
    assert "another tool in this Python needs a different mcp" not in result.stdout
    assert "MCP SDK: not installed by this run" in result.stdout
    assert not [call for call in calls if "requirements-termux-mcp.txt" in call or "python-cryptography rust" in call]


HOOK_PYTHON = """#!/bin/bash
echo "$(basename "$0") $*" >> "$(dirname "$0")/calls.log"
case "$*" in *connect_ex*) exit "${PROBE_EXIT:-3}";; esac
exit 0
"""


def _written_boot_hook(tmp_path, python, port=18779):
    """The autostart hook as the bootstrap writes it for the interpreter `python`, in a directory of this test."""
    text = BOOTSTRAP.read_text(encoding="utf-8")
    start = text.index('cat > "$BOOT_DIR/arena-bridge.sh" <<BOOTEOF')
    statement = text[start:text.index("\nBOOTEOF\n", start) + len("\nBOOTEOF\n")]
    boot = tmp_path / "boot"
    boot.mkdir()
    (tmp_path / "termux-wake-lock").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tmp_path / "termux-wake-lock").chmod(0o755)
    settings = f"BOOT_DIR='{boot}'\nPORT={port}\nBRIDGE_DIR='{tmp_path}'\nTOKEN_FILE='{tmp_path}/token.txt'\nMCP_PYTHON_WORD='{python}'\n"
    (tmp_path / "write.sh").write_text("set -u\n" + settings + statement, encoding="utf-8")
    return boot / "arena-bridge.sh"


@SIMULATED
@pytest.mark.parametrize(("probe", "ends", "starts"), [("3", 0, True), ("0", 0, False), ("1", 1, False), ("127", 1, False)])
def test_the_boot_hook_starts_the_bridge_only_when_its_own_check_says_the_port_is_free(tmp_path, probe, ends, starts):
    """The port check runs in the hook's interpreter: 3 is a free port, 0 a bridge that is up, and anything else is not a free port."""
    _bridge_dir, env, _log = _simulated_termux(tmp_path / "phone")
    python = tmp_path / "python"
    python.write_text(HOOK_PYTHON, encoding="utf-8")
    python.chmod(0o755)
    hook = _written_boot_hook(tmp_path, python)
    written = _bash_in_simulated_termux("bash write.sh", env, tmp_path)
    assert written.returncode == 0, written.stdout + written.stderr
    ran = _bash_in_simulated_termux(f"sh '{hook}'", {**env, "PATH": f"{tmp_path}:/usr/bin:/bin", "PROBE_EXIT": probe}, tmp_path)
    assert ran.returncode == ends, ran.stdout + ran.stderr
    assert bool(_calls(tmp_path / "calls.log", "python unified_bridge.py serve --port 18779")) is starts
    assert ("the port check could not run" in ran.stderr) is (probe in {"1", "127"})


@SIMULATED
def test_a_port_check_that_raises_is_not_a_free_port(tmp_path):
    """A port number out of range: the real interpreter raises OverflowError and exits 1, and the hook stops there."""
    _bridge_dir, env, _log = _simulated_termux(tmp_path / "phone")
    hook = _written_boot_hook(tmp_path, sys.executable, port=65536)
    assert _bash_in_simulated_termux("bash write.sh", env, tmp_path).returncode == 0
    ran = _bash_in_simulated_termux(f"sh '{hook}'", {**env, "PATH": f"{tmp_path}:/usr/bin:/bin"}, tmp_path)
    assert ran.returncode == 1, ran.stdout + ran.stderr
    assert "the port check could not run" in ran.stderr


@SIMULATED
def test_a_boot_hook_whose_interpreter_is_gone_does_not_start_anything(tmp_path):
    """The interpreter the hook was written for no longer exists: the check cannot run, and the hook says so and stops."""
    _bridge_dir, env, _log = _simulated_termux(tmp_path / "phone")
    hook = _written_boot_hook(tmp_path, tmp_path / "gone" / "python")
    assert _bash_in_simulated_termux("bash write.sh", env, tmp_path).returncode == 0
    ran = _bash_in_simulated_termux(f"sh '{hook}'", {**env, "PATH": f"{tmp_path}:/usr/bin:/bin"}, tmp_path)
    assert ran.returncode == 1
    assert "the port check could not run" in ran.stderr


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


def _refusal_command(bridge_dir, env, python=None) -> str:
    """What the gate of the bridge in `bridge_dir` names as the repair, asked of that checkout itself."""
    # The bridge of the simulated phone runs under `python`, by default the `python3` of that phone. The gate
    # names the interpreter it runs under, so the question is asked as that one: the real interpreter of the
    # tests in the command would have the installer run a real pip in it.
    ask = "import sys; sys.executable = sys.argv[1]; from arena.mcp import sdk_gate; print(sdk_gate.install_command())"
    python = python or pathlib.Path(env["PREFIX"]) / "bin" / "python3"
    asked_as = [sys.executable, "-c", ask, str(python)]
    # nosemgrep: dangerous-subprocess-use-audit, dangerous-subprocess-use-tainted-env-args -- a program fixed above, the environment of the simulated phone
    answer = subprocess.run(  # nosec B603 -- this interpreter with a program fixed above; no shell, no outside input
        asked_as, capture_output=True, text=True, timeout=60, env=env, cwd=str(bridge_dir), check=True)
    return answer.stdout.strip()


def _another_python(tmp_path, name="python", venv="venv", **what):
    """A second interpreter on the simulated phone, as a venv is: its `python`, its `pip` and their own call log."""
    binaries = tmp_path / venv / "bin"
    binaries.mkdir(parents=True)
    for program, script in {name: LOGGING_STUB + python_stub(**{"older": False, **what}), "pip": LOGGING_STUB + "exit 0\n"}.items():
        (binaries / program).write_text(script, encoding="utf-8")
        (binaries / program).chmod(0o755)
    return binaries / name, binaries / "calls.log"


def _calls(log, starts, holds=""):
    """The lines of the call log `log` that start with `starts` and hold `holds`."""
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return [line for line in lines if line.startswith(starts) and holds in line]


def _sdk_runs(log):
    """The calls of the stub `pip` beside `log` that were given the SDK lock."""
    return _calls(log, "pip ", "requirements-termux-mcp.txt")


@SIMULATED
def test_the_command_of_a_bridge_in_another_python_installs_the_sdk_into_that_python(tmp_path):
    """The bridge that refused runs from a venv. Its command, run as given, installs, checks and tests there, not in the `python3` on PATH."""
    bridge_dir, env, log = _simulated_termux(tmp_path, locks=LOCKS, stubs=NEW_ENOUGH)
    shutil.copy2(SCRIPT, bridge_dir / "scripts" / "install_termux.sh")
    python, its_log = _another_python(tmp_path)
    result = _bash_in_simulated_termux(_refusal_command(bridge_dir, env, python), env, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MCP SDK: installed and hash-verified" in result.stdout
    assert _calls(its_log, "python scripts/mcp_sdk_conflict.py")
    assert _calls(its_log, "python -m pip install ")
    sdk_run, = _sdk_runs(its_log)
    assert "--require-hashes" in sdk_run
    assert f"TMPDIR={tmp_path}/.cache/arena-mcp-build/tmp" in sdk_run
    # One interpreter for the whole run: the packages the bridge cannot start without, the import check and
    # the start command are that Python's too. The `pip` on PATH is not called at all.
    assert _calls(its_log, "pip ", "requirements-termux.txt")
    assert _calls(its_log, "python - ")
    assert f"{python} unified_bridge.py serve" in result.stdout
    assert not _calls(log, "pip ")


@SIMULATED
def test_without_a_named_interpreter_everything_goes_to_the_pip_of_python3_not_to_the_pip_on_path(tmp_path):
    """Measured on the phone: `pip` on PATH belonged to one venv and `python3` to another, and the SDK went to the first."""
    bridge_dir, env, log = _simulated_termux(tmp_path, locks=LOCKS)
    shutil.copy2(SCRIPT, bridge_dir / "scripts" / "install_termux.sh")
    python3, its_log = _another_python(tmp_path, name="python3")
    # The first directory on PATH keeps `pkg` and `pip` and loses its `python3`: that one is found in the next directory.
    first, rest = env["PATH"].split(":", 1)
    (pathlib.Path(first) / "python3").unlink()
    env["PATH"] = f"{first}:{python3.parent}:{rest}"
    result = _bash_in_simulated_termux("bash scripts/install_termux.sh", env, bridge_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MCP SDK: installed and hash-verified" in result.stdout
    assert len(_sdk_runs(its_log)) == 1
    assert _calls(its_log, "pip ", "requirements-termux.txt")
    assert not _calls(log, "pip ")


@SIMULATED
def test_start_runs_the_bridge_with_the_named_interpreter(tmp_path):
    """`--start` with ARENA_MCP_PYTHON: the bridge is started by the Python that got the packages, not by `python3`."""
    bridge_dir, env, _log = _simulated_termux(tmp_path, locks=LOCKS)
    shutil.copy2(SCRIPT, bridge_dir / "scripts" / "install_termux.sh")
    python, its_log = _another_python(tmp_path)
    env["ARENA_MCP_PYTHON"] = str(python)
    result = _bash_in_simulated_termux("bash scripts/install_termux.sh --start", env, bridge_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    served, = _calls(its_log, "python unified_bridge.py serve ")
    assert f"--token-file {bridge_dir}/token.txt --profile cautious --bind 127.0.0.1" in served


@SIMULATED
def test_the_printed_start_command_runs_an_interpreter_whose_path_has_a_space_and_a_dollar(tmp_path):
    """The command is printed to be pasted: pasted, it starts the named interpreter, whatever its path holds."""
    bridge_dir, env, _log = _simulated_termux(tmp_path, locks=LOCKS)
    shutil.copy2(SCRIPT, bridge_dir / "scripts" / "install_termux.sh")
    python, its_log = _another_python(tmp_path, venv="my $HOME venv")
    env["ARENA_MCP_PYTHON"] = str(python)
    result = _bash_in_simulated_termux("bash scripts/install_termux.sh", env, bridge_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    printed, = [line.strip() for line in result.stdout.splitlines() if line.rstrip().endswith("--profile cautious --bind 127.0.0.1")]
    assert not _calls(its_log, "python unified_bridge.py serve ")
    pasted = _bash_in_simulated_termux(printed, env, bridge_dir)
    assert pasted.returncode == 0, pasted.stdout + pasted.stderr
    assert len(_calls(its_log, "python unified_bridge.py serve ", f"--token-file {bridge_dir}/token.txt")) == 1


BOOT_HOOK = """set -u
MCP_PYTHON={given}
{block}
cat > hook.sh <<EOF
exec $MCP_PYTHON_WORD -c pass
EOF
"""


def _boot_hook(tmp_path, given, env):
    """Write the autostart line as the bootstrap does for the interpreter `given`, then run it as a boot would."""
    made = tmp_path / "made-in"
    made.mkdir()
    (made / "make.sh").write_text(BOOT_HOOK.format(given=given, block=_block("scripts/bootstrap_android.sh", "boot interpreter")), encoding="utf-8")
    written = _bash_in_simulated_termux("bash make.sh", env, made)
    assert written.returncode == 0, written.stdout + written.stderr
    # Boot: another directory, a PATH without the venv, and a variable named like the one in the path.
    boot = {**env, "PATH": "/usr/bin:/bin", "X": "/somewhere/else"}
    return _bash_in_simulated_termux(f"sh '{made}/hook.sh'", boot, tmp_path)


@SIMULATED
@pytest.mark.parametrize("how", ["absolute", "found on PATH"])
def test_the_boot_hook_starts_the_interpreter_the_install_used(tmp_path, how):
    """A path with a space and `$X` in it, and a bare name found through PATH: at boot both are that one program."""
    _bridge_dir, env, _log = _simulated_termux(tmp_path)
    python, its_log = _another_python(tmp_path, name="venv-python", venv="my $X venv")
    env["PATH"] = f"{python.parent}:{env['PATH']}"
    given = {"absolute": "'" + str(python) + "'", "found on PATH": "venv-python"}[how]
    ran = _boot_hook(tmp_path, given, env)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert len(_calls(its_log, "venv-python -c pass")) == 1


def test_the_bootstrap_installs_tests_and_starts_with_the_one_interpreter():
    """The bootstrap downloads a release, so it is read, not run: no bare `pip`, and no bridge started by another name."""
    code = "\n".join(line for line in BOOTSTRAP.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#"))
    assert code.count("pip install") == code.count('"$MCP_PYTHON" -m pip install') == 4
    assert code.count("unified_bridge.py serve") == 2
    assert 'nohup "$MCP_PYTHON" unified_bridge.py serve' in code
    assert "exec $MCP_PYTHON_WORD unified_bridge.py serve" in code
    assert '"$MCP_PYTHON" - <<\'PY\' || die "the bridge does not import here' in code


@SIMULATED
def test_a_refusal_that_a_second_run_would_repeat_does_not_end_with_run_it_again_to_retry(tmp_path):
    """Another tool's SDK, a venv without `cryptography`: the same run again ends the same way."""
    bridge_dir, env, _log = _simulated_termux(tmp_path, locks=LOCKS)
    shutil.copy2(SCRIPT, bridge_dir / "scripts" / "install_termux.sh")
    python, _its_log = _another_python(tmp_path, blind=True)
    env["ARENA_MCP_PYTHON"] = str(python)
    result = _bash_in_simulated_termux("bash scripts/install_termux.sh", env, bridge_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "does not see the cryptography package" in result.stdout
    assert "The lines above say why; run this installer again once that is dealt with." in result.stdout
    assert "again to retry" not in result.stdout


@SIMULATED
def test_the_simulated_phone_never_reaches_the_pip_of_this_machine(tmp_path):
    """No stand-in is asked for, the SDK lock is the real one: the SDK run still ends in the stand-in `pip`."""
    result, _bridge_dir, calls = _run_in_simulated_termux(tmp_path, locks=LOCKS)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "MCP SDK: installed and hash-verified" in result.stdout
    assert len([call for call in calls if call.startswith("pip ") and "requirements-termux-mcp.txt" in call]) == 1


@SIMULATED
def test_the_python_of_the_bridge_is_the_one_whose_version_decides(tmp_path):
    """The `python3` on PATH is new enough; the interpreter the command names is not, and it is the one the bridge would run in."""
    bridge_dir, env, log = _simulated_termux(tmp_path, locks=LOCKS, stubs=NEW_ENOUGH)
    shutil.copy2(SCRIPT, bridge_dir / "scripts" / "install_termux.sh")
    python, its_log = _another_python(tmp_path, older=True)
    result = _bash_in_simulated_termux(_refusal_command(bridge_dir, env, python), env, tmp_path)
    assert result.returncode != 0
    assert f"this release needs Python 3.11 or newer, and {python} is " in result.stderr
    assert not _calls(its_log, "pip ") and not _calls(log, "pip ")
    assert not _calls(log, "pkg ", "rust")


@SIMULATED
def test_a_python_that_does_not_see_the_cryptography_of_termux_is_told_so_before_pip_refuses(tmp_path):
    """Measured on the phone: in a plain venv pip refuses the lock over the unpinned `cryptography`, and a retry changes nothing."""
    bridge_dir, env, log = _simulated_termux(tmp_path, locks=LOCKS, stubs=NEW_ENOUGH)
    shutil.copy2(SCRIPT, bridge_dir / "scripts" / "install_termux.sh")
    python, its_log = _another_python(tmp_path, blind=True)
    result = _bash_in_simulated_termux(_refusal_command(bridge_dir, env, python), env, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"MCP SDK: {python} does not see the cryptography package that pkg installed" in result.stdout
    assert "MCP SDK: installed and hash-verified" not in result.stdout
    assert not _sdk_runs(its_log) and not _sdk_runs(log)


@SIMULATED
def test_an_sdk_that_the_python_of_the_bridge_cannot_import_is_not_called_installed(tmp_path):
    """The pip run ended without an error and the interpreter still cannot load the SDK: that is not "installed"."""
    stubs = {"python3": python_stub(older=False, no_sdk=True)}
    result, _, calls = _run_in_simulated_termux(tmp_path, locks=LOCKS, stubs=stubs)
    assert result.returncode == 0, result.stderr
    assert [call for call in calls if call.startswith("pip ") and "requirements-termux-mcp.txt" in call]
    assert "MCP SDK: pip finished without an error, but python3 cannot import the SDK" in result.stdout
    assert "MCP SDK: installed and hash-verified" not in result.stdout
    assert "MCP SDK: not installed by this run" in result.stdout


def test_the_directory_named_mcp_in_the_release_is_not_taken_for_the_sdk():
    """Seen on the phone: from the checkout `import mcp` finds the directory `mcp/` of the release and succeeds without an SDK."""
    asked = re.search(r"\"\$MCP_PYTHON\" -c '(import mcp[^']*)'", _text())
    assert asked
    assert (ROOT / "mcp").is_dir()
    # `-S` leaves site-packages out: this interpreter as one that has no SDK, in the directory the installer runs in.
    argv = [sys.executable, "-S", "-c", asked.group(1)]
    # nosemgrep: dangerous-subprocess-use-audit -- this interpreter; the program is one line of the installer of this repository
    answer = subprocess.run(  # nosec B603 -- this interpreter with a program read from this repository; no shell
        argv, capture_output=True, text=True, timeout=60, cwd=str(ROOT), check=False)
    assert answer.returncode != 0
    assert "No module named 'mcp.server'" in answer.stderr


@SIMULATED
def test_an_interpreter_that_cannot_be_run_stops_the_install_and_is_named(tmp_path):
    """ARENA_MCP_PYTHON that points nowhere: there is no bridge to install for; the run stops before pip and says what it was given."""
    gone = tmp_path / "gone" / "python"
    result, _, calls = _run_in_simulated_termux(tmp_path, locks=LOCKS, stubs=NEW_ENOUGH, extra_env={"ARENA_MCP_PYTHON": str(gone)})
    assert result.returncode != 0
    assert f"ARENA_MCP_PYTHON={gone} is not a program that can be run" in result.stderr
    assert "Import check passed" not in result.stdout
    assert not [call for call in calls if call.startswith("pip ") or "python-cryptography rust" in call]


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
    return text[text.index('MCP_LOCK="$BRIDGE_DIR'):text.index("run this installer again once that is dealt with.")]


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
def test_a_python_older_than_3_11_is_refused_before_anything_is_installed(tmp_path):
    """The floor of the release is 3.11, on the phone as on the desktop: an older Python gets no packages and no bridge."""
    result, bridge_dir, calls = _run_in_simulated_termux(tmp_path, locks=LOCKS, stubs={"python3": python_stub(older=True)})
    assert result.returncode != 0
    assert "this release needs Python 3.11 or newer, and python3 is " in result.stderr
    assert not [call for call in calls if call.startswith("pip ") or "rust" in call]
    assert not (bridge_dir / "token.txt").exists()


@pytest.mark.parametrize("script", [SCRIPT, BOOTSTRAP], ids=lambda path: path.name)
def test_the_python_floor_is_asked_before_anything_is_installed(script):
    """Both installers ask first: no package and no toolchain goes to a Python the locks do not cover."""
    text = script.read_text(encoding="utf-8")
    assert text.count("sys.version_info < (3, 11)") == 1
    assert text.index("sys.version_info < (3, 11)") < text.index("-m pip install")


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
