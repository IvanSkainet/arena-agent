"""#768: the bridge imports, and publishes without overwriting, where hard links do not exist."""
# Android does not let an application create a hard link. The Python built
# for Android therefore has no `os.link` (measured: Termux, Python 3.14.10,
# `sys.platform == "android"`), and `link()` itself answers EACCES there.
# `arena/tasks/queue.py` read `os.link` at import, so `import unified_bridge`
# raised AttributeError and the bridge could not start on a phone.
# `arena/private_state.py` would have raised the same at its first
# publication without replacement.
#
# Both places publish a finished file under its final name, atomically and
# never over an existing one. Without hard links that is
# renameat2(RENAME_NOREPLACE); these tests pin the guarantee on that path and
# the import on a Python that lacks the names Android lacks.
#
# Sabotage record (Linux; the 14 tests of this file), each change alone:
#   1. `_link = os.link` restored in `arena/tasks/queue.py`: 2 failed, the
#      import test and the child that publishes.
#   2. `os.link(...)` restored in `arena/private_state.py`: 3 failed.
#   3. `_RENAME_NOREPLACE = 0` in `arena/private_paths.py` (a plain rename):
#      4 failed, every "second publisher" test; the first record was
#      overwritten.
#   4. `_keep_private` not called: 1 failed, the mode test.
#   5. only EACCES and EPERM lead to the rename: 1 failed, the sweep with
#      "os.link not supported".
#   6. every OSError of the link leads to the rename: 1 failed, the test with
#      "no space left".
#   7. the keywords are not checked: 1 failed, the misspelt keyword.
#   8. the refusal of the link raised instead of the last failure: 1 failed.
#
# Found by running the whole suite on the phone:
# `test_recovery_tolerates_a_staging_leaf_already_removed` in
# `tests/test_review_lifetime_boundaries_490.py` removed the staged name
# itself after the publication. After a rename that name is gone, so the test
# failed on the phone and nowhere else. It now runs on both paths and
# tolerates the absent name; without the tolerance the case without hard
# links fails on Linux as it did on the phone.
from __future__ import annotations

import errno
import json
import os
import stat
import subprocess  # nosec B404 -- a child interpreter with names removed from its own `os`
import sys
import tempfile
from pathlib import Path

import pytest

from arena import private_paths
from arena.private_state import write_private_json
from arena.tasks import queue

REPO_ROOT = Path(__file__).resolve().parents[1]

# Names the Python on Android does not have and Linux CPython does; read from
# a phone (#768). The child removes whichever of them exist here.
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


def _renameat2_works() -> bool:
    """Whether this kernel and the file system of the temporary directory move a file without replacing."""
    with tempfile.TemporaryDirectory() as directory:
        staged = Path(directory, "staged")
        staged.write_bytes(b"")
        try:
            private_paths._rename_without_replacing(staged, Path(directory, "published"), {})
        except OSError:
            return False
    return True


RENAMEAT2_WORKS = _renameat2_works()
renameat2_only = pytest.mark.skipif(
    not RENAMEAT2_WORKS,
    reason="renameat2(RENAME_NOREPLACE) is not available here; systems without it have hard links",
)


def _child_without_them(tmp_path: Path, *extra: str) -> dict:
    environment = dict(os.environ, ARENA_AGENT_HOME=str(tmp_path / "home"), ARENA_TOKEN_FILE=str(tmp_path / "token"))
    # nosemgrep: dangerous-subprocess-use-audit -- fixed argv (this interpreter, code and data from this file), no shell
    child = subprocess.run(  # nosec B603 -- fixed argv, no shell
        [sys.executable, "-c", CHILD_WITHOUT_THEM, json.dumps(ABSENT_ON_ANDROID), *extra],
        cwd=REPO_ROOT, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
    )
    assert child.returncode == 0, child.stderr[-2000:]
    return json.loads(child.stdout.strip().splitlines()[-1])


def _refuse(*args, **kwargs):
    raise PermissionError(13, "Permission denied")


def _not_supported(*args, **kwargs):
    raise OSError(errno.EOPNOTSUPP, "Operation not supported")


@pytest.fixture(name="no_hard_links")
def fixture_no_hard_links(monkeypatch):
    """The Python of Android: there is no os.link to call."""
    monkeypatch.setattr(private_paths, "_os_link", None)


@pytest.fixture(name="refused_hard_links")
def fixture_refused_hard_links(monkeypatch):
    """An older Python on Android: os.link exists and the system refuses it."""
    monkeypatch.setattr(private_paths, "_os_link", _refuse)


@pytest.fixture(name="without_hard_links", params=["no os.link", "os.link refused", "os.link not supported"])
def fixture_without_hard_links(request, monkeypatch):
    """Every shape of a system without hard links."""
    shapes = {"no os.link": None, "os.link refused": _refuse, "os.link not supported": _not_supported}
    monkeypatch.setattr(private_paths, "_os_link", shapes[request.param])


def _leftovers(directory: Path) -> list[str]:
    return sorted(entry.name for entry in directory.iterdir() if entry.name.endswith(".tmp"))


def test_the_skip_cannot_hide_the_loss_of_renameat2_on_linux():
    # The tests below are skipped where renameat2 does not work. On Linux it
    # works since kernel 3.15 on the file systems a temporary directory is on,
    # so a "skip" there would mean the code under test stopped working.
    if sys.platform == "linux":
        assert RENAMEAT2_WORKS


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
@pytest.mark.usefixtures("no_hard_links")
def test_a_private_file_is_published_without_hard_links(tmp_path):
    target = tmp_path / "state.json"

    write_private_json(target, {"n": 1}, replace=False)

    assert json.loads(target.read_text(encoding="utf-8")) == {"n": 1}
    assert _leftovers(tmp_path) == []


