"""Which recorded MCP servers the reaper stops, which it leaves, and which records it drops (#786, #787)."""

from __future__ import annotations

import json
import logging
import os
import subprocess  # nosec B404 -- a real process is the thing under test
import sys

import pytest

from arena.mcp_client import McpClientManager, orphans
from arena.process_identity import NoMarker, same_process

SERVER = 4100
BRIDGE = 4000
BOOT = "11111111-2222-3333-4444-555555555555"
SERVER_MARK = f"tick:{BOOT}:900"
BRIDGE_MARK = f"tick:{BOOT}:500"
RECORDED_AT = 1_800_000_000.0
DAY = 86400


class FakeError(Exception):
    """What the stand-in psutil raises, and the parent of its other errors."""


class FakeNoSuchProcess(FakeError):
    pass


class FakeAccessDenied(FakeError):
    pass


class FakeTimeoutExpired(FakeError):
    pass


class FakeProcess:
    def __init__(self, table, pid):
        """Remember the table that writes down what is asked of this process."""
        self._table, self.pid = table, pid

    def _act(self, action):
        self._table.asked.append((action, self.pid))
        error = self._table.refuses.get(action)
        if error is not None:
            raise error

    def terminate(self):
        self._act("terminate")

    def wait(self, timeout=None):
        self._table.waits.append(timeout)
        self._act("wait")

    def kill(self):
        self._act("kill")


class Table:
    """The answers of process_identity and a psutil that writes down what it was asked to do."""

    Error = FakeError
    NoSuchProcess = FakeNoSuchProcess

    def __init__(self, monkeypatch):
        """Put this table in the place of every answer the reaper asks for."""
        self.order: dict[int, object] = {}
        self.seconds: dict[int, object] = {}
        self.marker: dict[int, object] = {}
        self.asked: list[tuple[str, int]] = []
        self.order_asked: list[int] = []
        self.waits: list[object] = []
        self.refuses: dict[str, Exception] = {}
        monkeypatch.setattr(orphans, "_start_order", self._order)
        monkeypatch.setattr(orphans, "_start_seconds", self._seconds)
        monkeypatch.setattr(orphans, "_same_process", self._same)
        monkeypatch.setattr(orphans, "_psutil_or_none", self._itself)
        monkeypatch.setattr(orphans, "_reported", set())

    def _order(self, pid):
        self.order_asked.append(pid)
        return self.order.get(pid, NoMarker.GONE)

    def _seconds(self, pid):
        return self.seconds.get(pid, NoMarker.UNKNOWN)

    def _itself(self):
        return self

    def _same(self, recorded, pid):
        current = self.marker.get(pid, NoMarker.GONE)
        if current is NoMarker.GONE:
            return False
        return recorded == current if isinstance(current, str) else None

    def Process(self, pid):  # noqa: N802 - the name psutil gives it
        self.asked.append(("Process", pid))
        error = self.refuses.get("Process")
        if error is not None:
            raise error
        return FakeProcess(self, pid)

    def stopped(self):
        return [pid for action, pid in self.asked if action in ("terminate", "kill")]


@pytest.fixture(name="table")
def _table(monkeypatch):
    return Table(monkeypatch)


