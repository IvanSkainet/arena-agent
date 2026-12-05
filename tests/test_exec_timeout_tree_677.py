"""MCP `exec.exec` on Windows: the timeout is a limit, and its answer is an object (#677)."""
# `subprocess.run(..., capture_output=True, timeout=t)` kills the process it
# started and then reads the pipes until every process that inherited them has
# gone. Measured on a Windows 10 host with bridge 4.172.0: `ping -n 20` with
# `timeout: 3` held the call for 19.2 s; `start /b ping -n 12` held it for
# 11.2 s; `start /min notepad` held it until Notepad was ended from outside;
# and the answer to a timeout was the text `ERROR: TimeoutExpired: ...` where
# every other answer is an object.
#
# The first half drives `run_in_job` with stand-ins and runs everywhere. The
# second half starts real processes and runs on Windows only.
from __future__ import annotations

import contextlib
import json
import subprocess  # nosec B404 -- TimeoutExpired, and tasklist in the Windows half
import sys
import tempfile
import time
import types

import pytest

from arena.exec import job_run
from arena.mcp import exec_answer, standalone_tools, tool_exec, tool_utils

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Job Objects exist on Windows only")


class _Job:
    def __init__(self, log, failing=()):
        self.log, self.failing = log, failing

    def _step(self, name):
        self.log.append(name)
        if name in self.failing:
            raise OSError(name)

    def hold(self, pid):
        self._step(f"hold {pid}")

    def terminate(self):
        self._step("terminate")

    def disarm(self):
        self._step("disarm")

    def close(self):
        self._step("close")


def _time_is_up(argv, timeout, carried=(None, None)):
    """Build `TimeoutExpired` as `subprocess` raises it, with the output it carries."""
    # The audit rule matches any call into `subprocess`. This one builds an exception.
    return subprocess.TimeoutExpired(  # nosemgrep: dangerous-subprocess-use-audit
        argv, timeout, output=carried[0], stderr=carried[1])


class _Child:
    """A process that writes to the two files it was given and answers `wait` from a script."""

    pid = 4242

    def __init__(self, log, waits, wrote=(b"", b"")):
        self.log, self.waits, self.wrote, self.spawned = log, list(waits), wrote, None

    def __call__(self, argv, **spawn):
        streams = spawn.pop("stdout"), spawn.pop("stderr")
        self.spawned = types.SimpleNamespace(argv=argv, spawn=spawn)
        for stream, data in zip(streams, self.wrote):
            stream.write(data)
            stream.flush()
        self.log.append("spawn")
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.log.append("reaped")

    def wait(self, timeout=None):
        self.log.append(f"wait {timeout}")
        answer = self.waits.pop(0)
        if answer is None:
            raise _time_is_up(self.spawned.argv, timeout)
        return answer

    def kill(self):
        self.log.append("kill")


class _Run:
    """`run_in_job` with a stand-in for the process and for the job; `log` is what happened, in order."""

    def __init__(self, monkeypatch, waits, **script):
        self.log = []
        self.child = _Child(self.log, waits, script.get("wrote", (b"", b"")))
        self.failing = script.get("failing", ())
        # The module's own name is replaced, not an attribute of `subprocess` (#230, #235).
        monkeypatch.setattr(job_run, "subprocess", types.SimpleNamespace(
            Popen=self.child, TimeoutExpired=subprocess.TimeoutExpired))

    def new_job(self):
        self.log.append("job")
        if "job" in self.failing:
            raise OSError("job")
        return _Job(self.log, self.failing)

    def __call__(self, timeout=7, **kwargs):
        return job_run.run_in_job(["cmd", "/c", "x"], timeout, kwargs, new_job=self.new_job)


def test_a_command_that_finishes_leaves_the_job_disarmed_and_closed(monkeypatch):
    run = _Run(monkeypatch, [3], wrote=(b"out\r\n", b"err\r\n"))
    assert run() == (3, "out\n", "err\n")
    # Disarmed before it is closed: what the command started in order to stay, stays.
    # Closed before the process is reaped: an armed job ends it, so reaping cannot wait for ever.
    assert run.log == ["spawn", "job", "hold 4242", "wait 7", "disarm", "close", "reaped"]


