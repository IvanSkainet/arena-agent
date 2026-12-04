"""Shared MCP tool execution/response helpers."""
from __future__ import annotations

import os
import platform
import subprocess
import sys
import weakref
from collections.abc import Callable, Sequence
from typing import Any

from arena.exec.job_run import decode_captured_bytes, run_cmd_in_job, run_in_job

_WIN_CMD_BY_RUNNER: weakref.WeakKeyDictionary[Any, Callable[..., tuple[int, str, str]]] = weakref.WeakKeyDictionary()

# Decoding options for children we know print UTF-8: our own helper scripts,
# which force it on their side (see `bin/py_browser.py` and #127).
#
# Opt-in per call, never a default. The same runners also carry `exec.run`,
# i.e. arbitrary Windows commands whose output really is in the OEM codepage;
# pinning utf-8 there would fix the browser and corrupt everything else --
# `Каталог` in cp866 comes back as replacement characters. Only the call
# sites that launch a script of ours may ask for it.
UTF8_CHILD_IO: dict[str, str] = {"encoding": "utf-8", "errors": "replace"}


def _decoding(utf8_child: bool, base: dict[str, Any]) -> dict[str, Any]:
    """Merge the caller's subprocess kwargs with the UTF-8 opt-in.

    Merged into one dict rather than unpacked twice: `f(**a, **b)` raises
    TypeError the moment both carry `encoding`, and `subprocess_kwargs` is
    free to set one. An explicit caller value wins over ours.
    """
    if not utf8_child:
        return dict(base)
    return {**UTF8_CHILD_IO, **base}


class UntrustedProgram(ValueError):
    """argv[0] was not one of ours."""


def _is_within(resolved: str, root: str) -> bool:
    """True when `resolved` lives under `root`.

    `os.path.commonpath` raises `ValueError` on Windows when the two
    paths sit on different drives -- and on a GitHub runner they do:
    Python is unpacked on `C:` while the checkout is on `D:`. The first
    version of this guard let that escape and took six Windows jobs
    down with `Paths don't have the same drive`. Different drive is a
    perfectly ordinary "no", not an error, so it is answered as one.

    `commonpath` rather than `startswith`: the latter accepts a sibling
    directory whose name merely begins with the root -- `/usr/local/bin`
    would admit `/usr/local/bin-evil/python`.
    """
    # `normcase` because Windows paths are case-insensitive: without it
    # `D:\\A\\X\\Bin` is judged outside `D:\\a\\x\\bin`, and the guard
    # refuses a program that is genuinely ours. That direction is
    # fail-closed rather than a hole, but a security check that blocks
    # legitimate work gets switched off, so it has to be right. On POSIX
    # `normcase` is the identity function and nothing changes.
    try:
        a = os.path.normcase(resolved)
        b = os.path.normcase(root)
        return os.path.commonpath([a, b]) == b
    except ValueError:
        return False


def _require_trusted_program(argv: Sequence[object], bin_dir: Any = None) -> None:
    """argv[0] must name a program this project controls.

    Arguments may come from anywhere -- a URL, an operator's command
    line -- and that is fine for a no-shell `subprocess.run`, which
    passes them to the child untouched. argv[0] is different: it decides
    which binary executes. Nothing in this codebase legitimately puts
    caller data there, so make it impossible rather than customary.
    """
    if not argv:
        raise UntrustedProgram("empty argv")
    program = str(argv[0])
    if program == sys.executable:
        return

    resolved = os.path.realpath(program)
    # Directory membership, not filename. Review pointed out that a
    # basename check on "python*" admits any file so named in any
    # directory -- /tmp/python, ./python_backdoor -- which is not a
    # property of our tree at all. Verified: all four were accepted
    # before this change. What actually makes a program ours is where it
    # lives.
    allowed_roots = [
        os.path.realpath(os.path.dirname(sys.executable)),
        os.path.realpath(os.path.dirname(os.path.dirname(__file__))),
    ]
    if bin_dir:
        # The installed tree's `bin/`, where `py_browser.py`, `agentctl`
        # and `hooks_runner.py` actually live at runtime.
        allowed_roots.append(os.path.realpath(str(bin_dir)))
    for root in allowed_roots:
        if resolved == root:
            continue
        if _is_within(resolved, root):
            return

    raise UntrustedProgram(
        f"run_local is for our own programs; got {program!r}. "
        "Use run_sd for anything else."
    )


