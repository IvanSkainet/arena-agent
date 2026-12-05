"""Interpreter table + shell-safe path quoting for /v1/exec/script.

Split out of `handlers.py` in v4.163.0: that module crossed the 600-line
runtime cap while bug #52 was being fixed, and this is the natural seam --
nothing here touches aiohttp, auth or the request lifecycle.

The one rule this file exists to enforce: the templates below are handed
to a **shell**, so the script path must be quoted before substitution.
Interpolating it bare made the whole endpoint unusable on any root
containing a space.
"""
from __future__ import annotations

import os
import shlex
import shutil

# v4.2.0: interpreter → (cmdline template, filename suffix, unix?)
# The template takes ``{path}`` for the temp script path; the shell
# quoting is single-arg because we execute via create_subprocess_exec-
# equivalent through the existing run_shell_command shim, which uses
# shell mode. Interpreters that need special flags (bash -euo pipefail)
# are configured here so agents don't have to think about it.
# ``platform`` says where an interpreter can run:
#   "unix"  -- POSIX shells; cmd.exe/PowerShell cannot execute them
#   "win"   -- Windows shells
#   "any"   -- present on both, subject to the PATH check below
#
# This was a two-value ``unix`` flag, and python/python3/node were marked
# unix-only. They are not: on the maintainer's Windows host `python`,
# `python3`, `py` and `node` are all on PATH, yet every request with
# `X-Arena-Interpreter: python` came back
# `400 interpreter 'python' not available on Windows` (#247).
#
# That was expensive out of proportion to the typo. `python` is the
# interpreter that avoids the PowerShell quoting traps AGENTS.md
# documents at length, so refusing it forced every non-trivial script
# through the shell that is hardest to quote correctly -- and the 400
# read as a bridge fault rather than a wrong table entry.
#
# ``cmd`` is the command when the platform-specific one differs;
# ``cmd_win`` overrides it on Windows. `python3` is not a real
# executable in a standard Windows install (the WindowsApps stub is an
# App-Execution-Alias that can silently open the Store), so Windows uses
# `python` for both keys.
# PowerShell needs an explicit `exit` to surface a native command's
# status; see the note on the powershell entry below. `{{path}}` is
# substituted by the caller after quoting, so it stays doubled here.
# The path is wrapped in SINGLE quotes here and the template opts out of
# `_quote_path`'s double quotes (see `quote` below): nesting `"` inside
# `-Command "..."` breaks the parse. Single quotes are literal in
# PowerShell, and a Windows path cannot contain one, so there is nothing
# to escape.
PS_COMMAND_TEMPLATE = (
    "{exe} -NoProfile -Command \"& '{{path}}'; exit $LASTEXITCODE\""
)

_INTERPRETERS: dict[str, dict[str, object]] = {
    "bash":       {"cmd": "bash -euo pipefail {path}",         "suffix": ".sh",  "platform": "unix"},
    "sh":         {"cmd": "sh -eu {path}",                     "suffix": ".sh",  "platform": "unix"},
    "python":     {"cmd": "python3 {path}",                    "suffix": ".py",  "platform": "any",
                   "cmd_win": "python {path}"},
    "python3":    {"cmd": "python3 {path}",                    "suffix": ".py",  "platform": "any",
                   "cmd_win": "python {path}"},
    "node":       {"cmd": "node {path}",                       "suffix": ".js",  "platform": "any"},
    # `-File` swallows a failing native command's exit code: PowerShell
    # exits 0 unless the *script itself* calls `exit`. So
    #     python -c "import sys; sys.exit(3)"
    # came back as exit_code=0, ok=true -- a failed script reported as a
    # success (#247). bash does not have this problem: it returns the
    # last command's status, and `-e` aborts on the first failure.
    #
    # `-Command "& 'script'; exit $LASTEXITCODE"` propagates it. Measured
    # on the operator's host: -File -> 0, -Command + exit -> 3, and a
    # failure mid-script followed by a successful command still yields 0,
    # which matches bash-without-`-e` semantics.
    "pwsh": {"cmd": PS_COMMAND_TEMPLATE.format(exe="pwsh"),
                   "suffix": ".ps1", "platform": "any", "quote": False},
    "powershell": {"cmd": PS_COMMAND_TEMPLATE.format(exe="powershell"),
                   "suffix": ".ps1", "platform": "win", "quote": False},
    # A real batch file, not another `cmd /c` command string: raw scripts may
    # contain newlines and cmd metacharacters that cannot safely travel inline.
    "cmd": {"cmd": "cmd.exe /d /s /c call {path}",
            "suffix": ".cmd", "platform": "win"},
}


