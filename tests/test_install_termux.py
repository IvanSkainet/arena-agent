"""The Termux installer must stay safe and must stay honest.

A phone is not a desktop. It roams between untrusted networks, so the
one thing this installer must never do is casually bind an owner-shell
bridge to every interface. It also must not claim success before the
bridge has been shown to import on the device -- "green != works"
applies hardest on a platform CI cannot reach.

These are static checks on the script text plus a real execution
against a simulated Termux tree. They exist because the phone itself is
not available to CI, so the alternative detector is the operator
discovering it in a coffee shop.
"""
from __future__ import annotations

import os
import pathlib
import shutil
import stat
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install_termux.sh"


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_the_installer_exists_and_is_executable():
    """The exec bit must be recorded in git, not merely on this disk.

    First version checked `os.stat` and went red on all fifteen CI jobs:
    the file had been committed 100644, and `core.fileMode=false` in the
    sandbox meant a local `chmod +x` never staged. Worse, checking the
    filesystem cannot work on Windows at all -- there is no POSIX exec
    bit there, so the test would have stayed red on five jobs even after
    the mode was fixed.

    Git's index is the portable source of truth: a mode of 100755 is
    what gets checked out on the phone, which is the only place that
    matters.
    """
    assert SCRIPT.is_file(), "scripts/install_termux.sh is missing"

    if shutil.which("git") is None:  # pragma: no cover - git is always there
        pytest.skip("git unavailable")
    result = subprocess.run(
        ["git", "ls-files", "-s", "--", "scripts/install_termux.sh"],
        capture_output=True, text=True, cwd=str(ROOT))
    if result.returncode != 0 or not result.stdout.strip():
        pytest.skip("not a git checkout")

    mode = result.stdout.split()[0]
    assert mode == "100755", (
        f"installer is committed as {mode}; it must be 100755 so it is "
        f"executable when checked out on the phone. Fix with:\n"
        f"    git update-index --chmod=+x scripts/install_termux.sh")

    # Where the OS does model an exec bit, the working tree should agree.
    if os.name == "posix":
        assert SCRIPT.stat().st_mode & stat.S_IXUSR, (
            "committed 100755 but not executable in the working tree")


def test_it_never_binds_to_every_interface_by_default():
    """The security property, asserted on the command it actually runs.

    An owner-shell bridge on 0.0.0.0 on public Wi-Fi is a remote shell
    handed to whoever shares the network. The default must be loopback;
    widening is the operator's explicit decision, over Tailscale.
    """
    text = _text()
    run_line = [ln for ln in text.splitlines() if ln.startswith("RUN_CMD=")]
    assert run_line, "RUN_CMD not found -- did the script change shape?"
    assert "--bind 127.0.0.1" in run_line[0], (
        f"default run command does not bind to loopback: {run_line[0]}")
    assert "0.0.0.0" not in run_line[0], (
        "the default run command binds to every interface")


def test_it_warns_about_binding_widely():
    """Refusing silently teaches nothing; the script must say why."""
    text = _text()
    assert "0.0.0.0" in text, "no mention of the wide-bind hazard at all"
    assert "Tailscale" in text, "no safe alternative offered"


def test_it_verifies_the_bridge_imports_before_claiming_success():
    """Green != works: the install must prove itself on the device."""
    text = _text()
    assert "import unified_bridge" in text, (
        "installer never checks that the bridge imports on the phone")
    assert "hostplatform" in text, (
        "installer never confirms it is actually on Android")


def test_it_refuses_to_run_outside_termux():
    text = _text()
    assert "PREFIX" in text and "ANDROID_ROOT" in text, (
        "installer does not check it is running on a phone")
    assert "set -euo pipefail" in text, "script does not fail closed"


def test_dependencies_are_hash_pinned_not_installed_by_name():
    """Scorecard #317/#318/#319: bare `pip install` is a supply-chain hole.

    Three medium alerts fired on this script for `pip install aiohttp`
    and `pip install psutil`. Unpinned is bad anywhere; here the
    artifact lands on the operator's phone and is imported by a bridge
    holding shell access on a device that roams between untrusted
    networks. A typosquat arrives with execution rights.
    """
    text = _text()
    assert "--require-hashes" in text, (
        "the installer no longer verifies dependency hashes")
    assert "requirements-termux.txt" in text

    offenders = [
        line.strip() for line in text.splitlines()
        if "pip install" in line
        and "--require-hashes" not in line
        and not line.strip().startswith("#")
    ]
    assert not offenders, (
        "these pip invocations install by name without hash verification, "
        "which is what Scorecard flagged:\n  " + "\n  ".join(offenders))