def test_the_process_is_created_suspended_with_the_callers_own_flags(monkeypatch):
    run = _Run(monkeypatch, [0])
    run(creationflags=0x08000000, encoding="utf-8", errors="replace", cwd="C:\\")
    # Suspended, so that it is in the job before it can start anything.
    assert run.child.spawned.spawn == {"creationflags": 0x08000000 | 0x4, "cwd": "C:\\"}
    assert run.child.spawned.argv == ["cmd", "/c", "x"]


def test_without_flags_of_the_caller_the_process_is_still_created_suspended(monkeypatch):
    run = _Run(monkeypatch, [0])
    run()
    assert run.child.spawned.spawn == {"creationflags": 0x4}


def test_at_the_timeout_the_job_is_terminated_and_what_was_written_is_carried(monkeypatch):
    run = _Run(monkeypatch, [None, 1], wrote=(b"so far\r\n", b"warned\r\n"))
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run()
    assert run.log == ["spawn", "job", "hold 4242", "wait 7", "terminate", "wait 10", "close", "reaped"]
    assert (raised.value.timeout, raised.value.cmd) == (7, ["cmd", "/c", "x"])
    assert (raised.value.output, raised.value.stderr) == ("so far\n", "warned\n")


def test_a_job_that_cannot_be_terminated_still_ends_the_process_that_was_started(monkeypatch):
    run = _Run(monkeypatch, [None, 1], wrote=(b"so far", b""), failing=("terminate",))
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run()
    assert run.log == ["spawn", "job", "hold 4242", "wait 7", "terminate", "kill", "wait 10", "close", "reaped"]
    assert raised.value.output == "so far"


def test_a_tree_that_is_slow_to_die_is_still_answered_as_a_timeout_of_the_callers_limit(monkeypatch):
    run = _Run(monkeypatch, [None, None], wrote=(b"so far", b""))
    with pytest.raises(subprocess.TimeoutExpired) as raised:
        run()
    # The caller's 7 s, not the 10 s that were given to the kill.
    assert (raised.value.timeout, raised.value.output) == (7, "so far")
    assert run.log[-2:] == ["close", "reaped"]


def test_a_process_that_cannot_be_put_in_the_job_is_killed_before_it_runs(monkeypatch):
    run = _Run(monkeypatch, [1], failing=("hold 4242",))
    with pytest.raises(OSError, match="hold 4242"):
        run()
    assert run.log == ["spawn", "job", "hold 4242", "kill", "close", "reaped"]


def test_when_no_job_can_be_created_the_suspended_process_is_killed(monkeypatch):
    run = _Run(monkeypatch, [1], failing=("job",))
    with pytest.raises(OSError, match="job"):
        run()
    assert run.log == ["spawn", "job", "kill", "reaped"]


def test_a_job_that_cannot_be_disarmed_does_not_lose_the_answer(monkeypatch):
    run = _Run(monkeypatch, [0], wrote=(b"done", b""), failing=("disarm",))
    assert run() == (0, "done", "")
    assert run.log[-3:] == ["disarm", "close", "reaped"]


def test_the_output_is_decoded_as_the_caller_asked(monkeypatch):
    wrote = ("да\r\nнет\r\n".encode("utf-8") + b"\xff", "ошибка".encode("utf-8"))
    run = _Run(monkeypatch, [0], wrote=wrote)
    assert run(encoding="utf-8", errors="replace") == (0, "да\nнет\n\ufffd", "ошибка")


def _refusing(what):
    def refuse(*_a):
        raise AssertionError(f"the handle the command writes through was {what}")
    return refuse


@contextlib.contextmanager
def _write_only():
    """Yield a temporary file whose own handle refuses to be read or moved."""
    with tempfile.NamedTemporaryFile() as file:
        # Nothing has been written yet, so there is nothing to flush before the name is taken.
        name = file.name  # nosemgrep: tempfile-without-flush
        yield types.SimpleNamespace(
            name=name, write=file.write, flush=file.flush, fileno=file.fileno,
            seek=_refusing("moved"), read=_refusing("read"))


def test_the_output_is_read_through_a_handle_of_its_own(monkeypatch):
    # The handle the command writes through is shared, position included, with every copy
    # its descendants inherited. Reading through it would move the place where a program
    # that stayed writes next.
    monkeypatch.setattr(job_run, "tempfile", types.SimpleNamespace(NamedTemporaryFile=_write_only))
    run = _Run(monkeypatch, [0], wrote=(b"first\n", b"second\n"))
    assert run() == (0, "first\n", "second\n")


