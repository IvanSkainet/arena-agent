"""mutmut as a process: run it so that nothing it started is left, and read its exit status."""
# mutmut 2.5.1 changes the source file in place and tests its mutants in
# worker processes. Two things follow, both measured (#636):
#
# * Killed alone, as a timeout does, mutmut leaves its workers running, and
#   they go on writing mutants into the source file. On a small file: four
#   more mutants after the caller had put the file back, the last one left on
#   disk.
# * A mutmut that died half way leaves the mutants it tested as "killed" and
#   the rest as "untested", which a reader of the counts takes for no
#   survivors.
#
# So the caller starts mutmut through `run_group`, and asks `did_not_finish`
# before it believes the counts.
from __future__ import annotations

import contextlib
import os
import signal
import subprocess  # nosec B404 -- runs the one command its caller names, as a list, with no shell
import time
from pathlib import Path

# How long the killed leader may take to be gone, and how often the rest of
# its group is then looked at, 0.05 s apart, before the wait is given up as a
# failure.
LEADER_EXIT_SECONDS = 10
GROUP_EXIT_CHECKS = 200


class GroupStillThere(RuntimeError):
    """A process group was killed and is still there after the wait."""


# mutmut 2.5.1 builds its exit status from bits (`compute_exit_code`): 1 a
# fatal error, 2 survivors, 4 timeouts, 8 suspicious mutants. The last three
# are what a whole run found.
RESULT_BITS = 2 | 4 | 8


def group_is_alive(group: int) -> bool:
    """Whether the process group may still have something that can run."""
    # Only "no such process" is proof that it is gone. "Not permitted" means a
    # member that cannot be signalled; macOS is reported to answer it too for
    # a group in which only zombies are left (not measured here: mutmut is run
    # on Linux). Either way the group is not known to be gone: look again.
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _kill(proc: subprocess.Popen) -> None:
    """Send the kill to the whole group `proc` leads; on Windows, where there is none, to `proc`."""
    if not hasattr(os, "killpg"):
        proc.kill()
        return
    # A kill that is refused is not the end of it: the waits that follow
    # decide, and they take nothing but the process being gone for an answer.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def end_group(proc: subprocess.Popen) -> None:
    """Kill what is left of the process group `proc` leads and wait, within limits, until it is gone."""
    _kill(proc)
    try:
        proc.wait(timeout=LEADER_EXIT_SECONDS)
    except subprocess.TimeoutExpired:
        # The kill did not reach the leader (#656). Not reproduced with a
        # real process: it takes one that the caller may not signal.
        raise GroupStillThere(
            f"the leader of process group {proc.pid} was killed and is still running after "
            f"{LEADER_EXIT_SECONDS} s; a file it works on may change again, check `git status`") from None
    if not hasattr(os, "killpg"):
        return
    # A killed process still finishes the write it was in. Measured with the
    # file put back at once: in 16 runs of 150 it was written again afterwards;
    # with this wait, in none of 150.
    for _ in range(GROUP_EXIT_CHECKS):
        if not group_is_alive(proc.pid):
            return
        time.sleep(0.05)
    # Not reproduced. Whatever is left may still write, so the caller must not
    # take the files for settled; zombies that nobody reaps look the same.
    raise GroupStillThere(
        f"process group {proc.pid} was killed and is still there after {GROUP_EXIT_CHECKS} looks; "
        "a file it works on may change again, check `git status`")


def _close(proc: subprocess.Popen) -> None:
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            pipe.close()


def run_group(argv: list[str], cwd: Path, limit: int) -> tuple[int, str]:
    """Run a command as the leader of a process group; return its exit status and what it printed."""
    # The whole group is ended on every way out, a timeout and an interrupt
    # included, before the caller looks at the files the command works on. A
    # group that will not go is an error of its own (`GroupStillThere`).
    #
    # Not `with Popen(...)`: its exit waits for the process without a limit,
    # and a leader that the kill did not reach would hold the caller there
    # for ever (#656). `end_group` does the waiting, with one.
    # pylint: disable-next=consider-using-with
    proc = subprocess.Popen(  # nosec B603  # nosemgrep: dangerous-subprocess-use-audit -- the caller's argv, no shell
        argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=limit)
    finally:
        try:
            end_group(proc)
        finally:
            _close(proc)
    return proc.returncode, (out or "") + (err or "")


def did_not_finish(status: int) -> bool:
    """Whether mutmut's exit status says its results are not those of a whole run."""
    # Anything outside the result bits: the fatal-error bit, a status mutmut
    # does not have, and a negative one (killed by a signal), which as a
    # Python integer has every higher bit set.
    return bool(status & ~RESULT_BITS)