def test_a_hash_mismatch_is_never_worked_around():
    """The failure path must not teach the operator to disable the check.

    A `die` message suggesting `--no-deps` would undo the fix the moment
    a pin goes stale. It must point at refreshing pins on a trusted
    machine instead.
    """
    text = _text()
    assert "HASH MISMATCH" in text, (
        "the installer does not explain what a hash failure means")
    assert "refresh_termux_requirements.py" in text, (
        "no recovery path offered for stale pins")
    for escape in ("--no-deps", "--trusted-host", "--index-url",
                   "PIP_NO_VERIFY", "--break-system-packages"):
        assert escape not in text, (
            f"installer offers {escape} as a workaround; a documented "
            f"bypass is the same as no check")


def test_psutil_is_installed_separately_so_it_cannot_abort_the_install():
    """v4.167.6, found on real hardware: `pip install -r` is all-or-nothing.

    psutil was in the main requirements file. On a POCO F7 Pro
    (Android 16, arm64-v8a) the first real on-device install died with

        platform android is not supported
        ERROR: Failed to build 'psutil' when getting requirements to
        build wheel
        ERROR: dependency install failed

    psutil's build backend rejects Android outright -- no wheel exists
    and the sdist will not compile -- so a single pip run containing it
    can never succeed there, and it took aiohttp down with it.

    Every psutil import in the bridge is lazy and guarded. "Optional"
    has to mean the install survives without it; it did not. The two
    files must therefore stay separate, and the optional run must not be
    able to abort the script.
    """
    text = _text()
    assert "requirements-termux-optional.txt" in text, (
        "optional extras are no longer installed separately; a psutil "
        "failure will abort the whole install again")

    # Check requirement LINES, not the whole text: the header explains
    # why psutil is absent and mentions it by name. A gate that trips on
    # its own documentation is a false positive, and those are worse
    # than no gate.
    core = ROOT / "scripts" / "requirements-termux.txt"
    core_pins = [ln.split("==")[0].strip()
                 for ln in core.read_text(encoding="utf-8").splitlines()
                 if "==" in ln and not ln.lstrip().startswith("#")]
    assert "psutil" not in core_pins, (
        "psutil is back in the mandatory requirements file; it cannot "
        "build on Android and will abort every on-device install")

    optional = ROOT / "scripts" / "requirements-termux-optional.txt"
    assert optional.is_file(), "the optional requirements file is missing"
    assert "psutil==" in optional.read_text(encoding="utf-8")

    # The optional install must be in a condition, never a bare command
    # whose failure trips `set -e`.
    lines = text.splitlines()
    installs = [ln for ln in lines
                if "pip install" in ln and "$OPTIONAL" in ln]
    assert installs, "the optional file is referenced but never installed"

    # It must run inside a condition. A bare `pip install` here would
    # abort the script under `set -euo pipefail` -- which is exactly the
    # bug: an optional dependency that can kill the install.
    for line in installs:
        stripped = line.strip()
        guarded = (stripped.startswith(("if ", "&&", "||"))
                   or "||" in stripped
                   or "&&" in stripped)
        assert guarded, (
            f"optional install is not guarded and will abort under "
            f"`set -euo pipefail`: {stripped}")


def test_psutil_stays_optional_at_runtime():
    """Pinned does not mean mandatory.

    Every psutil import in the bridge is lazy and guarded and the bridge
    degrades honestly without it -- measured. If a future edit makes a
    missing psutil fatal, Termux installs start failing on devices where
    it will not build.
    """
    text = _text()
    lines = text.splitlines()
    checks = [i for i, ln in enumerate(lines)
              if "pip install" in ln and "$OPTIONAL" in ln]
    assert checks, "the installer no longer installs the optional extras"
    block = lines[checks[0]:checks[0] + 6]
    assert not any("die " in ln for ln in block), (
        "a missing psutil now aborts the install; it must degrade:\n"
        + "\n".join(block))

    # aiohttp, by contrast, must stay fatal: a "successful" install that
    # cannot serve is worse than a failed one.
    assert any("dependency install failed" in ln for ln in lines), (
        "a failed dependency install no longer aborts")