def make_run_local(subprocess_kwargs: Callable[[], dict[str, Any]],
                   bin_dir: Any = None):
    def run_local(argv: list[str], timeout: int = 30, *, utf8_child: bool = False) -> tuple[int, str, str]:
        """Run one of our own programs directly (no GUI/sandbox needed).

        `utf8_child` is for our own helper scripts only; see UTF8_CHILD_IO.

        Every caller passes `sys.executable` or a path under `bin/` as
        argv[0] and puts caller data only in later arguments. That is the
        property which makes this safe without a shell, and until now it
        was a convention rather than a rule -- so `_require_trusted_program`
        checks it. A tainted argv[0] is a different defect entirely: it
        chooses *which program runs*, and no amount of argument quoting
        helps with that.
        """
        _require_trusted_program(argv, bin_dir)
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                           **_decoding(utf8_child, subprocess_kwargs()))
        return p.returncode, p.stdout, p.stderr

    return run_local


def _with_encoding(base: dict[str, Any], encoding: str | None) -> dict[str, Any]:
    """Attach an explicit output encoding override (with `errors='replace'`) when requested (#676)."""
    if encoding is None:
        return base
    return {**base, "encoding": encoding, "errors": "replace"}


def _named_codec(encoding: str | None, *captured: Any) -> tuple[Any, ...]:
    """Each capture that is bytes, read in the codec the caller named; as it is when none was named (#676)."""
    if encoding is None:
        return captured
    return tuple(decode_captured_bytes(one, encoding, "replace") if isinstance(one, bytes) else one for one in captured)


def make_run_sd(*, bin_dir: Any, subprocess_kwargs: Callable[[], dict[str, Any]]):
    def run_sd(argv: list[str], timeout: int = 60, *, encoding: str | None = None) -> tuple[int, str, str]:
        """Run command via sd-exec (Linux) or directly (Windows).

        No `shell=True` on the Windows branch. It was there with a `nosec`
        claiming "argv[0] is a fixed sd-exec binary path (no operator
        interpolation)", and that claim was simply untrue: every Windows
        caller passes attacker-influenced argv -- `browser.shot` appends a
        URL, `exec.run` appends the operator's command line.

        With `shell=True`, Python joins the list with `list2cmdline` and
        hands the single string to `cmd.exe`, which then re-reads it for
        `&`, `|`, `>`. `list2cmdline` quotes for the *C runtime*, not for
        the shell, and it only quotes arguments containing spaces -- so a
        URL like `http://x/?a=1&echo.PWNED>C:/tmp/m.txt` carries no space,
        gets no quotes, and `cmd` runs the tail as a second command.
        Verified on the operator's Windows 3.14.7 host: the marker file was
        created with `shell=True` and was not created with it removed.

        Dropping it changes nothing else. The same call without a shell
        runs the same programs, and actually returns cleaner output: with
        `shell=True`, `cmd /c echo hello` came back as `hello"`.
        """
        if platform.system() == "Windows":
            # Not subprocess.run: its timeout does not end the call while a
            # descendant holds the pipe (#677).
            return run_in_job(argv, timeout, _with_encoding(subprocess_kwargs(), encoding))
        sd = os.path.join(bin_dir, "sd-exec")
        # With a codec named the output is taken as bytes and read here, so that
        # the answer can say when bytes were not in it, and so that what a
        # timeout carries (bytes, whatever was asked) is read the same way.
        try:
            p = subprocess.run([sd, "--timeout", str(timeout), "--"] + argv,
                               capture_output=True, text=encoding is None, timeout=timeout + 10, check=False,
                               **subprocess_kwargs())
        except subprocess.TimeoutExpired as expired:
            expired.output, expired.stderr = _named_codec(encoding, expired.output, expired.stderr)
            raise
        out, err = _named_codec(encoding, p.stdout, p.stderr)
        return p.returncode, out, err

    _WIN_CMD_BY_RUNNER[run_sd] = make_run_cmd(subprocess_kwargs=subprocess_kwargs)
    return run_sd


def make_run_cmd(*, subprocess_kwargs: Callable[[], dict[str, Any]]):
    """Build the Windows-only `exec.exec` runner that preserves double quotes via `cmd /d /s /c` (#700)."""
    def run_cmd(cmd: str, timeout: int = 60, *, encoding: str | None = None) -> tuple[int, str, str]:
        """Run one operator shell command on Windows inside a Job Object without list2cmdline escaping."""
        if platform.system() != "Windows":
            raise NotImplementedError("run_cmd is only available on Windows")
        return run_cmd_in_job(cmd.strip(), timeout, _with_encoding(subprocess_kwargs(), encoding))

    return run_cmd


def win_cmd_runner_for(run_sd: Any) -> Callable[..., tuple[int, str, str]] | None:
    """Return the Windows verbatim-command runner paired with a `make_run_sd` closure, if any (#700)."""
    try:
        return _WIN_CMD_BY_RUNNER.get(run_sd)
    except TypeError:
        return None


def text_content(s: str) -> dict:
    return {"content": [{"type": "text", "text": s}]}
