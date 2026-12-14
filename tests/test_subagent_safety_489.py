"""Destructive subagent maintenance must not escape or delete active work."""
from __future__ import annotations

import contextlib
import importlib
import json
from types import SimpleNamespace

import pytest

from tests._process_marks import sleeping_pair_source, still_the_marked_process

# psutil binds its clock (`_timer = time.monotonic`) when it is first imported. A test below replaces
# time.monotonic, and its helper imports psutil: when that was the first import in the process, psutil kept the
# replacement, and the cleanup of a later test ended in StopIteration. Importing it here, before any test runs,
# gives it the real clock. Where psutil is not installed the tests that need it say so themselves, as before.
with contextlib.suppress(ImportError):
    importlib.import_module("psutil")


@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.setenv("ARENA_AGENT_HOME", str(tmp_path))
    from arena import subagent_cli

    monkeypatch.setattr(subagent_cli, "SUB_DIR", tmp_path / "subagents")
    subagent_cli.SUB_DIR.mkdir(exist_ok=True)
    return subagent_cli


def test_rm_refuses_traversal_and_absolute_paths(cli, tmp_path):
    outside = tmp_path / "operator-data"
    outside.mkdir()
    marker = outside / "keep"
    marker.write_text("preserve")
    for run_id in ("../operator-data", str(outside), "..", ""):
        assert cli.rm_cmd(SimpleNamespace(id=run_id)) == 1
        assert marker.read_text() == "preserve"


def test_prune_and_rm_preserve_active_and_unknown_runs(cli):
    for run_id, status in (("a" * 10, "spawned"), ("b" * 10, "ok"), ("c" * 10, None)):
        run = cli.SUB_DIR / run_id
        run.mkdir()
        if status:
            (run / "meta.json").write_text(json.dumps({"status": status}))
    assert cli.rm_cmd(SimpleNamespace(id="a" * 10)) == 1
    assert cli.prune_cmd(SimpleNamespace(keep=0)) == 0
    assert (cli.SUB_DIR / ("a" * 10)).exists()
    assert (cli.SUB_DIR / ("c" * 10)).exists()
    assert not (cli.SUB_DIR / ("b" * 10)).exists()


@pytest.mark.parametrize("wait", [False, True])
def test_subagent_timeout_finishes_metadata_and_reaps_command_tree(cli, tmp_path, monkeypatch, wait):
    import os
    import shlex
    import subprocess
    import sys

    import psutil

    monkeypatch.setattr(cli, "ROOT", tmp_path)
    marker = tmp_path / "pids.json"
    script = tmp_path / "child.py"
    script.write_text(sleeping_pair_source(marker))
    argv = [sys.executable, str(script)]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    try:
        result = cli.spawn(SimpleNamespace(cmd=command, name="timeout-test", timeout=1,
                                            wait=wait, max_out=10))
        assert result == (1 if wait else 0)
        run = next(cli.SUB_DIR.iterdir())
        meta = _wait_for_terminal_metadata(run)
        assert meta["status"] == "timeout", (run / "stderr.log").read_text(errors="replace")
        assert json.loads((run / "summary.json").read_text())["status"] == "timeout"
        pids = json.loads(marker.read_text())
        assert not any(psutil.pid_exists(pid) for pid, _created in pids)
    finally:
        _cleanup_owned_subagents(cli.SUB_DIR, marker)


def _wait_for_terminal_metadata(run) -> dict:
    import time

    deadline = time.monotonic() + 20
    raw = "<meta.json was never readable>"
    while time.monotonic() < deadline:
        try:
            raw = (run / "meta.json").read_text()
        except (PermissionError, FileNotFoundError):
            # Atomic private publication can briefly deny a Windows reader.
            # Keep the original deadline; malformed readable JSON still fails.
            time.sleep(.03)
            continue
        meta = json.loads(raw)
        if meta["status"] not in {"running", "spawned"}:
            return meta
        time.sleep(.03)
    raise AssertionError("subagent did not reach terminal metadata\n" + _what_the_run_left(run, raw))


def _runner_state(run) -> str:
    """Say whether the background process named in the pid file is still there."""
    import psutil

    try:
        pid = int((run / "pid").read_text().strip())
    except (OSError, ValueError) as exc:
        return f"pid file: {exc!r}"
    if not psutil.pid_exists(pid):
        return f"runner pid {pid}: gone"
    try:
        process = psutil.Process(pid)
        return f"runner pid {pid}: {process.status()}, children: {[child.pid for child in process.children(recursive=True)]}"
    except psutil.Error as exc:
        return f"runner pid {pid}: {exc!r}"


def _file_line(path) -> str:
    """Give the size and age of one file of the run."""
    import time

    try:
        stat = path.stat()
    except OSError as exc:
        return f"{path.name}: {exc!r}"
    return f"{path.name}: {stat.st_size} bytes, last written {time.time() - stat.st_mtime:.1f}s ago"


def _log_tail(run, name: str) -> str:
    """Give the end of one log of the run."""
    try:
        tail = (run / name).read_text(errors="replace")[-1500:]
    except OSError as exc:
        tail = repr(exc)
    return f"--- tail of {name} ---\n{tail}"


def _what_the_run_left(run, last_meta: str) -> str:
    """Describe a run that never finished, so the failure tells slow from stuck (#581)."""
    lines = [f"last meta.json: {last_meta}"]
    lines += [_file_line(path) for path in sorted(run.iterdir())]
    lines.append(_runner_state(run))
    lines += [_log_tail(run, name) for name in ("stderr.log", "stdout.log")]
    return "\n".join(lines)