def test_the_pinned_requirements_file_is_well_formed():
    """A pin file pip cannot parse is a pin file that never runs.

    Structure, not versions: versions move, the shape must not. Every
    requirement needs at least one sha256, because `--require-hashes`
    rejects the entire file over a single entry without digests -- and
    the operator would meet that failure on the phone.
    """
    import re

    pins = ROOT / "scripts" / "requirements-termux.txt"
    assert pins.is_file(), "the pinned requirements file is missing"

    body = [ln.rstrip() for ln in pins.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]
    assert body, "the pin file contains no requirements"

    requirement = re.compile(r"^[A-Za-z0-9._-]+==[A-Za-z0-9.+!-]+ \\$")
    digest = re.compile(r"^ {4}--hash=sha256:[0-9a-f]{64}( \\)?$")

    packages = 0
    hashes_for_current = 0
    for line in body:
        if requirement.match(line):
            if packages:
                assert hashes_for_current, "a requirement carried no hashes"
            packages += 1
            hashes_for_current = 0
        elif digest.match(line):
            hashes_for_current += 1
        else:
            raise AssertionError(f"unparseable line in pin file: {line!r}")
    assert hashes_for_current, "the last requirement carried no hashes"

    assert any(ln.startswith("aiohttp==") for ln in body), "aiohttp is not pinned"
    assert packages >= 5, (
        f"only {packages} packages pinned; transitive dependencies are "
        f"missing and --require-hashes will reject the install")


def _bash_actually_runs() -> bool:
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


@pytest.mark.skipif(not _bash_actually_runs(),
                    reason="no working bash (a WSL stub on PATH is not a shell)")
def test_the_script_is_syntactically_valid():
    result = subprocess.run(["bash", "-n", str(SCRIPT)],
                            capture_output=True, text=True)
    assert result.returncode == 0, (
        f"bash -n failed rc={result.returncode}\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}")


def test_the_installer_has_no_carriage_returns():
    """CRLF would break the script on the phone, and git may introduce it.

    There is no `.gitattributes` in this repo, so a Windows clone with
    the default `core.autocrlf=true` checks `.sh` files out with CRLF.
    Bash then fails on `for arg in "$@"; do\\r` -- verified locally: the
    LF copy parses clean, the CRLF copy dies with
    `syntax error near unexpected token $'do\\r'`.

    The installer is fetched onto the phone, so this must be pinned in
    the file itself rather than trusted to checkout settings.
    """
    raw = SCRIPT.read_bytes()
    assert b"\r\n" not in raw, (
        "install_termux.sh contains CRLF line endings; bash on the phone "
        "will fail with `syntax error near unexpected token $'do\\r'`")


SIMULATED = pytest.mark.skipif(
    not _bash_actually_runs() or not sys.platform.startswith("linux"),
    reason="needs a POSIX shell on a Linux host: the installer's own "
           "self-check refuses to call a Darwin or Windows machine Android, "
           "which is correct behaviour and not something to stub out")
# Each stub appends its arguments, and the build directories it was given, to a log next to it.
LOGGING_STUB = '#!/bin/bash\necho "$(basename "$0") $* TMPDIR=${TMPDIR:-} CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-}" >> "$(dirname "$0")/calls.log"\n'
LOCKS = ("requirements-termux.txt", "requirements-termux-optional.txt", "requirements-termux-mcp.txt")


# Answers the installer's "is this Python older than 3.11" question as told, and is the real Python otherwise.
# `-m pip` goes to the stub `pip` next to it: the real one would install into the interpreter that runs the tests.
# It does not serve: `--start` ends in `exec <python> unified_bridge.py serve`, and a test must not leave a bridge behind.
PYTHON_STUB = "".join((
    '#!/bin/bash\ncase "$*" in\n',
    '*"sys.version_info < (3, 11)"*) exit {older};;\n*"import cryptography"*) exit {blind};;\n*"import mcp.server"*) exit {no_sdk};;\n',
    '*"unified_bridge.py serve"*) exit 0;;\nesac\n',
    'if [ "$1 $2" = "-m pip" ]; then shift 2; exec "$(dirname "$0")/pip" "$@"; fi\n',
    'exec "{python}" "$@"\n',
))


def python_stub(*, older: bool, blind: bool = False, no_sdk: bool = False) -> str:
    """A `python3` for the simulated tree: older than 3.11 or not, blind to the `cryptography` of Termux or not, able to import `mcp` or not."""
    return PYTHON_STUB.format(older=int(older), blind=int(blind), no_sdk=int(no_sdk), python=sys.executable)