def test_on_windows_run_sd_goes_through_the_job(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(tool_utils, "platform", types.SimpleNamespace(system=lambda: "Windows"))
    monkeypatch.setattr(tool_utils, "run_in_job", lambda *a: seen.append(a) or (0, "o", "e"))
    # The flag is one that does no harm if it ever reaches Windows (no console window).
    # A first version used 1, which is DEBUG_PROCESS: run against the old runner on a
    # real host, `cmd /c x` started as a debuggee and never ended.
    run_sd = tool_utils.make_run_sd(bin_dir=tmp_path, subprocess_kwargs=lambda: {"creationflags": 0x08000000})
    assert run_sd(["cmd", "/c", "x"], timeout=9) == (0, "o", "e")
    assert seen == [(["cmd", "/c", "x"], 9, {"creationflags": 0x08000000})]


class _Ctx:
    cautious_allow = ()

    def blocked_reason(self, _cmd):
        return None

    def app_config(self):
        return {}

    def first_word(self, cmd):
        return cmd.split()[0]


def _exec(run_sd, **args):
    answer = tool_exec.handle_exec_tool("exec.exec", {"cmd": "x", **args}, ctx=_Ctx(), run_sd=run_sd)
    assert "isError" not in answer
    return json.loads(answer["content"][0]["text"])


def _standalone_exec(monkeypatch, run_sd, **args):
    monkeypatch.setattr(standalone_tools, "run_sd", run_sd)
    answer = standalone_tools._tool_exec_exec({"cmd": "x", **args})
    assert "isError" not in answer
    return json.loads(answer["content"][0]["text"])


CARRIED = pytest.mark.parametrize(("carried", "expected"), [
    (("so far\n", "warned\n"), ("so far\n", "warned\n")),
    ((b"so far \xff", b""), ("so far \ufffd", "")),
    ((None, None), ("", "")),
], ids=["text", "bytes", "nothing"])


def _expired(carried):
    def run_sd(argv, timeout):
        raise _time_is_up(argv, timeout, carried)
    return run_sd


def _at_the_limit(expected, timeout):
    return {
        "exit": None, "timed_out": True, "timeout": timeout,
        "stdout": expected[0], "stdout_truncated": False, "stdout_chars": len(expected[0]),
        "stderr": expected[1], "stderr_truncated": False, "stderr_chars": len(expected[1]),
    }


@CARRIED
def test_a_timeout_is_answered_with_the_same_object_as_everything_else(carried, expected):
    assert _exec(_expired(carried), timeout=3) == _at_the_limit(expected, 3)


@CARRIED
def test_the_standalone_server_answers_a_timeout_the_same_way(carried, expected, monkeypatch):
    assert _standalone_exec(monkeypatch, _expired(carried), timeout=4) == _at_the_limit(expected, 4)


def test_long_output_before_a_timeout_is_marked_like_any_other():
    def run_sd(argv, timeout):
        raise _time_is_up(argv, timeout, ("FIRST" + "o" * 20000 + "LAST", "E" * 5001))

    got = _exec(run_sd)
    assert (got["timed_out"], got["timeout"], got["stdout_truncated"], got["stdout_chars"]) == (True, 60, True, 20009)
    assert got["stdout"].startswith("FIRST") and got["stdout"].endswith("LAST")
    assert (got["stderr_truncated"], got["stderr_chars"]) == (True, 5001)


def test_an_answer_without_a_timeout_does_not_gain_a_key():
    got = _exec(lambda *_a, **_k: (0, "o", "e"))
    assert got == {
        "exit": 0, "stdout": "o", "stdout_truncated": False, "stdout_chars": 1,
        "stderr": "e", "stderr_truncated": False, "stderr_chars": 1,
    }


def test_the_command_and_the_timeout_reach_the_runner_as_before(monkeypatch):
    seen = []

    def run_sd(argv, timeout):
        seen.append((argv, timeout))
        return 0, "", ""

    monkeypatch.setattr(tool_exec, "platform", types.SimpleNamespace(system=lambda: "Windows"))
    _exec(run_sd, cmd="dir", timeout=5)
    monkeypatch.setattr(tool_exec, "platform", types.SimpleNamespace(system=lambda: "Linux"))
    _exec(run_sd, cmd="ls")
    _standalone_exec(monkeypatch, run_sd, cmd="ls", timeout=8)
    assert seen == [(["cmd", "/c", "dir"], 5), (["bash", "-lc", "ls"], 60), (["bash", "-lc", "ls"], 8)]


def test_the_limits_of_the_two_streams_are_the_ones_exec_had():
    assert (exec_answer.STDOUT_LIMIT, exec_answer.STDERR_LIMIT) == (15000, 5000)


def test_a_stream_cut_mid_character_at_the_timeout_still_carries_the_answer(monkeypatch):
    run = _Run(monkeypatch, [None, 1], wrote=(b"out \xff", b""))
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        run(encoding="utf-8", errors="strict")
    assert caught.value.output.startswith("out "), caught.value.output
    assert "�" in caught.value.output, caught.value.output


def test_a_completed_command_keeps_the_callers_decoding_policy(monkeypatch):
    run = _Run(monkeypatch, [0], wrote=(b"\xff", b""))
    with pytest.raises(UnicodeDecodeError):
        run(encoding="utf-8", errors="strict")


# --- real processes, Windows only -------------------------------------------------

def _real_run_sd(tmp_path):
    spawn = {"creationflags": 0x08000000, "cwd": str(tmp_path)}
    return tool_utils.make_run_sd(bin_dir=tmp_path, subprocess_kwargs=lambda: spawn)


def _alive(pid):
    done = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],  # nosec B603 B607
                          capture_output=True, text=True, check=False)
    if done.returncode != 0:
        # A failed query is not proof of exit: the process counts as alive.
        return True
    return f'"{pid}"' in done.stdout


