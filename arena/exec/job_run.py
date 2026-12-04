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

import codecs
import contextlib
import ctypes
import locale
import ntpath
import os
import subprocess  # nosec B404 -- the one place the MCP tools start the operator's command on Windows
import tempfile
from collections.abc import Callable
from typing import Any

from arena.exec import win_job

_CREATE_SUSPENDED = 0x00000004
# The leader is a member of the job that was just terminated, so this bounds
# the system, not the command.
_AFTER_KILL_SECONDS = 10


def _windows_oem_encoding() -> str:
    """Return the active Windows OEM console code page name (for example `cp866`) (#676)."""
    windll = getattr(ctypes, "windll", None)
    if windll is not None:
        try:
            cp = int(windll.kernel32.GetOEMCP())
            if cp > 0:
                name = f"cp{cp}"
                codecs.lookup(name)
                return name
        except (AttributeError, LookupError, OSError, TypeError, ValueError):
            pass
    try:
        codecs.lookup("oem")
        return "oem"
    except LookupError:
        return locale.getpreferredencoding(False)


def _default_console_encoding() -> str:
    """Return the fallback codec for Windows OEM console output or POSIX locale encoding."""
    if os.name == "nt":
        return _windows_oem_encoding()
    return locale.getpreferredencoding(False)


def _normalize_newlines(text: str) -> str:
    r"""Match Python universal-newline decoding (\r\n and lone \r become \n)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def decode_captured_bytes(
    raw: bytes,
    encoding: str | None = None,
    errors: str | None = None,
    *,
    fallback_encoding: str | None = None,
) -> str:
    """Decode subprocess capture bytes: explicit codec, or strict UTF-8 then OEM console page (#676)."""
    if encoding is not None:
        return _normalize_newlines(raw.decode(encoding, errors or "strict"))
    try:
        return _normalize_newlines(raw.decode("utf-8", "strict"))
    except UnicodeDecodeError:
        codec = fallback_encoding or _default_console_encoding()
        return _normalize_newlines(raw.decode(codec, errors or "replace"))


def _read_back(path: str, decoding: dict[str, Any]) -> str:
    """Return what has been written to the file, decoding UTF-8 or the Windows OEM console page (#676)."""
    # Through a handle of its own. The one the command writes through is shared
    # with every copy its descendants inherited, position included: a seek on
    # it would move the place where a program that stayed writes next.
    # O_TEMPORARY is what lets a delete-on-close file be opened a second time.
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_TEMPORARY", 0)
    with open(os.open(path, flags), "rb") as stream:
        raw = stream.read()
    return decode_captured_bytes(raw, decoding.get("encoding"), decoding.get("errors"))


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
    read_as = decoding if code is not None else {**decoding, "errors": "replace"}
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
        read_as = decoding if code is not None else {**decoding, "errors": "replace"}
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