def _cleanup_owned_subagents(directory, marker):
    pids = json.loads(marker.read_text()) if marker.exists() else []
    # Numeric monitor PID files are not sufficient ownership evidence.
    processes = _owned_processes(pids)
    _kill_and_wait(processes)


def _owned_processes(pids):
    import psutil

    processes = []
    for pid, mark in pids:
        if not still_the_marked_process(pid, mark):
            continue
        try:
            process = psutil.Process(pid)
            processes.extend(_descendants(process))
            processes.append(process)
        except psutil.NoSuchProcess:
            continue
    return processes


def _descendants(process):
    import psutil

    try:
        return process.children(recursive=True)
    except psutil.AccessDenied:
        # Android: children() compares start times and may not read the boot time. The marker file names the child.
        return []


def _kill_and_wait(processes):
    import psutil

    for process in reversed(processes):
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(processes, timeout=10)


def test_subagent_output_is_private_even_with_a_permissive_umask(tmp_path):
    import os
    import stat

    from arena.subagent_lifecycle import _private_output, output_tail

    path = tmp_path / "stdout.log"
    old = os.umask(0)
    try:
        with _private_output(path) as stream:
            stream.write(b"private output\n")
    finally:
        os.umask(old)
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert output_tail(path, 0) == ""


def test_detached_launch_error_is_terminal_and_can_be_removed(cli, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("monitor unavailable")

    monkeypatch.setattr(cli.subprocess, "Popen", fail)
    assert cli.spawn(SimpleNamespace(cmd="unused", name="failure", timeout=1, wait=False, max_out=5)) == 1
    run = next(cli.SUB_DIR.iterdir())
    assert json.loads((run / "meta.json").read_text())["status"] == "fail"
    assert json.loads((run / "summary.json").read_text())["status"] == "fail"
    assert cli.rm_cmd(SimpleNamespace(id=run.name)) == 0


def test_synchronous_identity_includes_selected_state_home(cli, tmp_path, monkeypatch):
    import os

    from arena import subagent_lifecycle

    monkeypatch.delenv("ARENA_AGENT_HOME", raising=False)
    seen = {}

    def run(_directory, _workers):
        seen.update({key: os.environ[key] for key in ("ARENA_AGENT_HOME", "ARENA_SUBAGENT_ID")})
        return {"status": "ok"}

    monkeypatch.setattr(subagent_lifecycle, "run", run)
    assert cli._run_waiting(tmp_path, {"ARENA_AGENT_HOME": str(tmp_path), "ARENA_SUBAGENT_ID": "id",
                                        "ARENA_SUBAGENT_NAME": "name"}) == {"status": "ok"}
    assert seen == {"ARENA_AGENT_HOME": str(tmp_path), "ARENA_SUBAGENT_ID": "id"}
    assert "ARENA_AGENT_HOME" not in os.environ


def test_normal_command_exit_124_is_failure_not_timeout(cli, tmp_path, monkeypatch):
    import os
    import shlex
    import subprocess
    import sys

    monkeypatch.setattr(cli, "ROOT", tmp_path)
    argv = [sys.executable, "-c", "import sys;sys.exit(124)"]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    assert cli.spawn(SimpleNamespace(cmd=command, name="exit124", timeout=10, wait=True, max_out=5)) == 1
    run = next(cli.SUB_DIR.iterdir())
    result = json.loads((run / "summary.json").read_text())
    assert result["status"] == "fail"
    assert result["exit"] == 124


def test_cleanup_does_not_adopt_a_recycled_pid():
    import os

    from arena.process_identity import start_marker

    mine = start_marker(os.getpid())
    assert isinstance(mine, str)
    kind, _, value = mine.rpartition(":")
    another = f"{kind}:{float(value) + 1000}" if kind == "created" else f"{kind}:{int(value) + 1000}"
    # A process that is adopted is in the list, after its children; this process runs and holds the number.
    assert [process.pid for process in _owned_processes([(os.getpid(), mine)])][-1:] == [os.getpid()]
    assert _owned_processes([(os.getpid(), another)]) == []
    assert _owned_processes([(os.getpid(), None)]) == []


@pytest.mark.parametrize("transient", [PermissionError, FileNotFoundError])
def test_terminal_metadata_reader_tolerates_private_publish_window(monkeypatch, transient):
    import time
    from unittest.mock import MagicMock

    run = MagicMock()
    run.__truediv__.return_value.read_text.side_effect = [transient(), '{"status":"timeout"}']
    monkeypatch.setattr(time, "sleep", lambda delay: None)
    assert _wait_for_terminal_metadata(run)["status"] == "timeout"  # nosec B101 -- eventual terminal record required.
    assert run.__truediv__.return_value.read_text.call_count == 2  # nosec B101 -- one transient retry.


def test_terminal_metadata_reader_does_not_hide_corrupt_json():
    from unittest.mock import MagicMock

    run = MagicMock()
    run.__truediv__.return_value.read_text.return_value = "broken"
    with pytest.raises(json.JSONDecodeError):
        _wait_for_terminal_metadata(run)


def test_terminal_metadata_reader_keeps_original_deadline(monkeypatch):
    import time
    from unittest.mock import MagicMock

    run = MagicMock()
    run.__truediv__.return_value.read_text.side_effect = PermissionError()
    ticks = iter([0, 0, 21])
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(time, "sleep", lambda delay: None)
    with pytest.raises(AssertionError, match="did not reach terminal"):
        _wait_for_terminal_metadata(run)
