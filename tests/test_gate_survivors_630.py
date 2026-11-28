"""#630: what the mutation gate's targets did not hold once their cached results were measured again."""
# Each test here refuses one mutant that survived a fresh run of a target whose
# cache entry had gone stale; the target it belongs to names this file.
from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from arena.admin import auto_update_fetch as fetch, bore
from arena.admin.handlers_update import make_update_handlers
from arena.exec import interpreters
from arena.exec.client_lifecycle import ClientDisconnected, await_while_client_connected
from tests.test_handlers_update_parity_v4_169_39 import _make_req, _MockContext

# --- arena/exec/client_lifecycle.py -----------------------------------------

class _Closed:
    @staticmethod
    def is_closing() -> bool:
        return True


async def _slow_work() -> str:
    await asyncio.sleep(0.2)
    return "done"


def test_a_caller_that_passes_no_transport_is_not_given_the_requests_own():
    """`transport=None` says "do not watch"; the default says "watch the request's"."""
    request = SimpleNamespace(transport=_Closed())
    assert asyncio.run(await_while_client_connected(request, _slow_work(), transport=None)) == "done"
    with pytest.raises(ClientDisconnected):
        asyncio.run(await_while_client_connected(request, _slow_work()))


# --- arena/exec/interpreters.py ---------------------------------------------

@pytest.mark.parametrize(("name", "windows"), [("nt", True), ("posix", False)])
def test_windows_is_told_by_the_name_of_the_os(monkeypatch, name, windows):
    monkeypatch.setattr(interpreters, "os", SimpleNamespace(name=name))
    assert interpreters._on_windows() is windows


@pytest.mark.parametrize(("cfg", "on_windows", "runs"), [
    ({}, True, True),
    ({}, False, True),
    ({"platform": "any"}, True, True),
    ({"platform": "win"}, True, True),
    ({"platform": "win"}, False, False),
    ({"platform": "unix"}, True, False),
    ({"platform": "unix"}, False, True),
    ({"platform": "amiga"}, True, False),
    ({"platform": "amiga"}, False, False),
])
def test_an_interpreter_runs_where_its_platform_says(monkeypatch, cfg, on_windows, runs):
    monkeypatch.setattr(interpreters, "_on_windows", lambda: on_windows)
    assert interpreters.interpreter_runs_here(cfg) is runs


# --- arena/admin/bore.py ----------------------------------------------------

def test_the_tunnel_state_starts_with_nothing_running_and_no_url():
    """Read from the source: every test that touches the state puts its own values there first."""
    tree = ast.parse(Path(bore.__file__).read_text(encoding="utf-8"))
    (start,) = [node.value for node in tree.body
                if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "BORE_STATE"]
    assert ast.literal_eval(start) == {"proc": None, "url": "", "log": [], "monitor": None}


def test_the_monitor_thread_that_was_started_is_the_one_kept(monkeypatch):
    monkeypatch.setitem(bore.BORE_STATE, "monitor", None)
    drained = []
    monkeypatch.setattr(bore, "_bore_monitor_thread", lambda proc, port: drained.append((proc, port)))
    thread = bore._start_monitor("the process", 8765)
    thread.join(5)
    assert bore.BORE_STATE["monitor"] is thread
    assert drained == [("the process", 8765)]


# --- arena/admin/auto_update_fetch.py ---------------------------------------

def test_discarding_a_staging_tree_that_is_already_gone_is_not_an_error(tmp_path):
    fetch._discard_staging(tmp_path / "never-made", True)
    kept = tmp_path / "the-callers-own"
    kept.mkdir()
    fetch._discard_staging(kept, False)
    assert kept.is_dir()


def test_a_download_that_raises_is_raised_as_itself_and_its_staging_tree_is_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch.tempfile, "tempdir", str(tmp_path))

    def broken(**_kwargs):
        raise OSError("disk read error")

    monkeypatch.setattr(fetch, "_download_into", broken)
    with pytest.raises(OSError, match="disk read error"):
        fetch.download_release(asset_url="https://example.invalid/a.zip", asset_name="a.zip")
    assert list(tmp_path.iterdir()) == []


# --- arena/admin/handlers_update.py -----------------------------------------

@pytest.mark.parametrize(("request_", "repo"), [
    (_make_req("POST", "/v1/admin/update/check", is_bad_json=True), None),
    (_make_req("POST", "/v1/admin/update/check", ["owner/name"]), None),
    (_make_req("POST", "/v1/admin/update/check", "owner/name"), None),
    (_make_req("POST", "/v1/admin/update/check", {}), None),
    (_make_req("POST", "/v1/admin/update/check", {"repo": ""}), None),
    (_make_req("POST", "/v1/admin/update/check", {"repo": "   "}), None),
    (_make_req("POST", "/v1/admin/update/check", {"repo": None}), None),
    (_make_req("POST", "/v1/admin/update/check", {"repo": "  owner/name  "}), "owner/name"),
])
def test_a_check_looks_at_the_repo_it_was_given_and_otherwise_at_none(monkeypatch, request_, repo):
    monkeypatch.delenv("ARENA_UPDATE_REPO", raising=False)
    seen = []

    def record(*, current_version=None, repo=None):
        seen.append(repo)
        return {"ok": True, "current": "1.0", "latest": "1.0", "needs_update": False}

    with patch("arena.admin.auto_update.check_updates", side_effect=record):
        answer = asyncio.run(make_update_handlers(_MockContext())["update_check"](request_))
    assert answer.status == 200
    assert seen == [repo]
