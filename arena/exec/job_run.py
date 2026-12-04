"""Run one command on Windows with a time limit that is a limit (#677)."""
# `subprocess.run(argv, capture_output=True, timeout=t)` is not one there. When
# the time is up it kills the process it started and then reads the two pipes
# to the end, and the end comes only when every process that inherited them is
# gone: PowerShell under `cmd /c`, a program started with `start`. A 60 s limit
# held `exec.exec` for more than 90 s, and `start` of a program that stays held
# it until the limit, after which the answer was an error.
#
# Two things are different here.
#
# The command runs in a Job Object. When the time is up the job is terminated,
# which ends the whole tree, and `TimeoutExpired` carries what had been written
# by then. A command that finishes leaves the job disarmed: what it started in
# order to stay (`start`, a GUI program) stays.
#
# The output goes to two temporary files, not to pipes. A file has no reader
# that waits for the last writer: the call returns when the command itself
# exits, whoever still holds a handle. The files are delete-on-close and go
# when the last holder does.
from __future__ import annotations

import contextlib
import locale
import ntpath
import os
import re
import subprocess  # nosec B404 -- the one place the MCP tools start the operator's command on Windows
import tempfile
from collections.abc import Callable
from typing import Any

from arena.exec import win_job

_CREATE_SUSPENDED = 0x00000004
# The leader is a member of the job that was just terminated, so this bounds
# the system, not the command.
_AFTER_KILL_SECONDS = 10


# What a strict UTF-8 decode says when the bytes end inside a character.
_CUT_MID_CHARACTER = "unexpected end of data"
# How much of the output is looked at to tell one code page from another.
_PAGE_SAMPLE_BYTES = 65536


def _on_windows() -> bool:
    """True on Windows; the one place this module asks, so a test replaces this and not `os.name`."""
    return os.name == "nt"


# A command started without a console window does not write in one code page.
# Measured on a Russian Windows 10 (#676): `cmd` built-ins, `where` and
# PowerShell errors arrive in the OEM page (cp866), a Python child in the ANSI
# page (cp1251), a program that sets UTF-8 itself in UTF-8. `mbcs` and `oem`
# are Python's names for whichever two pages this system has.
def _console_pages() -> list[str]:
    """Code pages to try on output that is not UTF-8: ANSI first, then OEM; off Windows the locale's."""
    if _on_windows():
        return ["mbcs", "oem"]
    return [locale.getpreferredencoding(False)]


# Two letters or more. One letter between digits is what the wrong page makes
# of the no-break space `dir` and `tasklist` put inside a number, a few hundred
# times in one listing.
_WORD = re.compile(r"[^\W\d_]{2,}")


def _is_symbol(ch: str) -> bool:
    """Beyond ASCII and neither a letter, a digit nor a space."""
    return ch > "\x7f" and not ch.isalnum() and not ch.isspace()


def _is_case_flip(small: str, capital: str) -> bool:
    """A capital right after a small letter, at least one of them beyond ASCII."""
    return small.islower() and capital.isupper() and max(small, capital) > "\x7f"


def _wordlike(text: str) -> int:
    """Score a reading of the bytes: letters beyond ASCII that stand in words count for it, symbols and case flips against."""
    letters = sum(1 for word in _WORD.findall(text) for ch in word if ch > "\x7f")
    symbols = sum(1 for ch in text if _is_symbol(ch))
    flips = sum(1 for pair in zip(text, text[1:]) if _is_case_flip(*pair))
    return letters - symbols - flips


# `page` is the code page chosen for bytes that are not UTF-8, `guessed` says
# there was more than one to choose from, `lossy` that some bytes are in no
# character of the reading and stand as U+FFFD. `exec.exec` says all three in
# its answer (`arena.mcp.exec_answer`); every other caller sees a `str`.
class ReadText(str):
    """What a command wrote, and how its bytes were read."""

    page: str | None = None
    guessed: bool = False
    lossy: bool = False