@renameat2_only
@pytest.mark.usefixtures("no_hard_links")
def test_a_second_publisher_does_not_overwrite_without_hard_links(tmp_path):
    target = tmp_path / "state.json"
    write_private_json(target, {"n": 1}, replace=False)

    with pytest.raises(FileExistsError):
        write_private_json(target, {"n": 2}, replace=False)

    assert json.loads(target.read_text(encoding="utf-8")) == {"n": 1}
    assert _leftovers(tmp_path) == []


@renameat2_only
@pytest.mark.usefixtures("refused_hard_links")
def test_a_refused_hard_link_is_published_by_renaming(tmp_path):
    target = tmp_path / "state.json"

    write_private_json(target, {"n": 1}, replace=False)
    with pytest.raises(FileExistsError):
        write_private_json(target, {"n": 2}, replace=False)

    assert json.loads(target.read_text(encoding="utf-8")) == {"n": 1}
    assert _leftovers(tmp_path) == []


@pytest.mark.skipif(os.name == "nt", reason="a refused hard link is raised as it is on Windows")
@pytest.mark.usefixtures("refused_hard_links")
def test_what_the_system_lacks_is_reported_when_renaming_is_not_available_either(tmp_path, monkeypatch):
    def not_available():
        raise OSError(errno.ENOSYS, "needs hard links or renameat2")

    monkeypatch.setattr(private_paths, "_renameat2", not_available)
    target = tmp_path / "state.json"

    with pytest.raises(OSError, match="needs hard links or renameat2") as failure:
        write_private_json(target, {"n": 1}, replace=False)

    assert failure.value.errno == errno.ENOSYS
    assert isinstance(failure.value.__cause__, PermissionError)
    assert not target.exists()
    assert _leftovers(tmp_path) == []


def test_an_error_of_the_link_that_is_not_a_refusal_is_raised_as_it_is(tmp_path, monkeypatch):
    def no_space(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    def must_not_run(*args):
        raise AssertionError("the rename was tried after an error that is not a refusal")

    monkeypatch.setattr(private_paths, "_os_link", no_space)
    monkeypatch.setattr(private_paths, "_rename_without_replacing", must_not_run)

    with pytest.raises(OSError) as failure:
        write_private_json(tmp_path / "state.json", {"n": 1}, replace=False)

    assert failure.value.errno == errno.ENOSPC


@pytest.mark.usefixtures("no_hard_links")
def test_a_misspelt_keyword_is_refused_and_nothing_is_published(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "staged").write_bytes(b"x")

    with pytest.raises(TypeError, match="dst_dirfd"):
        private_paths.link_without_replacing("staged", "published", dst_dirfd=3)

    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["staged"]


@renameat2_only
@pytest.mark.usefixtures("no_hard_links")
def test_the_published_file_is_private_even_if_the_rename_reset_its_mode(tmp_path, monkeypatch):
    real = private_paths._renameat2()

    def rename_on_a_file_system_that_resets_modes(source_fd, source, destination_fd, destination, flags):
        os.chmod(source, 0o644, dir_fd=None if source_fd == private_paths._AT_FDCWD else source_fd)
        return real(source_fd, source, destination_fd, destination, flags)

    monkeypatch.setattr(private_paths, "_renameat2", lambda: rename_on_a_file_system_that_resets_modes)
    target = tmp_path / "state.json"

    write_private_json(target, {"n": 1}, replace=False)

    assert stat.S_IMODE(target.stat().st_mode) == 0o600


@renameat2_only
@pytest.mark.usefixtures("no_hard_links")
def test_a_failed_task_record_is_published_once_without_hard_links(tmp_path):
    record = tmp_path / "t1.json"

    assert queue._publish_failed_task(record, {"id": "first"}) is True
    assert queue._publish_failed_task(record, {"id": "second"}) is False

    assert json.loads(record.read_text(encoding="utf-8")) == {"id": "first"}
    assert _leftovers(tmp_path) == []


@renameat2_only
@pytest.mark.usefixtures("without_hard_links")
def test_a_sweep_reclaims_what_is_free_and_keeps_what_exists_without_hard_links(tmp_path):
    running = tmp_path / "queue" / "running"
    failed = tmp_path / "queue" / "failed"
    running.mkdir(parents=True)
    for name in ("a", "b", "c"):
        (running / f"{name}.json").write_text(json.dumps({"id": name, "state": "running", "pid": 999_999_999}), encoding="utf-8")
    failed.mkdir()
    (failed / "b.json").write_text('{"important":"original"}', encoding="utf-8")

    result = queue.reclaim_interrupted_tasks(
        running=running, failed=failed, now_fn=lambda: "2026-12-07T00:00:00+00:00", alive=lambda _: False,
    )

    assert result["ok"] is True, result
    assert sorted(result["reclaimed"]) == ["a", "c"]
    assert (failed / "b.json").read_text(encoding="utf-8") == '{"important":"original"}'
    for name in ("a", "c"):
        record = json.loads((failed / f"{name}.json").read_text(encoding="utf-8"))
        assert (record["id"], record["state"], record["reason"]) == (name, "failed", "interrupted")
    assert sorted(entry.name for entry in failed.iterdir()) == ["a.json", "b.json", "c.json"]
    assert list(running.iterdir()) == []