def _simulated_termux(tmp_path, *, stubs=None, locks=LOCKS[:1], extra_env=None):
    """Build a fake Termux tree; return the checkout in it, the environment of that phone and the stub call log."""
    # `stubs` maps a command name to the script that stands in for it; `pkg` and `pip` succeed unless replaced.
    # `python3` is a stand-in too, always: the installer runs `python3 -m pip` for the SDK, and the `python3` of
    # the machine would run the real pip, download and build the SDK and install it into the test interpreter.
    prefix = tmp_path / "com.termux" / "files" / "usr"
    binaries = prefix / "bin"
    binaries.mkdir(parents=True)
    succeeds = LOGGING_STUB + "exit 0\n"
    for name, script in {"pkg": succeeds, "pip": succeeds, "python3": python_stub(older=False), **(stubs or {})}.items():
        path = binaries / name
        path.write_text(script, encoding="utf-8")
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
    # A release ships the conflict checker and the pin file it reads; the SDK step fails closed without them.
    # The checker itself is stubbed: these tests are the installation path, and the real checker reads the
    # test interpreter's installed distributions, which would make the result depend on the machine.
    (bridge_dir / "requirements.txt").write_text((ROOT / "requirements.txt").read_text(encoding="utf-8"), encoding="utf-8")
    (bridge_dir / "scripts" / "mcp_sdk_conflict.py").write_text(
        "# simulated install: the checker answers with the status the test's environment asks for\n"
        "import os\n"
        "raise SystemExit(int(os.environ.get('ARENA_SIM_CHECKER_EXIT', '0')))\n", encoding="utf-8")

    env = dict(os.environ)
    for inherited in ("ARENA_LITE", "ARENA_MCP_PYTHON"):
        env.pop(inherited, None)
    env.update({
        "PREFIX": str(prefix),
        "ANDROID_ROOT": "/system",
        "ANDROID_DATA": "/data",
        "HOME": str(tmp_path),
        "ARENA_BRIDGE_DIR": str(bridge_dir),
        "PATH": f"{binaries}{os.pathsep}{os.environ.get('PATH', '')}",
        # For the day a stand-in is bypassed: a real pip that is reached after all downloads and builds nothing.
        "PIP_NO_INDEX": "1",
        **(extra_env or {}),
    })
    return bridge_dir, env, binaries / "calls.log"


def _run_in_simulated_termux(tmp_path, *, stubs=None, locks=LOCKS[:1], extra_env=None):
    """Run the real installer in a fake Termux tree; return the finished process and the stub call log."""
    bridge_dir, env, log = _simulated_termux(tmp_path, stubs=stubs, locks=locks, extra_env=extra_env)
    result = subprocess.run(["bash", str(SCRIPT)], capture_output=True,
                            text=True, env=env, cwd=str(bridge_dir),
                            timeout=300)
    return result, bridge_dir, (log.read_text(encoding="utf-8").splitlines() if log.exists() else [])


def _bash_in_simulated_termux(command, env, cwd):
    """Run one command line with bash in the environment of the fake phone, as the user who pastes it would."""
    # The caller is marked SIMULATED, so there is a bash; the command is one this repository generated.
    # nosemgrep: dangerous-subprocess-use-audit, dangerous-subprocess-use-tainted-env-args -- a command this repository generated, in a simulated phone
    return subprocess.run(  # nosec B603 B607 -- `bash` from PATH is the shell the command is written for; no outside input
        ["bash", "-c", command], capture_output=True, text=True, timeout=300, env=env, cwd=str(cwd), check=False)


@SIMULATED
def test_it_runs_end_to_end_against_a_simulated_termux(tmp_path):
    """Execute it, do not just read it.

    Builds a fake Termux tree -- a `com.termux` PREFIX, stub `pkg` and
    `pip` on PATH, ANDROID_ROOT set -- and runs the real script against
    a real copy of the bridge. This is the closest thing to a phone that
    CI can offer, and it caught a duplicated `--bind` flag in the
    Tailscale hint that reading the script had missed.
    """
    result, bridge_dir, _ = _run_in_simulated_termux(tmp_path)
    assert result.returncode == 0, (
        f"installer failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}")

    # It must have detected Android, not merely finished.
    assert "host class : android" in result.stdout, result.stdout
    assert "role       : on-device" in result.stdout, result.stdout

    # A token must exist and be owner-only.
    token_file = bridge_dir / "token.txt"
    assert token_file.is_file(), "no token generated"
    assert token_file.read_text(encoding="utf-8").strip().startswith("qaz_")
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600, (
        "token file is not owner-only")

    # And no suggested command may bind wide.
    for line in result.stdout.splitlines():
        if "unified_bridge.py serve" in line:
            assert "0.0.0.0" not in line, f"wide bind suggested: {line}"
            # A malformed hint (two --bind flags) would not run.
            assert line.count("--bind") <= 1, f"duplicated --bind: {line}"


