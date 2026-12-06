"""What an exec request asked for, once the body has been checked.

Two readers, split out of `handlers.py` because that module crossed the
600-line ceiling in `test_architecture_boundaries.py` when #270 added the
validation, and because both are pure functions of the body: no request, no
response, no context beyond the numbers on it.
"""
from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from arena.exec.environment import filter_caller_env
from arena.handler_errors import BodyFieldError
from arena.handler_params import body_int, body_str

__all__ = ["OUTSIDE_ROOT", "SCRIPT_ROUTE", "limits_and_env", "requested_command", "requested_cwd",
           "unusable_command", "usable_cwd"]

# Said three times otherwise, which SonarCloud counts (S1192) and which is
# also how two of the three drifted apart in the first place.
OUTSIDE_ROOT = "cwd must be under root"
#: What a caller of the bridge is told to do with more than one line.
SCRIPT_ROUTE = "use POST /v1/exec/script for multi-line scripts"


def _has_line_break(cmd: str) -> bool:
    """Whether the line is more than one: `cmd.exe` stops at either character."""
    return "\n" in cmd or "\r" in cmd


def unusable_command(cmd: str, *, newline: str | None = SCRIPT_ROUTE) -> str | None:
    """Why `subprocess` would refuse this command line, or None.

    `newline` is what a caller who sent one is told to do instead; None where
    a newline is not refused, which is only a server that has no script route
    and a shell that runs every line (#737).

    A NUL cannot travel through `execve`, so `subprocess` answers it with
    `ValueError: embedded null byte` -- thrown from the spawn, long after
    the handler has decided the request is fine, and so returned as a 500
    (#288, found by the #258 fuzzing gate).

    `cwd` has had this check since #270; `cmd` reaches the same syscall by
    the same route and did not, which is the whole of the bug.
    """
    if "\x00" in cmd:
        return "cmd is not a usable command (embedded NUL)"
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in cmd):
        # A lone surrogate survives JSON and dies encoding the argument:
        # `UnicodeEncodeError` out of `create_subprocess_shell` for the
        # streaming handler and out of `Popen` for the other, both 500s
        # (cubic). Short enough to pass every other check.
        return "cmd is not a usable command (unpaired surrogate)"
    if newline is not None and _has_line_break(cmd):
        # #223: on Windows the `cmd.exe /c "..."` wrapping truncates the
        # command line at the first newline, and everything after it is
        # *dropped* -- not executed and not reported. The response is
        # `ok: true, exit_code: 0` with the output of line one, which a
        # caller cannot distinguish from the whole script having run.
        #
        # Measured on the operator's Windows host, this commit's parent:
        #
        #     cmd /c echo first\ncmd /c echo second  -> rc=0, "first"
        #     powershell -Command "Write-Output 1\nWrite-Output 2"
        #                                            -> rc=0, "1"
        #
        # A silent partial execution reported as success is the exact
        # failure this repository exists to refuse, so the request is
        # refused instead. POSIX shells do run the tail, but the refusal
        # is deliberately not platform-dependent: the same request must
        # not mean two different things depending on the operator's OS,
        # and a caller writing a multi-line script has an endpoint that
        # takes one.
        return f"cmd contains a newline; {newline}"
    return None


def unusable_shell_command(raw: Any, *, when_empty: str, newline: str | None = SCRIPT_ROUTE) -> str | None:
    """Why this value cannot be run as a command line, or None.

    The same question `requested_command` answers for the JSON exec
    endpoints, for the surfaces that read `cmd` themselves: the v2 API,
    the sandbox runner and the MCP tool. They differ in how they report a
    refusal, not in what counts as one, and the newline guard was briefly
    stricter on those three than on `/v1/exec` because they skipped the
    `.strip()` that happens here (cubic). Trimming in one place is what
    keeps `{"cmd": "echo hi\\n"}` meaning the same thing everywhere.

    The empty case is answered here too, with the caller's own wording in
    `when_empty`: each of the three has a different established spelling
    of "you sent nothing" and none should change, but folding it in means
    a caller asks one question instead of two -- so adding this guard
    costs those handlers no extra branch (CodeScene).
    """
    if not raw:
        # Before the `str()`: `None`, `0`, `False` and `[]` are all bodies
        # that named no command, and each caller's own `if not cmd:` used
        # to catch them. Converting first would have turned them into the
        # literal command lines "None", "0" and "False" and handed those
        # to the shell (cubic).
        return when_empty
    text = str(raw).strip()
    if not text:
        return when_empty
    return unusable_command(text, newline=newline)