def _until(condition, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.25)
    return condition()


def _powershell(script):
    # The bare file name with the child's cwd as the temporary directory: the
    # script runs whatever `--basetemp` looks like (spaces, non-ASCII names).
    return f"powershell -NoProfile -ExecutionPolicy Bypass -File {script.name}"


@windows_only
def test_windows_the_timeout_ends_a_grandchild_and_returns_what_it_wrote(tmp_path):
    # cmd -> powershell: the grandchild is the one that kept the pipe open.
    script = tmp_path / "sleeper.ps1"
    script.write_text('Write-Output "pid=$PID"\n[Console]::Out.Flush()\nStart-Sleep -Seconds 120\n', encoding="ascii")
    started = time.monotonic()
    got = _exec(_real_run_sd(tmp_path), cmd=_powershell(script), timeout=15)
    elapsed = time.monotonic() - started
    assert got["exit"] is None and got["timed_out"] is True and got["timeout"] == 15
    # Before #677 this call lasted the 120 s of the grandchild. The lower bound
    # says only that the call did not return at once. It is not 15: the wait in
    # the runner and this clock are two measurements, and on Windows a call that
    # timed out as it should came back after 14.999999999999943 s (#744).
    assert 14.5 <= elapsed < 60, elapsed
    assert got["stdout"].startswith("pid="), got
    pid = int(got["stdout"].split("=", 1)[1].split()[0])
    assert _until(lambda: not _alive(pid), 15), f"powershell {pid} outlived the timeout"


@windows_only
def test_windows_a_program_started_to_stay_neither_holds_the_call_nor_dies_with_it(tmp_path):
    proof = tmp_path / "proof.txt"
    script = tmp_path / "stays.ps1"
    # The proof is named next to the script itself: no absolute path in the
    # source, so a temporary directory of any name works.
    script.write_text("Start-Sleep -Seconds 8\n"
                      "Set-Content -Path (Join-Path $PSScriptRoot 'proof.txt') -Value 'still here'\n",
                      encoding="ascii")
    started = time.monotonic()
    got = _exec(_real_run_sd(tmp_path), cmd="start /b " + _powershell(script), timeout=60)
    elapsed = time.monotonic() - started
    assert got["exit"] == 0 and "timed_out" not in got, got
    # Returned while the started program was still asleep: it has not written yet.
    assert not proof.exists(), elapsed
    # And it was not killed when the job was closed.
    assert _until(proof.exists, 60), "the started program died with the call"


@windows_only
def test_windows_an_ordinary_command_answers_as_before(tmp_path):
    got = _exec(_real_run_sd(tmp_path), cmd="echo one& echo two 1>&2& exit /b 5", timeout=30)
    assert (got["exit"], got["stdout"], got["stderr"]) == (5, "one\n", "two \n")