@pytest.fixture(name="run")
def _run(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    return run


def write(run, file="files", **fields):
    path = run / f"{file}.json"
    path.write_text(json.dumps(fields), encoding="utf-8")
    return path


def marked(run, name="files", **changes):
    """A record as this version writes it: the server and its bridge, each with its start marker."""
    record = {"name": name, "pid": SERVER, "bridge_pid": BRIDGE, "started": RECORDED_AT, "command": "python",
              "process_start": SERVER_MARK, "owner_start": BRIDGE_MARK}
    record.update(changes)
    return write(run, name, **record)


def unmarked(run, name="files", **changes):
    """A record as 4.172.0 wrote it: two numbers and the seconds at which it was written."""
    record = {"name": name, "pid": SERVER, "bridge_pid": BRIDGE, "started": RECORDED_AT, "command": "python"}
    record.update(changes)
    return write(run, name, **record)


def an_orphan(table):
    """The server runs and is the recorded one; nobody holds the number of its bridge."""
    table.order[SERVER] = 900.0
    table.marker[SERVER] = SERVER_MARK
    table.seconds[SERVER] = RECORDED_AT


STOPPED = {"ok": True, "reaped": [SERVER], "skipped": []}
SKIPPED = {"ok": True, "reaped": [], "skipped": [SERVER]}
NOTHING = {"ok": True, "reaped": [], "skipped": []}


# --- a file that is not a record ---------------------------------------------------------------

def test_a_file_that_is_not_json_is_removed_and_nothing_is_stopped(run, table):
    path = run / "files.json"
    path.write_text("{", encoding="utf-8")
    assert orphans.reap([path]) == NOTHING
    assert not path.exists()
    assert not table.asked
    assert not table.order_asked


def test_a_file_that_is_gone_is_passed_over(run, table):
    assert orphans.reap([run / "never.json"]) == NOTHING
    assert not table.asked


@pytest.mark.parametrize("fields", [
    {"pid": "4100", "bridge_pid": BRIDGE},
    {"pid": True, "bridge_pid": BRIDGE},
    {"pid": 0, "bridge_pid": BRIDGE},
    {"pid": -4100, "bridge_pid": BRIDGE},
    {"pid": 41.5, "bridge_pid": BRIDGE},
    {"bridge_pid": BRIDGE},
    {"pid": SERVER},
    {"pid": SERVER, "bridge_pid": "4000"},
    {"pid": SERVER, "bridge_pid": True},
    {"pid": SERVER, "bridge_pid": 0},
    {"pid": SERVER, "bridge_pid": None},
])
def test_a_record_without_two_process_numbers_is_removed_and_nothing_is_stopped(run, table, fields):
    an_orphan(table)
    table.order[1] = 1.0
    path = write(run, **fields)
    assert orphans.reap([path]) == NOTHING
    assert not path.exists()
    assert not table.asked
    assert not table.order_asked


def test_one_is_a_process_number_for_a_server_and_for_a_bridge(run, table):
    table.order[1] = 5.0
    table.marker[1] = "tick:init"
    path = write(run, pid=1, bridge_pid=1, process_start="tick:init", owner_start="tick:init")
    assert orphans.reap([path]) == NOTHING
    assert path.exists()
    assert table.order_asked == [1]


@pytest.mark.parametrize("text", ["[4100, 4000]", "4100", "null", '"files"'])
def test_json_that_is_not_an_object_is_removed(run, table, text):
    path = run / "files.json"
    path.write_text(text, encoding="utf-8")
    assert orphans.reap([path]) == NOTHING
    assert not path.exists()
    assert not table.asked


# --- the server itself -------------------------------------------------------------------------

@pytest.mark.parametrize("record", [marked, unmarked])
def test_the_record_of_a_server_that_has_ended_is_removed(run, table, record):
    table.order[BRIDGE] = 500.0
    table.marker[BRIDGE] = BRIDGE_MARK
    path = record(run)
    assert orphans.reap([path]) == NOTHING
    assert not path.exists()
    assert not table.asked


@pytest.mark.parametrize("record", [marked, unmarked])
def test_a_server_whose_start_cannot_be_read_is_left_with_its_record(run, table, record):
    an_orphan(table)
    table.order[SERVER] = NoMarker.UNKNOWN
    path = record(run)
    assert orphans.reap([path]) == SKIPPED
    assert path.exists()
    assert not table.asked


# --- a record with markers ---------------------------------------------------------------------

def test_an_orphan_with_markers_is_terminated_and_its_record_removed(run, table):
    an_orphan(table)
    path = marked(run)
    assert orphans.reap([path]) == STOPPED
    assert table.asked == [("Process", SERVER), ("terminate", SERVER), ("wait", SERVER)]
    assert table.waits == [5]
    assert not path.exists()


def test_a_bridge_number_taken_by_another_process_does_not_protect_the_server(run, table):
    an_orphan(table)
    table.order[BRIDGE] = 100.0
    table.marker[BRIDGE] = f"tick:{BOOT}:100"
    assert orphans.reap([marked(run)]) == STOPPED


def test_a_server_whose_bridge_runs_is_left_and_not_reported(run, table):
    an_orphan(table)
    table.marker[BRIDGE] = BRIDGE_MARK
    path = marked(run)
    assert orphans.reap([path]) == NOTHING
    assert path.exists()
    assert not table.asked


def test_a_bridge_that_cannot_be_inspected_is_not_a_bridge_that_is_gone(run, table):
    an_orphan(table)
    table.marker[BRIDGE] = NoMarker.UNKNOWN
    path = marked(run)
    assert orphans.reap([path]) == SKIPPED
    assert path.exists()
    assert not table.asked


def test_a_server_number_taken_by_another_process_is_left_and_the_record_dropped(run, table):
    an_orphan(table)
    table.marker[SERVER] = f"tick:{BOOT}:901"
    path = marked(run)
    assert orphans.reap([path]) == SKIPPED
    assert not path.exists()
    assert not table.asked


def test_a_server_that_cannot_be_matched_with_its_marker_is_left_with_its_record(run, table):
    an_orphan(table)
    table.marker[SERVER] = NoMarker.UNKNOWN
    path = marked(run)
    assert orphans.reap([path]) == SKIPPED
    assert path.exists()
    assert not table.asked


def test_the_markers_decide_and_the_seconds_of_the_record_are_not_read(run, table):
    an_orphan(table)
    table.seconds[SERVER] = RECORDED_AT + 30 * DAY
    assert orphans.reap([marked(run, started=None)]) == STOPPED


def test_this_bridge_is_the_owner_when_the_marker_is_its_own(run, table):
    an_orphan(table)
    table.marker[os.getpid()] = BRIDGE_MARK
    path = marked(run, bridge_pid=os.getpid())
    assert orphans.reap([path]) == NOTHING
    assert path.exists()


def test_a_record_of_an_earlier_bridge_that_had_this_number_is_an_orphan(run, table):
    an_orphan(table)
    table.marker[os.getpid()] = f"tick:{BOOT}:700"
    assert orphans.reap([marked(run, bridge_pid=os.getpid())]) == STOPPED


# --- a record of 4.172.0: numbers and seconds only ---------------------------------------------

def test_an_unmarked_orphan_started_near_the_recorded_seconds_is_stopped(run, table):
    an_orphan(table)
    path = unmarked(run)
    assert orphans.reap([path]) == STOPPED
    assert not path.exists()


@pytest.mark.parametrize("field", ["process_start", "owner_start"])
@pytest.mark.parametrize("value", [None, 900, ["tick"], {"tick": 900}])
def test_a_marker_that_is_not_text_is_no_marker(run, table, field, value):
    an_orphan(table)
    table.marker[SERVER] = "tick:another"
    table.marker[BRIDGE] = "tick:another"
    assert orphans.reap([unmarked(run, **{field: value})]) == STOPPED


def test_an_unmarked_record_of_this_bridge_is_left_without_asking(run, table):
    an_orphan(table)
    path = unmarked(run, bridge_pid=os.getpid())
    assert orphans.reap([path]) == NOTHING
    assert path.exists()
    assert table.order_asked == [SERVER]


@pytest.mark.parametrize(("bridge_order", "expected"), [
    (899.0, NOTHING),
    (900.0, NOTHING),
    (901.0, STOPPED),
])
def test_an_unmarked_bridge_owns_the_server_only_if_it_started_no_later(run, table, bridge_order, expected):
    an_orphan(table)
    table.order[BRIDGE] = bridge_order
    path = unmarked(run)
    assert orphans.reap([path]) == expected
    assert path.exists() is (expected is NOTHING)


def test_an_unmarked_bridge_that_cannot_be_inspected_keeps_the_server(run, table):
    an_orphan(table)
    table.order[BRIDGE] = NoMarker.UNKNOWN
    path = unmarked(run)
    assert orphans.reap([path]) == SKIPPED
    assert path.exists()
    assert not table.asked


@pytest.mark.parametrize(("apart", "expected"), [
    (0, STOPPED),
    (DAY, STOPPED),
    (-DAY, STOPPED),
    (DAY + 1, SKIPPED),
    (-DAY - 1, SKIPPED),
])
def test_a_day_is_the_margin_between_the_recorded_seconds_and_the_start(run, table, apart, expected):
    an_orphan(table)
    table.seconds[SERVER] = RECORDED_AT + apart
    path = unmarked(run)
    assert orphans.reap([path]) == expected
    assert not path.exists()
    assert bool(table.stopped()) is (expected is STOPPED)


@pytest.mark.parametrize("seconds", [NoMarker.UNKNOWN, NoMarker.GONE])
def test_an_unmarked_server_whose_start_seconds_cannot_be_told_is_left_with_its_record(run, table, seconds):
    an_orphan(table)
    table.seconds[SERVER] = seconds
    path = unmarked(run)
    assert orphans.reap([path]) == SKIPPED
    assert path.exists()
    assert not table.asked


@pytest.mark.parametrize("started", [None, "soon", "", [], 0, -1.0, "nan", "inf", "-inf"])
def test_recorded_seconds_that_are_not_a_time_leave_the_server_with_its_record(run, table, started):
    an_orphan(table)
    table.seconds[SERVER] = 5.0
    path = unmarked(run, started=started)
    assert orphans.reap([path]) == SKIPPED
    assert path.exists()
    assert not table.asked


@pytest.mark.parametrize("started", [1, 0.5])
def test_the_first_second_of_the_epoch_is_a_time(run, table, started):
    an_orphan(table)
    table.seconds[SERVER] = 5.0
    assert orphans.reap([unmarked(run, started=started)]) == STOPPED


def test_recorded_seconds_written_as_text_are_read(run, table):
    an_orphan(table)
    assert orphans.reap([unmarked(run, started=str(RECORDED_AT))]) == STOPPED


def test_a_record_without_seconds_leaves_the_server(run, table):
    an_orphan(table)
    path = write(run, pid=SERVER, bridge_pid=BRIDGE)
    assert orphans.reap([path]) == SKIPPED
    assert path.exists()


# --- stopping ----------------------------------------------------------------------------------

def test_without_psutil_the_orphan_is_left_with_its_record(run, table, monkeypatch):
    an_orphan(table)
    monkeypatch.setattr(orphans, "_psutil_or_none", lambda: None)
    path = marked(run)
    assert orphans.reap([path]) == SKIPPED
    assert path.exists()


def test_an_orphan_that_ended_before_it_was_stopped_is_not_reported(run, table):
    an_orphan(table)
    table.refuses["Process"] = FakeNoSuchProcess()
    path = marked(run)
    assert orphans.reap([path]) == NOTHING
    assert not path.exists()


def test_an_orphan_that_ended_as_it_was_terminated_is_not_reported(run, table):
    an_orphan(table)
    table.refuses["terminate"] = FakeNoSuchProcess()
    path = marked(run)
    assert orphans.reap([path]) == NOTHING
    assert not path.exists()
    assert ("wait", SERVER) not in table.asked


@pytest.mark.parametrize("action", ["Process", "terminate"])
@pytest.mark.parametrize("error", [FakeAccessDenied(), PermissionError("no"), OSError("no")])
def test_an_orphan_that_could_not_be_terminated_keeps_its_record(run, table, action, error):
    an_orphan(table)
    table.refuses[action] = error
    path = marked(run)
    assert orphans.reap([path]) == SKIPPED
    assert path.exists()
    assert ("wait", SERVER) not in table.asked


@pytest.mark.parametrize("error", [FakeTimeoutExpired(), OSError("no")])
def test_an_orphan_that_does_not_end_in_time_is_killed(run, table, error):
    an_orphan(table)
    table.refuses["wait"] = error
    path = marked(run)
    assert orphans.reap([path]) == STOPPED
    assert table.asked[-2:] == [("wait", SERVER), ("kill", SERVER)]
    assert not path.exists()


def test_an_orphan_that_ended_before_the_kill_counts_as_stopped(run, table):
    an_orphan(table)
    table.refuses.update(wait=FakeTimeoutExpired(), kill=FakeNoSuchProcess())
    path = marked(run)
    assert orphans.reap([path]) == STOPPED
    assert not path.exists()


@pytest.mark.parametrize("error", [FakeAccessDenied(), OSError("no")])
def test_an_orphan_that_could_not_be_killed_keeps_its_record(run, table, error):
    an_orphan(table)
    table.refuses.update(wait=FakeTimeoutExpired(), kill=error)
    path = marked(run)
    assert orphans.reap([path]) == SKIPPED
    assert path.exists()


def test_an_error_that_is_not_about_the_process_is_not_swallowed(run, table):
    an_orphan(table)
    table.refuses["terminate"] = KeyError("a fault of the program")
    path = marked(run)
    with pytest.raises(KeyError):
        orphans.reap([path])


# --- several records ---------------------------------------------------------------------------

def test_each_record_is_judged_on_its_own_and_reported_in_the_order_given(run, table):
    an_orphan(table)
    for pid in (4200, 4300, 4400):
        table.order[pid] = 900.0
        table.marker[pid] = SERVER_MARK
    table.marker[4300] = NoMarker.UNKNOWN
    table.marker[BRIDGE + 1] = BRIDGE_MARK
    paths = [
        marked(run, "d", pid=4400),
        marked(run, "a", pid=4300),
        marked(run, "c", pid=4200, bridge_pid=BRIDGE + 1),
        marked(run, "b"),
        marked(run, "e", pid=4500),
    ]
    assert orphans.reap(paths) == {"ok": True, "reaped": [4400, SERVER], "skipped": [4300]}
    assert [path.exists() for path in paths] == [False, True, True, False, False]
    assert table.stopped() == [4400, SERVER]


def test_no_records_no_work(table):
    assert orphans.reap([]) == NOTHING
    assert not table.asked


# --- what the log says -------------------------------------------------------------------------

def test_a_server_left_unjudged_is_named_in_the_log_with_the_reason(run, table, caplog):
    an_orphan(table)
    table.marker[BRIDGE] = NoMarker.UNKNOWN
    with caplog.at_level(logging.INFO, logger=orphans.__name__):
        orphans.reap([marked(run)])
    assert [record.getMessage() for record in caplog.records] == [
        f"MCP server pid {SERVER} is left alone: whose it is cannot be told"]
    assert caplog.records[0].levelno == logging.INFO


def test_a_reused_number_is_named_in_the_log(run, table, caplog):
    an_orphan(table)
    table.marker[SERVER] = "tick:other"
    with caplog.at_level(logging.INFO, logger=orphans.__name__):
        orphans.reap([marked(run)])
    assert [record.getMessage() for record in caplog.records] == [
        f"MCP server pid {SERVER} is left alone: another process has the number"]


def test_the_log_names_a_server_once_for_each_reason_however_many_passes_are_made(run, table, caplog):
    an_orphan(table)
    table.marker[BRIDGE] = NoMarker.UNKNOWN
    table.order[4200] = 900.0
    table.marker[4200] = NoMarker.UNKNOWN
    paths = [marked(run), marked(run, "other", pid=4200, bridge_pid=BRIDGE + 1)]
    with caplog.at_level(logging.INFO, logger=orphans.__name__):
        assert orphans.reap(paths) == {"ok": True, "reaped": [], "skipped": [SERVER, 4200]}
        assert orphans.reap(paths) == {"ok": True, "reaped": [], "skipped": [SERVER, 4200]}
        assert len(caplog.records) == 2
        table.marker[BRIDGE] = "tick:gone"
        table.marker[SERVER] = "tick:other"
        assert orphans.reap(paths) == {"ok": True, "reaped": [], "skipped": [SERVER, 4200]}
    assert [record.getMessage() for record in caplog.records] == [
        f"MCP server pid {SERVER} is left alone: whose it is cannot be told",
        "MCP server pid 4200 is left alone: whose it is cannot be told",
        f"MCP server pid {SERVER} is left alone: another process has the number",
    ]


@pytest.mark.parametrize("owned", [True, False])
def test_an_owned_server_and_a_stopped_one_are_not_logged(run, table, caplog, owned):
    an_orphan(table)
    if owned:
        table.marker[BRIDGE] = BRIDGE_MARK
    with caplog.at_level(logging.DEBUG, logger=orphans.__name__):
        orphans.reap([marked(run)])
    assert not caplog.records


# --- what a record says ------------------------------------------------------------------------

def test_a_record_names_the_start_of_the_server_and_of_this_bridge(monkeypatch):
    monkeypatch.setattr(orphans, "_start_marker", lambda pid: f"tick:{BOOT}:{pid}")
    monkeypatch.setattr(orphans, "_own_start_marker", lambda: BRIDGE_MARK)
    assert orphans.identity_fields(900) == {"process_start": SERVER_MARK, "owner_start": BRIDGE_MARK}


@pytest.mark.parametrize("missing", [NoMarker.UNKNOWN, NoMarker.GONE])
def test_a_server_without_a_marker_is_recorded_without_one(monkeypatch, missing):
    monkeypatch.setattr(orphans, "_start_marker", lambda pid: missing)
    monkeypatch.setattr(orphans, "_own_start_marker", lambda: BRIDGE_MARK)
    assert orphans.identity_fields(900) == {"owner_start": BRIDGE_MARK}


def test_a_bridge_without_a_marker_is_recorded_without_one(monkeypatch):
    monkeypatch.setattr(orphans, "_start_marker", lambda pid: SERVER_MARK)
    monkeypatch.setattr(orphans, "_own_start_marker", lambda: None)
    assert orphans.identity_fields(900) == {"process_start": SERVER_MARK}


# --- real processes, through the manager -------------------------------------------------------

class _Client:
    command = sys.executable

    def __init__(self, proc):
        """Hold the process the way the client of a server does."""
        self.proc = proc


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


def test_a_real_server_of_an_earlier_bridge_with_this_number_is_stopped(tmp_path, server):
    manager = _manager(tmp_path)
    path, record = _recorded(manager, server)
    # The marker of another process under the number of this one: the bridge that wrote it is gone.
    record["owner_start"] = record["process_start"]
    path.write_text(json.dumps(record), encoding="utf-8")
    assert manager.reap_orphans() == {"ok": True, "reaped": [server.pid], "skipped": []}
    assert not path.exists()
    assert server.wait(timeout=30) is not None


def test_a_real_number_that_another_process_took_is_left(tmp_path, server):
    manager = _manager(tmp_path)
    path, record = _recorded(manager, server)
    # The record is of an earlier server under this number, written by a bridge that is gone.
    record["process_start"], record["owner_start"] = record["owner_start"], record["process_start"]
    path.write_text(json.dumps(record), encoding="utf-8")
    assert manager.reap_orphans() == {"ok": True, "reaped": [], "skipped": [server.pid]}
    assert not path.exists()
    assert server.poll() is None


def test_a_real_unmarked_orphan_is_stopped(tmp_path, server):
    manager = _manager(tmp_path)
    path, record = _recorded(manager, server)
    ended = _ended_process_number()
    old = {key: record[key] for key in ("name", "pid", "started", "command")}
    path.write_text(json.dumps({**old, "bridge_pid": ended}), encoding="utf-8")
    assert manager.reap_orphans() == {"ok": True, "reaped": [server.pid], "skipped": []}
    assert server.wait(timeout=30) is not None


def test_a_real_unmarked_server_recorded_a_week_ago_is_left(tmp_path, server):
    manager = _manager(tmp_path)
    path, record = _recorded(manager, server)
    old = {"name": "files", "pid": server.pid, "bridge_pid": _ended_process_number(),
           "started": record["started"] - 7 * DAY}
    path.write_text(json.dumps(old), encoding="utf-8")
    assert manager.reap_orphans() == {"ok": True, "reaped": [], "skipped": [server.pid]}
    assert not path.exists()
    assert server.poll() is None


def _ended_process_number():
    argv = [sys.executable, "-c", "pass"]
    # nosemgrep: dangerous-subprocess-use-audit -- argv is this interpreter and a script written in the test
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL) as child:  # nosec B603 -- argv is built in this test
        child.wait(timeout=30)
    return child.pid