def requested_command(data: dict[str, Any]) -> tuple[str, str | None]:
    """The command line to run, or why this body does not carry one.

    Both JSON exec handlers read `cmd` identically and refuse it for the
    same two reasons, so they ask here rather than each keeping a pair of
    branches -- which is how `/v1/exec/stream` came to be a copy of
    `/v1/exec` twenty lines long in the first place.
    """
    raw = data.get("cmd", "")
    if not raw:
        # Before the `str()`. `{"cmd": null}` stringifies to the command
        # line "None", and `0`, `false` and `[]` likewise -- each of them
        # a body that named no command, turned into one that runs (cubic).
        # The three surfaces that read `cmd` themselves answer this in
        # `unusable_shell_command`; these two answer it here.
        return "", "missing cmd"
    cmd = str(raw).strip()
    if not cmd:
        return cmd, "missing cmd"
    return cmd, unusable_command(cmd)


def usable_cwd(raw: str, root: Path,
               *, under_root: Callable[[Path, Path], bool] | None = None,
               ) -> tuple[Path | None, str]:
    """A directory the request named, or why it cannot be one.

    A string can be a path the filesystem refuses to answer questions
    about: `~nobody` has no home to expand into (RuntimeError), `~Qm` the
    same, and a 300-character component is `OSError: File name too long`
    rather than False. All of those were 500s, all of them are the caller's
    to fix, so all of them are a 400 (#270).

    Shared by the body and the header spellings -- `/v1/exec` reads `cwd`
    out of JSON, `/v1/exec/script` out of `X-Arena-Cwd`, and the fuzzer
    found the second one three commits after the first was fixed.
    """
    if "\x00" in raw:
        # Checked before the boundary: a NUL byte makes the string not a path
        # at all, and answering "outside the root" would be a 403 about a
        # question that was never asked (cubic).
        return None, "cwd is not a usable path (embedded NUL)"
    try:
        cwd = _chosen_cwd(raw, root, under_root)
        if cwd is None:
            return None, f"{OUTSIDE_ROOT} {root}"
        if not cwd.exists() or not cwd.is_dir():
            return None, f"cwd does not exist: {cwd}"
    except (OSError, RuntimeError, ValueError) as exc:
        return None, f"cwd is not a usable path ({type(exc).__name__})"
    return cwd, ""


def _chosen_cwd(raw: str, root: Path,
                under_root: Callable[[Path, Path], bool] | None) -> Path | None:
    """The directory to run in, or None when the request leaves the sandbox.

    Two rules, chosen by one setting. `under_root` arrives only when
    `allow_any_cwd` is off; when the operator has turned that setting on --
    on any profile, not just owner-shell -- leaving the root is the point of
    it, and the handler derives the argument from the configuration in one
    line (`boundary = None if cfg["allow_any_cwd"] else ctx.under_root`), so
    a request cannot reach the unrestricted branch by itself.

    Everyone else gets a path *rebuilt* inside the root rather than checked
    afterwards: four attempts at "build it, then compare" (callback, helper,
    realpath prefix, relative_to) were all correct and all still
    py/path-injection to CodeQL, because a comparison is not a construction.
    """
    if under_root is None:
        return _anywhere(raw, root)
    cwd = _inside_root(raw, root)
    if cwd is None or not under_root(cwd, root):
        return None
    return cwd


def _anywhere(raw: str, root: Path) -> Path:
    """The path as asked for, for the profile that allows any directory."""
    asked = Path(raw or str(root)).expanduser()
    return asked if asked.is_absolute() else root / asked


def _inside_root(raw: str, root: Path) -> Path | None:
    """`raw` rebuilt under `root`, or None if it was never going to be.

    Built rather than validated: every component is checked before it is
    joined, so there is no moment at which a path outside the root exists.
    `..` and absolute components are refused rather than normalised away --
    a caller who wrote `../x` meant something this profile does not allow,
    and quietly reinterpreting it would be worse than saying no.
    """
    parts = _relative_parts(raw, root)
    if parts is None:
        return None
    built = root
    for part in parts:
        built = built / part
    return built


