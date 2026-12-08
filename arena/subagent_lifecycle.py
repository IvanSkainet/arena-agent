"""Detached subagent supervision using the same owned task lease as the bridge."""
from __future__ import annotations

import contextlib
import json
import os
import subprocess  # nosec B404 -- fixed interpreter launches the private owned task worker
import sys
import time
import traceback
from pathlib import Path

from arena.private_state import write_private_json
from arena.tasks.worker_tree import worker_identity

MONITOR_LOG = "monitor-error.log"
_ACTIVE = frozenset({"running", "spawned"})


def output_tail(path: Path, lines: int) -> str:
    if lines <= 0:
        return ""
    try:
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def _private_output(path: Path):
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        path.chmod(0o600)
        return os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise


def _worker_timed_out(task: Path) -> bool:
    try:
        result = json.loads(task.with_suffix(".result.json").read_text(encoding="utf-8"))
        return result.get("status") == "timeout"
    except (OSError, ValueError, AttributeError):
        return False  # A crashed worker is a failure, not proof of timeout.


def _stop_unresponsive_worker(process, identity) -> None:
    """Kill a worker that outlived its timeout and its grace, and the processes it started."""
    from arena.tasks.runner import kill_worker_tree

    try:
        if process.poll() is None:  # Once reaped, its number may belong to another process.
            kill_worker_tree(process.pid, identity)
    finally:
        process.kill()  # By the handle, whatever the tree cleanup could list or do (#782).


def _patience(meta: dict) -> float:
    """Seconds the worker gets to end by itself: its own timeout, and a grace to record the result."""
    return float(meta["timeout"]) + 20


def _wait_for_worker(process, meta: dict, task: Path) -> tuple[int, bool]:
    """Exit code of the worker and whether it timed out; one that outlives its patience is killed with what it started."""
    identity = worker_identity(process.pid)  # Only this caller reaps the worker, so the number is still its own.
    try:
        return process.wait(timeout=_patience(meta)), _worker_timed_out(task)
    except subprocess.TimeoutExpired:
        _stop_unresponsive_worker(process, identity)
        process.wait(timeout=10)
        return 124, True


def run(directory: Path, workers: list | None = None) -> dict:
    meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
    out_path, err_path = directory / "stdout.log", directory / "stderr.log"
    started = time.monotonic()
    task = directory / "task.json"
    write_private_json(task, {"cmd": meta["cmd"], "cwd": meta["cwd"],
                              "timeout": meta["timeout"], "max_output": 2_000_000, "record_result": True})
    worker = Path(__file__).with_name("tasks") / "process_worker.py"
    with _private_output(out_path) as stdout, _private_output(err_path) as stderr:
        process = subprocess.Popen([sys.executable, "-I", str(worker), str(task)],  # nosec B603 -- fixed interpreter and package-owned worker; task is private operator input, never an executable path
                                   stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
                                   env=os.environ.copy(), close_fds=True)
        if workers is not None:
            workers.append(process)  # Lets the caller see whether the worker is gone.
        try:
            rc, timed_out = _wait_for_worker(process, meta, task)
        finally:
            if process.stdin is not None:
                process.stdin.close()
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)
    status = "timeout" if timed_out else "fail"
    if rc == 0:
        status = "ok"
    duration = round(time.monotonic() - started, 3)
    summary = {"id": meta["id"], "name": meta["name"], "status": status, "exit": rc,
               "duration_sec": duration, "stdout_tail": output_tail(out_path, meta["max_out"]),
               "stderr_tail": output_tail(err_path, 30),
               "paths": {"stdout": str(out_path), "stderr": str(err_path), "dir": str(directory)}}
    write_private_json(directory / "summary.json", summary)
    meta.update(status=status, exit=rc, duration_sec=duration)
    write_private_json(directory / "meta.json", meta)
    return summary


def supervise(directory: Path) -> dict:
    """Run the command; a failure of the supervision itself is recorded, then raised (#602)."""
    workers: list = []
    try:
        return run(directory, workers)
    except Exception as failure:
        _record_failure(directory, failure, all(worker.poll() is not None for worker in workers))
        raise


def _record_failure(directory: Path, failure: Exception, worker_gone: bool) -> None:
    # A detached monitor has no stderr anyone reads, and a run it abandons
    # would look active for good: `rm` and `prune` refuse an active run.
    # Leave the traceback in the run directory and end the run as failed.
    notes = ["".join(traceback.format_exception(type(failure), failure, failure.__traceback__))]
    if worker_gone:
        notes.extend(_end_run(directory, f"monitor failed: {failure!r}"[:500]))
    else:
        # Ending the run would let `rm` and `prune` delete a workspace that a
        # live worker still writes to. It stays active; the log says why.
        notes.append("the worker did not exit; the run is left active\n")
    with contextlib.suppress(OSError), _private_output(directory / MONITOR_LOG) as log:
        log.write("".join(notes).encode("utf-8", errors="replace"))


def _end_run(directory: Path, error: str) -> list[str]:
    problems = []
    # The summary first and meta last, as in run(): meta is the file that says a run has ended.
    for stem in ("summary", "meta"):
        name = f"{stem}.json"
        try:
            _end_as_failed(directory / name, error)
        except FileNotFoundError:
            continue  # A waiting run has no summary yet; nothing to correct.
        except (OSError, ValueError, AttributeError, RecursionError) as second:
            problems.append(f"{name} could not be updated: {second!r}\n")
    return problems


def _end_as_failed(path: Path, error: str) -> None:
    state = json.loads(path.read_text(encoding="utf-8"))
    status = state.get("status")
    if not isinstance(status, str):
        raise ValueError(f"status is {type(status).__name__}, not a string")
    if status not in _ACTIVE:
        return  # Already ended: what was recorded stays.
    state.update(status="fail", error=error)
    write_private_json(path, state)


if __name__ == "__main__":
    supervise(Path(sys.argv[1]))