def _normalize_newlines(text: str) -> str:
    r"""Match Python universal-newline decoding (\r\n and lone \r become \n)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _told(text: str, page: str | None = None, guessed: bool = False, lossy: bool = False) -> ReadText:
    """The text with its line ends as Python gives them, and with how it was read."""
    read = ReadText(_normalize_newlines(text))
    read.page, read.guessed, read.lossy = page, guessed, lossy
    return read


def _read(raw: bytes, codec: str) -> tuple[str, bool]:
    """Decode with the codec; the flag says some bytes are not in it and became U+FFFD."""
    try:
        return raw.decode(codec, "strict"), False
    except UnicodeDecodeError:
        return raw.decode(codec, "replace"), True


# The wrong page turns words into box-drawing, punctuation and letters of
# mixed case; the right one into words. The first page wins a tie, and ANSI is
# first because OEM text read as ANSI is the reading that gives itself away. A
# guess all the same: one short word in small letters can read as a word in
# both pages, the lines `tree` draws read as capital letters in the ANSI page,
# and output in two pages at once has no right reading. So the answer names
# the page and says it was a guess, and `encoding` in the request settles it.
def _read_as_likeliest_page(raw: bytes, pages: list[str]) -> ReadText:
    """Decode with the page whose reading of the first bytes looks most like words."""
    sample = raw[:_PAGE_SAMPLE_BYTES]
    page = max(pages, key=lambda name: _wordlike(sample.decode(name, "replace")))
    text, lossy = _read(raw, page)
    return _told(text, page, len(pages) > 1, lossy)


def _as_asked(raw: bytes, encoding: str, errors: str | None) -> ReadText:
    """Decode with the codec the caller named; with `replace`, say whether anything was replaced."""
    if errors != "replace":
        return _told(raw.decode(encoding, errors or "strict"))
    text, lossy = _read(raw, encoding)
    return _told(text, lossy=lossy)


def decode_captured_bytes(raw: bytes, encoding: str | None = None, errors: str | None = None, *, cut: bool = False) -> ReadText:
    """Decode what a command wrote: the codec asked for, else UTF-8, else the likeliest console page (#676)."""
    # `cut` says the command was killed at its timeout, so the bytes may end inside a character.
    if encoding is not None:
        return _as_asked(raw, encoding, errors)
    try:
        return _told(raw.decode("utf-8", "strict"))
    except UnicodeDecodeError as exc:
        if cut and exc.reason == _CUT_MID_CHARACTER:
            # UTF-8 up to a last character the kill cut short: still UTF-8. Only a
            # killed command ends there. In whole output the same bytes are a code
            # page whose last letter happens to be a UTF-8 lead byte: `ok р` in
            # cp866 is `ok \xe0` (cubic, Sourcery).
            return _told(raw.decode("utf-8", "replace"), lossy=True)
    return _read_as_likeliest_page(raw, _console_pages())


def _as_killed(decoding: dict[str, Any], code: int | None) -> dict[str, Any]:
    """How to read a capture: as asked when the command ended; leniently, and as cut, when it was killed."""
    return decoding if code is not None else {**decoding, "errors": "replace", "cut": True}


def _read_back(path: str, decoding: dict[str, Any]) -> ReadText:
    """Return what has been written to the file, read as `decode_captured_bytes` reads it (#676)."""
    # Through a handle of its own. The one the command writes through is shared
    # with every copy its descendants inherited, position included: a seek on
    # it would move the place where a program that stayed writes next.
    # O_TEMPORARY is what lets a delete-on-close file be opened a second time.
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_TEMPORARY", 0)
    with open(os.open(path, flags), "rb") as stream:
        raw = stream.read()
    return decode_captured_bytes(raw, decoding.get("encoding"), decoding.get("errors"), cut=bool(decoding.get("cut")))


def _outcome(proc: Any, job: Any, timeout: float) -> int | None:
    """Return the exit code, or None when the time was up and the tree was ended."""
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            job.terminate()
        except OSError:
            # At least the process that was started; closing the job, still
            # armed, ends the rest.
            proc.kill()
        # The answer is "the time was up" whether or not the system has
        # finished with the tree.
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=_AFTER_KILL_SECONDS)
        return None
    # A failure to disarm leaves the job armed, and closing it then ends what
    # the command left running: of the two mistakes, the one that leaks nothing.
    with contextlib.suppress(OSError):
        job.disarm()
    return code


def _held(proc: Any, new_job: Callable[[], Any]) -> Any:
    """Return a job that holds the process, which then runs; on failure the process is killed."""
    # It was created suspended and has executed nothing, so there is nothing
    # it could have started outside the job, and nothing is lost by killing it.
    try:
        job = new_job()
    except OSError:
        proc.kill()
        raise
    try:
        job.hold(proc.pid)
    except OSError:
        proc.kill()
        job.close()
        raise
    return job


_DEFAULT_COMSPEC = r"C:\Windows\System32\cmd.exe"


def _is_rooted_windows_path(path: str) -> bool:
    """True when `path` is an absolute Windows path with a drive letter or UNC root."""
    drive, _ = ntpath.splitdrive(path)
    return bool(drive) and ntpath.isabs(path)


def _read_captured(out_name: str, err_name: str, code: int | None, decoding: dict[str, Any]) -> tuple[str, str]:
    """Read both capture files; decode leniently when killed at timeout so truncated bytes stay readable."""
    read_as = _as_killed(decoding, code)
    return (
        _read_back(out_name, read_as),  # nosemgrep: tempfile-without-flush -- child wrote via inherited handle
        _read_back(err_name, read_as),  # nosemgrep: tempfile-without-flush -- child wrote via inherited handle
    )