def _relative_parts(raw: str, root: Path) -> list[str] | None:
    """The components of `raw` relative to `root`, or None if it escapes.

    `Path`, not `PurePosixPath`: the first version parsed with POSIX rules on
    every platform, so on Windows `str(root)` kept its backslashes, they were
    read as ordinary characters, and *every* absolute cwd under the root came
    back as 403 (cubic and corgea, independently). The platform's own flavour
    reads both separators the way the filesystem will.

    An absolute request keeps only what is left after the root is removed,
    and the component filter runs on that remainder too -- `/root/../etc`
    reduces to `../etc`, which the filter refuses rather than normalises.
    """
    # Backslashes are normalised on POSIX before parsing: a caller who sends
    # a Windows-style relative path to a Linux bridge means separators, not
    # one filename with slashes in it (cubic). On Windows `Path` already
    # reads both, so the replacement would be wrong there -- hence the
    # platform check rather than an unconditional replace.
    text = raw if os.name == "nt" else raw.replace("\\", "/")
    asked = Path(text) if text else Path()
    if asked.is_absolute():
        try:
            asked = asked.relative_to(root)
        except ValueError:
            return None
    parts = [part for part in asked.parts if part != "."]
    if any(part == ".." for part in parts):
        return None
    # No tilde rule here on purpose. Expansion happens in `_anywhere`, which
    # calls `expanduser`; this branch only joins components onto the root, so
    # `~cache` is a directory name like any other. The first version refused
    # every component starting with a tilde and turned an ordinary
    # `workspace/~cache` into a 403 (cubic).
    return parts


def requested_cwd(data: dict[str, Any], root: Path,
                  *, under_root: Callable[[Path, Path], bool] | None = None,
                  ) -> tuple[Path | None, str]:
    """`usable_cwd` for a JSON body.

    `body_str` refuses a `cwd` that is not a string first -- that raises
    past this function and becomes the usual field-named 400.
    """
    return usable_cwd(body_str(data, "cwd", default=""), root,
                      under_root=under_root)


def limits_and_env(data: dict[str, Any], cfg: Any, ctx: Any) -> tuple[int, int, dict[str, str]]:
    """The three request-scoped limits both exec handlers read the same way.

    Written once because it was written twice: SonarCloud counts the copies
    as duplicated lines, and #270 had to fix the same `int(data.get(...))`
    in both. `timeout` and `max_output` are clamped to the profile's
    ceilings -- a body cannot raise them, only lower them.
    """
    # `or` after the parse, deliberately: the idiom this replaced was
    # `int(data.get("timeout") or cfg["timeout"])`, where 0 fell through to
    # the default. `body_int` treats 0 as a real value, so without this a
    # client sending `{"timeout": 0}` -- which works today -- would get
    # `asyncio.wait_for(timeout=0)` and an immediate 408. A bug fix must not
    # break a request that currently succeeds (cubic caught this).
    timeout = min(
        body_int(data, "timeout", default=0) or int(cfg["timeout"]),
        cfg["max_timeout"])
    max_output = min(
        body_int(data, "max_output", default=0) or int(ctx.default_max_output),
        cfg["max_output"])
    env = os.environ.copy()
    env.update(filter_caller_env(_caller_env(data)))
    return timeout, max_output, env


def _caller_env(data: dict[str, Any]) -> dict[str, Any]:
    """The `env` object the request sent, refused if it cannot be one.

    Three things a caller can send that used to end badly, all found on the
    #270 PR:

    * a string or an array, which the old `isinstance(raw, dict)` check
      silently replaced with `{}` -- the command then ran with a different
      environment than the caller asked for, and nothing said so;
    * a name containing `=`, which `subprocess` refuses with ValueError and
      the bridge reported as its own 500;
    * a NUL byte in a name or a value, same.

    All three are the caller's to fix, so all three are a 400 naming `env`.
    """
    raw = data.get("env")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise BodyFieldError("env", raw, expected="an object")
    for key, value in raw.items():
        _check_env_pair(raw, str(key), f"{key}={value}")
    return dict(raw)


def _check_env_pair(raw: dict[str, Any], name: str, pair: str) -> None:
    """One name/value pair, refused if `subprocess` would reject it."""
    if "\x00" in pair:
        raise BodyFieldError("env", raw, expected="an object without NUL bytes")
    if not name or "=" in name:
        raise BodyFieldError(
            "env", raw, expected="an object whose names contain no '='")