@pytest.mark.skipif(
    not _bash_actually_runs() or not sys.platform.startswith("linux"),
    reason="needs a POSIX shell on a Linux host")
def test_it_refuses_a_non_termux_host(tmp_path):
    """Reverse sabotage: running this on a desktop must abort, not proceed."""
    env = dict(os.environ)
    env.pop("PREFIX", None)
    env.pop("ANDROID_ROOT", None)
    result = subprocess.run(["bash", str(SCRIPT)], capture_output=True,
                            text=True, env=env, cwd=str(tmp_path), timeout=120)
    assert result.returncode != 0, "installer ran happily on a non-phone"
    assert "Termux" in result.stderr or "Termux" in result.stdout


# ------------------------------------------------------------ bootstrap

BOOTSTRAP = ROOT / "scripts" / "bootstrap_android.sh"


def test_the_one_command_bootstrap_exists_and_is_executable():
    """v4.168.0: seven manual steps is a developer workflow, not an install.

    The operator's verdict on the previous instructions -- install
    unzip, mkdir, find the downloaded zip, unzip with the right
    --strip-components, run a second script -- was "not everyone will
    climb into Termux to get who-knows-what". He was right.
    """
    assert BOOTSTRAP.is_file(), "no one-command bootstrap script"
    index = subprocess.run(["git", "ls-files", "-s", str(BOOTSTRAP)],
                           cwd=str(ROOT), capture_output=True, text=True)
    assert index.stdout.startswith("100755"), (
        f"bootstrap is not committed executable: {index.stdout.strip()!r}")


def test_the_bootstrap_verifies_what_it_downloads():
    """An install that skips verification is remote code execution.

    This one is piped from the internet into bash, so the archive it
    then fetches must be checked against the digest GitHub reports --
    and a mismatch must abort, not warn.
    """
    text = BOOTSTRAP.read_text(encoding="utf-8")
    assert "sha256" in text.lower(), "the bootstrap does not hash the archive"
    assert "DIGEST MISMATCH" in text, "a wrong digest does not abort"
    assert "--require-hashes" in text, (
        "dependencies are installed unpinned by the bootstrap")
    assert "path traversal" in text, (
        "the archive is unpacked without checking for escaping members")


def test_the_bootstrap_does_not_expose_the_phone_by_default():
    """A phone roams between untrusted networks."""
    text = BOOTSTRAP.read_text(encoding="utf-8")
    assert "--bind 127.0.0.1" in text, "bootstrap does not bind to loopback"
    assert "--profile cautious" in text, (
        "bootstrap starts with the restricted profile disabled")
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        assert "--bind 0.0.0.0" not in stripped, (
            f"bootstrap binds to every interface: {stripped}")


def test_the_bootstrap_proves_the_bridge_answers_before_claiming_success():
    """"Green != works" applies hardest where CI cannot reach."""
    text = BOOTSTRAP.read_text(encoding="utf-8")
    assert "/v1/version" in text, (
        "the bootstrap never checks that the bridge actually responds")
    assert "did not answer" in text, (
        "a bridge that never comes up is reported as success")


def test_the_bootstrap_sets_up_autostart():
    text = BOOTSTRAP.read_text(encoding="utf-8")
    assert ".termux/boot" in text, "no autostart hook is installed"
    assert "termux-wake-lock" in text, (
        "the bridge will be frozen when the screen locks")


@pytest.mark.skipif(not _bash_actually_runs(),
                    reason="no working bash (a WSL stub is not a shell)")
def test_the_bootstrap_is_syntactically_valid():
    result = subprocess.run(["bash", "-n", str(BOOTSTRAP)],
                            capture_output=True, text=True)
    assert result.returncode == 0, (
        f"rc={result.returncode}\nstdout: {result.stdout}\n"
        f"stderr: {result.stderr}")


def test_the_bootstrap_has_no_carriage_returns():
    assert b"\r\n" not in BOOTSTRAP.read_bytes(), (
        "bootstrap_android.sh has CRLF endings; bash on the phone will "
        "fail with `syntax error near unexpected token`")