def _on_windows() -> bool:
    """Whether this process runs on Windows; a function so a test can replace it and leave ``os.name`` alone."""
    return os.name == "nt"


def interpreter_command(cfg: dict[str, object]) -> str:
    """The command template for this OS.

    Windows uses ``cmd_win`` when present: `python3` resolves to the
    WindowsApps App-Execution-Alias on a standard install, which is not
    the interpreter the operator means and can pop the Microsoft Store
    instead of running anything.
    """
    if _on_windows() and cfg.get("cmd_win"):
        return str(cfg["cmd_win"])
    return str(cfg["cmd"])


def interpreter_runs_here(cfg: dict[str, object]) -> bool:
    """Whether this interpreter's platform matches the running OS."""
    platform = str(cfg.get("platform", "any"))
    if platform == "any":
        return True
    return (platform == "win") if _on_windows() else (platform == "unix")

_DEFAULT_INTERPRETER_UNIX = "bash"
_DEFAULT_INTERPRETER_WIN = "powershell"



def _quote_path(path: str) -> str:
    """Quote a filesystem path for the shell that will run the command.

    `shlex.quote` is POSIX-only: it wraps in single quotes, which cmd.exe
    and PowerShell do not treat as quoting at all -- `'C:\\Program Files'`
    would arrive with the quote characters intact. Windows therefore gets
    double quotes instead.

    A path cannot contain a double quote on Windows (the filesystem
    forbids it), so there is nothing to escape on that branch; on POSIX
    shlex handles every case including embedded quotes.
    """
    if _on_windows():
        return f'"{path}"'
    return shlex.quote(path)

def _resolve_interpreter(name: str) -> tuple[str, dict[str, object]] | None:
    """Return (name, config) for a supported interpreter or None.
    Falls back to platform default when name is empty."""
    if not name:
        name = _DEFAULT_INTERPRETER_WIN if _on_windows() else _DEFAULT_INTERPRETER_UNIX
    lower = name.strip().lower()
    if lower in _INTERPRETERS:
        return lower, _INTERPRETERS[lower]
    return None

def _which_interpreter(cmdline_template: str) -> str | None:
    """Return the resolved absolute path of the interpreter binary,
    or None if it's not on PATH. Used so a 404-style 'bash not
    installed' comes back as a clear 400, not a shell error."""
    first = cmdline_template.split()[0]
    return shutil.which(first)


def interpreter_path_arg(cfg: dict[str, object], path: str) -> str:
    """The `{path}` substitution for this interpreter.

    Most interpreters take a bare path and want shell quoting. The
    PowerShell entries embed the path in single quotes inside a
    `-Command` string, so double-quoting it again would produce
    `"& "C:\\..."; exit ..."` and break the parse.

    An apostrophe in the path is escaped by doubling it, which is how
    PowerShell escapes inside a single-quoted string. My original note
    said a path "cannot contain a single quote" -- true on Windows, and
    wrong for `pwsh`, which also runs on POSIX where `/srv/O'Brien` is a
    perfectly ordinary directory. Without the doubling the apostrophe
    closes the string early and the command is malformed (caught in
    review on #249).
    """
    if cfg.get("quote") is False:
        return path.replace("'", "''")
    return _quote_path(path)
