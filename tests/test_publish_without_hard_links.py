"""The bridge must import and keep its publication guarantee where hard links do not exist.

Why this file exists
--------------------
Android does not let an application create a hard link. The Python built
for Android therefore has no ``os.link`` (measured: Termux, Python 3.14.10,
``sys.platform == "android"``), and ``link()`` itself answers ``EACCES``
there. ``arena/tasks/queue.py`` read ``os.link`` at import, so
``import unified_bridge`` raised ``AttributeError`` and the bridge could not
start on a phone (#768). ``arena/private_state.py`` would have raised the
same at its first publication without replacement.

Both places publish a finished file under its final name, atomically and
never over an existing one. Without hard links that is
``renameat2(RENAME_NOREPLACE)``; these tests pin the guarantee on that path
and the import on a Python that lacks the names Android lacks.

Sabotage record (Linux, 8 tests)
--------------------------------
1. ``_link = os.link`` restored in ``arena/tasks/queue.py``: 2 failed, the
   import test and the child that publishes.
2. ``os.link(...)`` restored in ``arena/private_state.py``: 2 failed, the
   child that publishes and the refusal test.
3. ``_RENAME_NOREPLACE = 0`` in ``arena/private_paths.py`` (a plain
   rename): 4 failed, every "second publisher" test; the first record was
   overwritten.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from arena import private_paths
from arena.private_state import write_private_json
from arena.tasks import queue

REPO_ROOT = Path(__file__).resolve().parents[1]

# Names the Python on Android does not have and Linux CPython does; read from
# a phone (#768). The import test removes whichever of them exist here.
ABSENT_ON_ANDROID = {
    "os": ["link", "getloadavg", "getxattr", "setxattr", "listxattr", "removexattr", "posix_spawn",
           "posix_spawnp", "copy_file_range", "confstr", "ctermid", "memfd_create", "pidfd_open", "wait3"],
    "signal": ["SIGCLD", "pidfd_send_signal"],
    "resource": ["RLIMIT_OFILE"],
    "time": ["clock_settime", "clock_settime_ns"],
}

CHILD_WITHOUT_THEM = '''
import importlib, json, sys
from pathlib import Path
absent = json.loads(sys.argv[1])
for module_name, names in absent.items():
    try:
        module = importlib.import_module(module_name)
    except ImportError:
        continue
    for name in names:
        if hasattr(module, name):
            delattr(module, name)
import unified_bridge
report = {"imported": True}
if len(sys.argv) > 2:
    from arena.private_state import write_private_json
    from arena.tasks import queue
    work = Path(sys.argv[2])
    state = work / "state.json"
    write_private_json(state, {"n": 1}, replace=False)
    try:
        write_private_json(state, {"n": 2}, replace=False)
        report["second_private_write"] = "published"
    except FileExistsError:
        report["second_private_write"] = "FileExistsError"
    report["private_state"] = json.loads(state.read_text(encoding="utf-8"))
    record = work / "failed.json"
    report["first_record"] = queue._publish_failed_task(record, {"id": "first"})
    report["second_record"] = queue._publish_failed_task(record, {"id": "second"})
    report["record"] = json.loads(record.read_text(encoding="utf-8"))
    report["leftovers"] = sorted(entry.name for entry in work.iterdir() if entry.name.endswith(".tmp"))
print(json.dumps(report))
'''


def _child_without_them(tmp_path: Path, *extra: str) -> dict:
    environment = dict(os.environ, ARENA_AGENT_HOME=str(tmp_path / "home"), ARENA_TOKEN_FILE=str(tmp_path / "token"))
    child = subprocess.run(
        [sys.executable, "-c", CHILD_WITHOUT_THEM, json.dumps(ABSENT_ON_ANDROID), *extra],
        cwd=REPO_ROOT, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert child.returncode == 0, child.stderr[-2000:]
    return json.loads(child.stdout.strip().splitlines()[-1])


renameat2_only = pytest.mark.skipif(
    not sys.platform.startswith(("linux", "android")),
    reason="renameat2 is a Linux system call; other systems have hard links",
)


@pytest.fixture
def no_hard_links(monkeypatch):
    """The Python of Android: there is no os.link to call."""
    monkeypatch.setattr(private_paths, "_os_link", None)


@pytest.fixture
def refused_hard_links(monkeypatch):
    """An older Python on Android: os.link exists and the system refuses it."""
    def refuse(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(private_paths, "_os_link", refuse)


def _leftovers(directory: Path) -> list[str]:
    return sorted(entry.name for entry in directory.iterdir() if entry.name.endswith(".tmp"))


def test_the_bridge_imports_on_a_python_without_the_names_android_lacks(tmp_path):
    assert _child_without_them(tmp_path) == {"imported": True}


@renameat2_only
def test_a_process_without_os_link_publishes_once_and_never_overwrites(tmp_path):
    work = tmp_path / "work"
    work.mkdir()

    report = _child_without_them(tmp_path, str(work))

    assert report == {
        "imported": True,
        "second_private_write": "FileExistsError",
        "private_state": {"n": 1},
        "first_record": True,
        "second_record": False,
        "record": {"id": "first"},
        "leftovers": [],
    }


@renameat2_only
def test_a_private_file_is_published_without_hard_links(tmp_path, no_hard_links):
    target = tmp_path / "state.json"

    write_private_json(target, {"n": 1}, replace=False)

    assert json.loads(target.read_text(encoding="utf-8")) == {"n": 1}
    assert _leftovers(tmp_path) == []


@renameat2_only
def test_a_second_publisher_does_not_overwrite_without_hard_links(tmp_path, no_hard_links):
    target = tmp_path / "state.json"
    write_private_json(target, {"n": 1}, replace=False)

    with pytest.raises(FileExistsError):
        write_private_json(target, {"n": 2}, replace=False)

    assert json.loads(target.read_text(encoding="utf-8")) == {"n": 1}
    assert _leftovers(tmp_path) == []


@renameat2_only
def test_a_refused_hard_link_is_published_by_renaming(tmp_path, refused_hard_links):
    target = tmp_path / "state.json"

    write_private_json(target, {"n": 1}, replace=False)
    with pytest.raises(FileExistsError):
        write_private_json(target, {"n": 2}, replace=False)

    assert json.loads(target.read_text(encoding="utf-8")) == {"n": 1}
    assert _leftovers(tmp_path) == []


def test_the_refusal_is_reported_when_renaming_is_not_available(tmp_path, refused_hard_links, monkeypatch):
    def not_available(*args):
        raise OSError(38, "Function not implemented")

    monkeypatch.setattr(private_paths, "_rename_without_replacing", not_available)
    target = tmp_path / "state.json"

    with pytest.raises(PermissionError):
        write_private_json(target, {"n": 1}, replace=False)

    assert not target.exists()
    assert _leftovers(tmp_path) == []


@renameat2_only
def test_a_failed_task_record_is_published_once_without_hard_links(tmp_path, no_hard_links):
    record = tmp_path / "t1.json"

    assert queue._publish_failed_task(record, {"id": "first"}) is True
    assert queue._publish_failed_task(record, {"id": "second"}) is False

    assert json.loads(record.read_text(encoding="utf-8")) == {"id": "first"}
    assert _leftovers(tmp_path) == []


@renameat2_only
def test_an_interrupted_task_is_recorded_as_failed_without_hard_links(tmp_path, no_hard_links):
    running = tmp_path / "queue" / "running"
    failed = tmp_path / "queue" / "failed"
    running.mkdir(parents=True)
    (running / "t1.json").write_text(json.dumps({"id": "t1", "state": "running", "pid": 999_999_999}), encoding="utf-8")

    result = queue.reclaim_interrupted_tasks(
        running=running, failed=failed, now_fn=lambda: "2026-12-07T00:00:00+00:00", alive=lambda _: False,
    )

    assert result["ok"] is True, result
    assert not (running / "t1.json").exists()
    assert json.loads((failed / "t1.json").read_text(encoding="utf-8"))["id"] == "t1"
    assert _leftovers(failed) == []
