"""The reaper of MCP servers: records it cannot read, records under one name, and the handle it signals (#786)."""
from __future__ import annotations

import json
import logging
import os
import subprocess  # nosec B404 -- a real server is the thing under test
import sys

import pytest

from arena.mcp_client import orphans
from arena.mcp_client.client import McpClientManager
from arena.process_identity import NoMarker, same_process
from tests.test_mcp_orphans_786 import (
    BRIDGE,
    BRIDGE_MARK,
    DAY,
    NOTHING,
    SERVER,
    SKIPPED,
    STOPPED,
    FakeNoSuchProcess,
    FakeTimeoutExpired,
    Table,
    an_orphan,
    marked,
    unmarked,
    write,
)

LEFT = "files.left-4100.json"


@pytest.fixture(name="table")
def _table(monkeypatch):
    return Table(monkeypatch)


@pytest.fixture(name="run")
def _run(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    return run


def unread(*names):
    return {"ok": True, "reaped": [], "skipped": [], "unread": list(names)}


# --- a file that is there and cannot be read ----------------------------------------------------

@pytest.fixture(name="refused")
def _refused(run, monkeypatch):
    """A record whose file refuses to be read, and the error it refuses with."""
    path = marked(run)
    state = {"error": PermissionError("no"), "asked": 0}
    read_text = type(path).read_text

    def read(self, *args, **kwargs):
        if self != path or state["error"] is None:
            return read_text(self, *args, **kwargs)
        state["asked"] += 1
        raise state["error"]

    monkeypatch.setattr(type(path), "read_text", read)
    return path, state


def test_a_file_that_cannot_be_read_is_kept_and_named_in_the_answer(table, refused):
    path, _ = refused
    an_orphan(table)
    assert orphans.reap([path]) == unread("files.json")
    assert path.exists()
    assert not table.asked


@pytest.mark.parametrize("error", [OSError("input/output error"), IsADirectoryError("a directory")])
def test_any_failure_to_read_but_absence_keeps_the_file(table, refused, error):
    path, state = refused
    state["error"] = error
    assert orphans.reap([path]) == unread("files.json")
    assert path.exists()


def test_a_later_pass_that_can_read_the_file_judges_the_record(table, refused):
    path, state = refused
    an_orphan(table)
    assert orphans.reap([path]) == unread("files.json")
    state["error"] = None
    assert orphans.reap([path]) == STOPPED
    assert not path.exists()


def test_the_records_after_an_unread_file_are_judged(run, table, refused):
    path, _ = refused
    an_orphan(table)
    table.order[4200] = 900.0
    table.marker[4200] = NoMarker.UNKNOWN
    other = marked(run, "other", pid=4200)
    last = marked(run, "last")
    assert orphans.reap([path, other, last]) == {
        "ok": True, "reaped": [SERVER], "skipped": [4200], "unread": ["files.json"]}
    assert [path.exists(), other.exists(), last.exists()] == [True, True, False]


def test_the_log_names_an_unread_file_once_with_the_kind_of_failure(table, refused, caplog):
    path, state = refused
    with caplog.at_level(logging.INFO, logger=orphans.__name__):
        assert orphans.reap([path]) == unread("files.json")
        state["error"] = OSError("another failure")
        assert orphans.reap([path]) == unread("files.json")
    assert [record.getMessage() for record in caplog.records] == [
        "MCP pid file files.json is kept: it could not be read (PermissionError)"]
    assert state["asked"] == 2


# --- numbers and seconds that no system gives ---------------------------------------------------

@pytest.mark.parametrize("field", ["pid", "bridge_pid"])
@pytest.mark.parametrize("number", [2**32, 10**400])
def test_a_number_above_32_bits_is_not_a_process_number(run, table, field, number):
    path = marked(run, **{field: number})
    assert orphans.reap([path]) == NOTHING
    assert not path.exists()
    assert not table.order_asked


def test_the_largest_32_bit_number_is_a_process_number(run, table):
    largest = 2**32 - 1
    table.order[largest] = NoMarker.UNKNOWN
    path = marked(run, pid=largest)
    assert orphans.reap([path]) == {"ok": True, "reaped": [], "skipped": [largest], "unread": []}
    assert path.exists()


def test_recorded_seconds_too_large_for_a_float_leave_the_server_and_the_pass_goes_on(run, table):
    an_orphan(table)
    table.order[4200] = 900.0
    table.marker[4200] = "tick:20:900"
    first = unmarked(run, started=10**400)
    second = marked(run, "second", pid=4200, process_start="tick:20:900")
    assert orphans.reap([first, second]) == {"ok": True, "reaped": [4200], "skipped": [SERVER], "unread": []}
    assert [first.exists(), second.exists()] == [True, False]


# --- the handle is taken before the last verdict ------------------------------------------------

def _as_the_handle_is_taken(table, change):
    """Run `change` at the moment psutil hands out the handle: after the first verdict, before the signal."""
    hand_out = table.Process

    def process(pid):
        handle = hand_out(pid)
        change()
        return handle

    table.Process = process


def test_a_number_that_went_to_another_process_before_the_handle_is_not_signalled(run, table):
    an_orphan(table)
    path = marked(run)
    _as_the_handle_is_taken(table, lambda: table.marker.update({SERVER: "tick:20:999"}))
    assert orphans.reap([path]) == SKIPPED
    assert table.asked == [("Process", SERVER)]
    assert not path.exists()


def test_a_server_that_ended_before_the_handle_is_not_signalled(run, table):
    an_orphan(table)
    path = marked(run)
    _as_the_handle_is_taken(table, lambda: table.order.pop(SERVER))
    assert orphans.reap([path]) == NOTHING
    assert table.asked == [("Process", SERVER)]
    assert not path.exists()


def test_a_server_that_can_no_longer_be_inspected_is_not_signalled(run, table):
    an_orphan(table)
    path = marked(run)
    _as_the_handle_is_taken(table, lambda: table.order.update({SERVER: NoMarker.UNKNOWN}))
    assert orphans.reap([path]) == SKIPPED
    assert table.asked == [("Process", SERVER)]
    assert path.exists()


def test_a_bridge_that_is_found_after_all_keeps_its_server(run, table):
    an_orphan(table)
    path = marked(run)
    _as_the_handle_is_taken(table, lambda: table.marker.update({BRIDGE: BRIDGE_MARK}))
    assert orphans.reap([path]) == NOTHING
    assert table.asked == [("Process", SERVER)]
    assert path.exists()


def test_the_server_is_looked_at_again_after_the_handle_and_then_signalled(run, table):
    an_orphan(table)
    path = marked(run)
    seen = []
    _as_the_handle_is_taken(table, lambda: seen.append(list(table.order_asked)))
    assert orphans.reap([path]) == STOPPED
    assert seen == [[SERVER]]
    assert table.order_asked == [SERVER, SERVER]
    assert table.asked == [("Process", SERVER), ("terminate", SERVER), ("wait", SERVER)]


# --- the end of a killed server is waited for ---------------------------------------------------

@pytest.mark.parametrize("error", [FakeTimeoutExpired(), OSError("no")])
def test_a_killed_server_whose_end_is_not_seen_keeps_its_record(run, table, error):
    an_orphan(table)
    table.refuses["wait"] = [FakeTimeoutExpired(), error]
    path = marked(run)
    assert orphans.reap([path]) == SKIPPED
    assert table.asked[-2:] == [("kill", SERVER), ("wait", SERVER)]
    assert path.exists()


def test_a_killed_server_that_is_gone_when_waited_for_counts_as_stopped(run, table):
    an_orphan(table)
    table.refuses["wait"] = [FakeTimeoutExpired(), FakeNoSuchProcess()]
    path = marked(run)
    assert orphans.reap([path]) == STOPPED
    assert table.asked[-2:] == [("kill", SERVER), ("wait", SERVER)]
    assert not path.exists()


def test_an_error_of_the_program_in_the_wait_after_the_kill_is_not_swallowed(run, table):
    an_orphan(table)
    table.refuses["wait"] = [FakeTimeoutExpired(), KeyError("a fault of the program")]
    path = marked(run)
    with pytest.raises(KeyError):
        orphans.reap([path])


# --- a new record under a name that has one -----------------------------------------------------

def test_a_record_that_was_left_moves_aside_for_the_new_one(run):
    path = marked(run)
    earlier = json.loads(path.read_text(encoding="utf-8"))
    orphans.keep_earlier_record(path)
    assert sorted(found.name for found in run.iterdir()) == [LEFT]
    assert json.loads((run / LEFT).read_text(encoding="utf-8")) == earlier


def test_the_record_set_aside_is_judged_by_the_next_pass(run, table):
    path = marked(run)
    orphans.keep_earlier_record(path)
    an_orphan(table)
    assert orphans.reap(sorted(run.glob("*.json"))) == STOPPED
    assert not list(run.iterdir())


def test_no_earlier_record_nothing_to_keep(run):
    orphans.keep_earlier_record(run / "files.json")
    assert not list(run.iterdir())


@pytest.mark.parametrize("text", ["not json", "{}", '{"pid": 4100}', '{"pid": true, "bridge_pid": 4000}'])
def test_a_file_that_names_no_server_is_left_to_be_overwritten(run, text):
    path = run / "files.json"
    path.write_text(text, encoding="utf-8")
    orphans.keep_earlier_record(path)
    assert [found.name for found in run.iterdir()] == ["files.json"]
    assert path.read_text(encoding="utf-8") == text


def test_an_earlier_record_that_cannot_be_read_is_left_where_it_is(refused):
    path, state = refused
    orphans.keep_earlier_record(path)
    assert state["asked"] == 1
    assert [found.name for found in path.parent.iterdir()] == ["files.json"]


def test_an_earlier_record_that_cannot_be_moved_is_left_where_it_is(run, monkeypatch):
    path = marked(run)
    moves = []

    def replace(self, target):
        moves.append((self.name, target.name))
        raise PermissionError("in use")

    monkeypatch.setattr(type(path), "replace", replace)
    orphans.keep_earlier_record(path)
    assert moves == [("files.json", LEFT)]
    assert path.exists()


def test_the_second_record_of_one_server_set_aside_replaces_the_first(run):
    first = marked(run, started=1.0)
    orphans.keep_earlier_record(first)
    second = marked(run, started=2.0)
    orphans.keep_earlier_record(second)
    assert [found.name for found in run.iterdir()] == [LEFT]
    assert json.loads((run / LEFT).read_text(encoding="utf-8"))["started"] == 2.0


def test_a_name_with_dots_keeps_all_of_them(run):
    path = write(run, "files.v2", pid=4100, bridge_pid=4000)
    orphans.keep_earlier_record(path)
    assert [found.name for found in run.iterdir()] == ["files.v2.left-4100.json"]


# --- records under one name, through the manager ------------------------------------------------

class _Proc:
    def __init__(self, pid):
        """Stand for the process of a server: only its number is read."""
        self.pid = pid


class _Numbered:
    command = sys.executable

    def __init__(self, pid):
        """Hold a process the way the client of a server does."""
        self.proc = _Proc(pid)


def test_the_manager_keeps_the_record_of_a_server_it_replaces(tmp_path, monkeypatch):
    config = tmp_path / "mcp.json"
    config.write_text("{}", encoding="utf-8")
    manager = McpClientManager(config_path=config)
    monkeypatch.setattr(orphans, "_start_marker", lambda pid: f"tick:20:{pid}")
    manager._record_pidfile("files", _Numbered(4100))
    manager._record_pidfile("files", _Numbered(4200))
    run = manager._pidfile("files").parent
    found = {path.name: json.loads(path.read_text(encoding="utf-8")) for path in run.iterdir()}
    assert sorted(found) == ["files.json", LEFT]
    assert [found[LEFT]["pid"], found[LEFT]["process_start"]] == [4100, "tick:20:4100"]
    assert [found["files.json"]["pid"], found["files.json"]["process_start"]] == [4200, "tick:20:4200"]
    assert found["files.json"]["bridge_pid"] == os.getpid()
    manager._clear_pidfile("files")
    assert [path.name for path in run.iterdir()] == [LEFT]


class _Held:
    def __init__(self, stops):
        """Stand for the client of a server this manager started."""
        self._stops = stops

    def stop(self):
        self._stops.append(self)


def test_a_clean_shutdown_removes_the_records_of_its_own_servers_only(tmp_path):
    config = tmp_path / "mcp.json"
    config.write_text("{}", encoding="utf-8")
    manager = McpClientManager(config_path=config)
    run = manager._pidfile("files").parent
    stops = []
    held = {"files": _Held(stops), "notes": _Held(stops)}
    manager._clients.update(held)
    for name in ("files", "notes", "of-another-bridge", LEFT.removesuffix(".json")):
        marked(run, name)
    manager.stop_all()
    assert stops == [held["files"], held["notes"]]
    assert not manager._clients
    assert sorted(path.name for path in run.iterdir()) == [LEFT, "of-another-bridge.json"]


# --- real processes, through the manager --------------------------------------------------------

class _Client:
    command = sys.executable

    def __init__(self, proc):
        """Hold the process the way the client of a server does."""
        self.proc = proc


@pytest.fixture(name="psutil_is_here")
def _psutil_is_here():
    """Without psutil an orphan is left with its record, which a test above covers; these stop one."""
    pytest.importorskip("psutil")


@pytest.fixture(name="server")
def _server():
    argv = [sys.executable, "-c", "import sys; sys.stdin.read()"]
    # nosemgrep: dangerous-subprocess-use-audit -- argv is this interpreter and a script written in the test
    with subprocess.Popen(argv, stdin=subprocess.PIPE) as child:  # nosec B603 -- argv is built in this test
        yield child
        if child.poll() is None:
            child.kill()


def _manager(tmp_path):
    config = tmp_path / "mcp.json"
    config.write_text("{}", encoding="utf-8")
    return McpClientManager(config_path=config)


def _recorded(manager, server):
    manager._record_pidfile("files", _Client(server))
    path = manager._pidfile("files")
    return path, json.loads(path.read_text(encoding="utf-8"))


def test_a_real_server_recorded_by_this_bridge_is_left(tmp_path, server):
    manager = _manager(tmp_path)
    path, record = _recorded(manager, server)
    assert record["pid"] == server.pid
    assert record["bridge_pid"] == os.getpid()
    assert manager.reap_orphans() == NOTHING
    assert path.exists()
    assert server.poll() is None


def test_a_real_record_carries_both_markers_where_the_system_gives_them(tmp_path, server):
    _, record = _recorded(_manager(tmp_path), server)
    assert record["process_start"] != record["owner_start"]
    assert same_process(record["process_start"], server.pid) is True
    assert same_process(record["owner_start"], os.getpid()) is True


@pytest.mark.usefixtures("psutil_is_here")
def test_a_real_server_of_an_earlier_bridge_with_this_number_is_stopped(tmp_path, server):
    manager = _manager(tmp_path)
    path, record = _recorded(manager, server)
    # The marker of another process under the number of this one: the bridge that wrote it is gone.
    record["owner_start"] = record["process_start"]
    path.write_text(json.dumps(record), encoding="utf-8")
    assert manager.reap_orphans() == {"ok": True, "reaped": [server.pid], "skipped": [], "unread": []}
    assert not path.exists()
    assert server.wait(timeout=30) is not None


def test_a_real_number_that_another_process_took_is_left(tmp_path, server):
    manager = _manager(tmp_path)
    path, record = _recorded(manager, server)
    # The record is of an earlier server under this number, written by a bridge that is gone.
    record["process_start"], record["owner_start"] = record["owner_start"], record["process_start"]
    path.write_text(json.dumps(record), encoding="utf-8")
    assert manager.reap_orphans() == {"ok": True, "reaped": [], "skipped": [server.pid], "unread": []}
    assert not path.exists()
    assert server.poll() is None


@pytest.mark.usefixtures("psutil_is_here")
def test_a_real_unmarked_orphan_is_stopped(tmp_path, server):
    manager = _manager(tmp_path)
    path, record = _recorded(manager, server)
    ended = _ended_process_number()
    old = {key: record[key] for key in ("name", "pid", "started", "command")}
    path.write_text(json.dumps({**old, "bridge_pid": ended}), encoding="utf-8")
    assert manager.reap_orphans() == {"ok": True, "reaped": [server.pid], "skipped": [], "unread": []}
    assert server.wait(timeout=30) is not None


def test_a_real_unmarked_server_recorded_a_week_ago_is_left(tmp_path, server):
    manager = _manager(tmp_path)
    path, record = _recorded(manager, server)
    old = {"name": "files", "pid": server.pid, "bridge_pid": _ended_process_number(),
           "started": record["started"] - 7 * DAY}
    path.write_text(json.dumps(old), encoding="utf-8")
    assert manager.reap_orphans() == {"ok": True, "reaped": [], "skipped": [server.pid], "unread": []}
    assert not path.exists()
    assert server.poll() is None


def _ended_process_number():
    argv = [sys.executable, "-c", "pass"]
    # nosemgrep: dangerous-subprocess-use-audit -- argv is this interpreter and a script written in the test
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL) as child:  # nosec B603 -- argv is built in this test
        child.wait(timeout=30)
    return child.pid