def windows_cmd_line(cmd: str) -> str:
    """Format an operator command as one `cmd /d /s /c "..."` string without list2cmdline quote escaping (#700)."""
    if not isinstance(cmd, str) or any(ch in cmd for ch in ("\r", "\n", "\x00")):
        raise ValueError("cmd must be a single-line string without NUL bytes")
    return f'cmd /d /s /c "{cmd}"'


def _comspec() -> str:
    """Return an absolute `cmd.exe` path from ComSpec (or SystemRoot fallback) so CWD is never searched."""
    env_spec = (os.environ.get("ComSpec") or "").strip()
    if _is_rooted_windows_path(env_spec):
        return env_spec
    root = (os.environ.get("SystemRoot") or "").strip()
    if _is_rooted_windows_path(root):
        return ntpath.join(root, "System32", "cmd.exe")
    return _DEFAULT_COMSPEC


def run_cmd_in_job(
    cmd: str, timeout: float, kwargs: dict[str, Any], *,
    new_job: Callable[[], Any] = win_job.CommandJob.create,
) -> tuple[int, str, str]:
    """Run one Windows shell command inside a Job Object with verbatim double quotes (#700)."""
    line = windows_cmd_line(cmd)
    spawn = dict(kwargs)
    if spawn.pop("shell", False):
        raise ValueError("run_cmd_in_job does not accept shell=True")
    decoding = {key: spawn.pop(key, None) for key in ("encoding", "errors")}
    spawn.setdefault("executable", _comspec())
    spawn["creationflags"] = spawn.get("creationflags", 0) | _CREATE_SUSPENDED
    with tempfile.NamedTemporaryFile() as out, tempfile.NamedTemporaryFile() as err:
        # Passing a single string with shell=False hands `line` straight to CreateProcessW
        # without list2cmdline escaping internal `"` into `\"` (which cmd.exe does not treat as quotes).
        with (
            subprocess.Popen(  # nosec B603 -- policy-gated exec.exec command  # nosemgrep: dangerous-subprocess-use-audit -- policy-gated exec.exec
                line, stdout=out, stderr=err, **spawn
            ) as proc,
            contextlib.closing(_held(proc, new_job)) as job,
        ):
            code = _outcome(proc, job, timeout)
        # Same as run_in_job: the child writes via inherited handles; parent writes nothing to flush.
        written = _read_captured(
            out.name,  # nosemgrep: tempfile-without-flush -- child wrote via inherited handle
            err.name,  # nosemgrep: tempfile-without-flush -- child wrote via inherited handle
            code,
            decoding,
        )
    if code is None:
        raise subprocess.TimeoutExpired(  # nosemgrep: dangerous-subprocess-use-audit -- constructs exception only
            line, timeout, output=written[0], stderr=written[1])
    return code, written[0], written[1]


def run_in_job(
    argv: list[str], timeout: float, kwargs: dict[str, Any], *,
    new_job: Callable[[], Any] = win_job.CommandJob.create,
) -> tuple[int, str, str]:
    """Run the command to its end or to the limit; at the limit raise `TimeoutExpired` with the output so far."""
    spawn = dict(kwargs)
    decoding = {key: spawn.pop(key, None) for key in ("encoding", "errors")}
    spawn["creationflags"] = spawn.get("creationflags", 0) | _CREATE_SUSPENDED
    with tempfile.NamedTemporaryFile() as out, tempfile.NamedTemporaryFile() as err:
        # B603 and the semgrep audit rule say "argv may be untrusted input". It is the
        # operator's command, and running it is what `exec.exec` is for. What the two
        # markers could hide, a shell, tests/test_run_sd_no_shell_injection_622.py
        # checks from the syntax tree: the list goes in as it came, and never `shell=`.
        with subprocess.Popen(  # nosec B603  # nosemgrep: dangerous-subprocess-use-audit
                argv, stdout=out, stderr=err, **spawn) as proc:
            # Closing the job comes before Popen waits for the process: a job
            # that is still armed ends it, so that wait cannot be an endless one.
            with contextlib.closing(_held(proc, new_job)) as job:
                code = _outcome(proc, job, timeout)
        # A stream cut mid-character at the kill must not cost the answer: the
        # timeout path decodes leniently, a completed command keeps the policy.
        read_as = _as_killed(decoding, code)
        # semgrep asks for a flush before a temporary file's name is used. This process
        # writes nothing to the two files, the command does, through its own handles:
        # there is nothing to flush.
        written = (
            _read_back(out.name, read_as),  # nosemgrep: tempfile-without-flush
            _read_back(err.name, read_as),  # nosemgrep: tempfile-without-flush
        )
    if code is None:
        # The audit rule matches any call into `subprocess`. This one builds an exception.
        raise subprocess.TimeoutExpired(  # nosemgrep: dangerous-subprocess-use-audit
            argv, timeout, output=written[0], stderr=written[1])
    return code, written[0], written[1]
