"""#753: a request posted to the SSE transport of the standalone MCP server is answered on the stream."""
# `/messages` ran the request, kept the answer in a variable and answered 202;
# the stream wrote keepalives. No socket is opened here: the handler is built
# without a connection and writes into a list. No timer runs in the pump tests:
# the queue of the stream says at once that an interval passed with no answer.
from __future__ import annotations

import io
import json
import queue
import threading
from typing import Any
from unittest import mock

import pytest

from arena.mcp import standalone_http, standalone_sse as tsse
from arena.mcp.sse_transport import BACKLOG, frame
from arena.mcp.standalone_common import SESSIONS


class Sink:
    """What a stream wrote; the write after `ends_after` fails, as a closed connection does."""

    def __init__(self, ends_after: int) -> None:
        """Start empty."""
        self.wrote: list[bytes] = []
        self.ends_after = ends_after
        self.grew = threading.Condition()

    def write(self, data: bytes) -> None:
        """Keep the bytes, or fail."""
        with self.grew:
            if len(self.wrote) >= self.ends_after:
                raise BrokenPipeError("the reader went away")
            self.wrote.append(data)
            self.grew.notify_all()

    def flush(self) -> None:
        """Nothing is buffered here; `Wire` buffers."""

    def until(self, count: int) -> list[bytes]:
        """What was written, once it is that much."""
        with self.grew:
            assert self.grew.wait_for(lambda: len(self.wrote) >= count, timeout=5), self.wrote
            return list(self.wrote)

    def has(self, piece: bytes) -> None:
        """Wait for that piece, however many others are written around it."""
        with self.grew:
            assert self.grew.wait_for(lambda: piece in self.wrote, timeout=5), self.wrote


class Wire:
    """The `wfile` of a connection: what is written reaches the sink when it is flushed, as with a socket file."""

    def __init__(self, sink: Sink) -> None:
        """Start with nothing held."""
        self.sink = sink
        self.held = b""

    def write(self, data: bytes) -> None:
        """Hold the bytes."""
        self.held += data

    def flush(self) -> None:
        """Send what is held, as one piece."""
        data, self.held = self.held, b""
        if data:
            self.sink.write(data)


def answer(rid: Any, text: str = "ok") -> dict[str, Any]:
    """A JSON-RPC result."""
    return {"jsonrpc": "2.0", "id": rid, "result": {"text": text}}


# An id is the caller's text, and a caller can put a credential in it.
WORD = "ABCDEFGH" * 3
MARKED_ID = "Bearer " + WORD


class Hasty(queue.Queue):
    """The queue of a stream whose keepalive interval passes at once when no answer is ready."""

    def __init__(self) -> None:
        """Start empty."""
        super().__init__()
        self.asked: list[Any] = []

    def get(self, block: bool = True, timeout: float | None = None) -> Any:
        """The next answer, or `queue.Empty` now instead of after `timeout`."""
        self.asked.append((block, timeout))
        return super().get(block=False)


def hasty() -> tsse.ThreadStream:
    """A stream that does not wait on a real timer."""
    stream = tsse.ThreadStream()
    stream.queue = Hasty()
    return stream


def pumped(stream: tsse.ThreadStream, sink: Sink, keepalive_s: float = 0.01) -> None:
    """The pump until its reader goes away, in a thread so that one that never ends fails the test."""
    ended: list[str] = []

    def run() -> None:
        try:
            tsse.pump(stream, sink.write, keepalive_s)
        except BrokenPipeError:
            ended.append("the reader went away")
    pump = threading.Thread(target=run, daemon=True)
    pump.start()
    pump.join(5)
    assert ended == ["the reader went away"]


def test_an_answer_is_one_message_event_and_frees_its_place() -> None:
    stream = hasty()
    assert stream.reserve()
    assert stream.reserve()
    stream.queue.put(answer(1))
    stream.queue.put(answer(2))
    sink = Sink(ends_after=2)
    pumped(stream, sink)
    assert sink.wrote == [frame(answer(1)), frame(answer(2))]
    assert (stream.owed, stream.open) == (0, False)


class Told(Sink):
    """A sink that puts an answer on the stream once the stream has written two keepalives."""

    def __init__(self, stream: tsse.ThreadStream) -> None:
        """Start empty; the reader leaves after four pieces."""
        super().__init__(ends_after=4)
        self.stream = stream

    def write(self, data: bytes) -> None:
        """Keep the bytes, and answer after the second of them."""
        super().write(data)
        if len(self.wrote) == 2:
            self.stream.queue.put(answer(7))


def test_a_quiet_stream_gets_keepalives_and_the_answer_after_them() -> None:
    stream = hasty()
    stream.reserve()
    sink = Told(stream)
    pumped(stream, sink, 12.5)
    assert sink.wrote == [b": keepalive\n\n", b": keepalive\n\n", frame(answer(7)), b": keepalive\n\n"]
    # The pump waits for an answer for the interval it was given, every time.
    assert set(stream.queue.asked) == {(True, 12.5)}
    assert stream.owed == 0


def test_the_interval_of_a_stream_is_the_bridges_unless_it_is_given_another() -> None:
    stream = hasty()
    with pytest.raises(BrokenPipeError):
        tsse.pump(stream, Sink(ends_after=0).write)
    assert stream.queue.asked == [(True, 15.0)]


def test_an_answer_that_is_not_json_is_written_as_an_error_and_the_stream_goes_on() -> None:
    stream = hasty()
    stream.owed = 2
    stream.queue.put({"jsonrpc": "2.0", "id": 5, "result": object()})
    stream.queue.put(answer(6))
    sink = Sink(ends_after=2)
    pumped(stream, sink)
    told = json.loads(sink.wrote[0].decode().partition("data: ")[2])
    assert (told["id"], told["error"]["code"]) == (5, -32603)
    assert sink.wrote[1] == frame(answer(6))
    assert stream.owed == 0


def test_answers_a_closed_stream_still_held_are_named() -> None:
    stream = hasty()
    for rid in (1, 2, 3):
        stream.reserve()
        stream.queue.put(answer(rid))
    pumped(stream, Sink(ends_after=1))
    assert sorted(tsse.undelivered(stream)) == [2, 3]
    assert tsse.undelivered(stream) == []


def test_the_backlog_is_the_bridges_and_a_written_answer_frees_one_place() -> None:
    stream = tsse.ThreadStream()
    assert [stream.reserve() for _ in range(BACKLOG + 1)] == [True] * BACKLOG + [False]
    assert stream.owed == BACKLOG
    stream.release()
    assert stream.reserve()
    assert not stream.reserve()


def on_stream(stream: tsse.ThreadStream, rpc: Any, msg: dict[str, Any]) -> list[str]:
    """One accepted request, run in its thread; what it logged."""
    logged: list[str] = []
    assert stream.reserve()
    tsse.run_apart(stream, rpc, msg, logged.append).join(5)
    return logged


def test_the_answer_of_a_request_goes_on_the_queue_and_keeps_its_place_until_written() -> None:
    stream = tsse.ThreadStream()
    assert on_stream(stream, lambda msg: answer(msg["id"], msg["method"]), {"id": 4, "method": "tools/list"}) == []
    assert stream.owed == 1
    assert stream.queue.get_nowait() == answer(4, "tools/list")


def test_a_request_that_raises_is_answered_with_the_error_on_the_stream() -> None:
    stream = tsse.ThreadStream()

    on_stream(stream, mock.Mock(side_effect=LookupError("no such thing")), {"id": "a", "method": "tools/call"})
    assert stream.queue.get_nowait() == {"jsonrpc": "2.0", "id": "a", "error": {"code": -32603, "message": "LookupError: no such thing"}}


@pytest.mark.parametrize("msg", [
    {"method": "notifications/initialized"},
    # The RPC layer returns nothing for this method with an id as well, and "nothing" is not a frame to write.
    {"id": 5, "method": "notifications/initialized"},
])
def test_a_message_the_rpc_layer_has_no_answer_for_puts_nothing_on_the_stream_and_frees_its_place(msg: dict[str, Any]) -> None:
    stream = tsse.ThreadStream()
    assert on_stream(stream, lambda msg: None, msg) == []
    assert stream.queue.empty()
    assert stream.owed == 0


def test_a_notification_is_not_answered_whatever_the_rpc_layer_returned_for_it() -> None:
    stream = tsse.ThreadStream()
    refused = {"jsonrpc": "2.0", "id": None, "error": {"code": -32601, "message": "Method not found: x"}}
    assert on_stream(stream, lambda msg: refused, {"jsonrpc": "2.0", "method": "x"}) == []
    assert (stream.queue.empty(), stream.owed) == (True, 0)


def test_a_closed_stream_takes_no_request_and_no_answer() -> None:
    stream = tsse.ThreadStream()
    stream.close()
    assert stream.open is False
    assert (stream.reserve(), stream.owed) == (False, 0)
    assert (stream.publish(answer(1)), stream.queue.empty()) == (False, True)


class Watched(tsse.ThreadStream):
    """A stream that notes whether its lock was held each time `open` was asked or changed, and at each `put`."""

    seen: list[tuple[str, bool]]

    @property
    def open(self) -> bool:
        """Whether a reader is there."""
        self.seen.append(("asked", self._lock.locked()))
        return self._open

    @open.setter
    def open(self, value: bool) -> None:
        # The first assignment is the constructor's, before there is a lock or anyone to race with.
        if hasattr(self, "_lock"):
            self.seen.append(("changed", self._lock.locked()))
        self._open = value


def watched() -> Watched:
    """A watched stream whose queue notes the lock too."""
    stream = Watched.__new__(Watched)
    stream.seen = []
    stream.__init__()
    put = stream.queue.put
    stream.queue.put = lambda item: (stream.seen.append(("put", stream._lock.locked())), put(item))[1]  # type: ignore[method-assign]
    return stream


def test_whether_the_stream_is_open_is_asked_in_one_step_with_what_depends_on_it() -> None:
    # A POST and a worker run in other threads than the pump that closes the stream. Asked apart from the
    # reservation, or from the `put`, the answer can be out of date by the time it is used.
    stream = watched()
    assert stream.reserve()
    assert stream.publish(answer(1))
    stream.close()
    assert stream.seen == [("asked", True), ("asked", True), ("put", True), ("changed", True)]


def test_an_answer_that_is_ready_after_the_stream_closed_is_logged_with_its_id() -> None:
    stream = tsse.ThreadStream()
    assert stream.reserve()
    stream.close()
    logged: list[str] = []
    tsse.answer_on_stream(stream, lambda msg: answer(msg["id"]), {"id": 31, "method": "tools/call"}, logged.append)
    assert stream.queue.empty()
    assert stream.owed == 0
    assert "31" in logged[0]
    assert "tools/call" in logged[0]
    assert "not delivered" in logged[0]


class Server:
    """The standalone handler without a connection, over an RPC layer that records what it ran."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Put the recording RPC layer in."""
        self.ran: list[str] = []
        self.streams: list[tuple[threading.Thread, Sink, tsse.ThreadStream]] = []
        self.raised: list[Exception] = []
        self.gate = threading.Event()
        self.gate.set()
        monkeypatch.setattr(standalone_http, "handle_rpc", self.rpc)
        # Every request that was handed on to run: a request that was refused must not be among them.
        self.started = mock.Mock(wraps=tsse.run_apart)
        monkeypatch.setattr(standalone_http, "run_apart", self.started)
        monkeypatch.setattr(standalone_http.H, "log_message", lambda *a, **k: None)
        SESSIONS.clear()

    def rpc(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Answer with the method, once the gate is open."""
        self.gate.wait(5)
        self.ran.append(msg.get("method", ""))
        return answer(msg["id"], msg["method"]) if "id" in msg else None

    @staticmethod
    def handler(path: str, wfile: Any, body: bytes = b"") -> standalone_http.H:
        """A handler for one request, with no socket under it."""
        made = standalone_http.H.__new__(standalone_http.H)
        made.path, made.wfile, made.rfile = path, wfile, io.BytesIO(body)
        made.headers = {"Content-Length": str(len(body))}
        made.client_address, made.request_version = ("127.0.0.1", 0), "HTTP/1.1"
        made.requestline, made.command = f"X {path} HTTP/1.1", "X"
        return made

    def post(self, session: str, body: Any) -> tuple[int, Any]:
        """One POST to /messages: the status and the JSON body, if there is one."""
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        out = io.BytesIO()
        self.handler(f"/messages?session_id={session}", out, raw).do_POST()
        head, _, rest = out.getvalue().partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(rest) if rest else None

    def serve_stream(self, sink: Sink) -> None:
        """`GET /sse` to its end; what it raised is kept."""
        try:
            self.handler("/sse", Wire(sink)).do_GET()
        # Kept, whatever it is: `close` asserts there was none.
        except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
            self.raised.append(exc)

    def open_stream(self, sink: Sink) -> tuple[threading.Thread, str]:
        """`GET /sse` writing into the sink, in its own thread; the session it named."""
        stream = threading.Thread(target=self.serve_stream, args=(sink,), daemon=True)
        stream.start()
        # The headers and the endpoint event leave together, at the first flush.
        named = sink.until(1)[0].decode().partition("\r\n\r\n")[2]
        head, _, session = named.partition("event: endpoint\ndata: /messages?session_id=")
        assert not head, named
        assert session.endswith("\n\n"), named
        self.streams.append((stream, sink, SESSIONS[session.strip()]["sse"]))
        return stream, session.strip()

    def close(self) -> None:
        """End every stream that is still open, so no thread outlives the test."""
        self.gate.set()
        for thread, sink, stream in self.streams:
            sink.ends_after = 0
            stream.queue.put({})
            thread.join(5)
            assert not thread.is_alive()
        SESSIONS.clear()
        assert self.raised == []


@pytest.fixture(name="server")
def _server(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A server, and its sessions cleared after."""
    made = Server(monkeypatch)
    yield made
    made.close()


def frames(sink: Sink) -> list[bytes]:
    """The `event: message` pieces the stream wrote."""
    return [piece for piece in sink.wrote if piece.startswith(b"event: message")]


def test_requests_posted_to_the_path_the_stream_names_are_answered_on_the_stream(server: Server, capsys: pytest.CaptureFixture) -> None:
    sink = Sink(ends_after=10)
    stream, session = server.open_stream(sink)
    for rid, method in ((1, "initialize"), (2, "tools/call")):
        assert server.post(session, {"jsonrpc": "2.0", "id": rid, "method": method}) == (202, None)
        sink.has(frame(answer(rid, method)))
    assert frames(sink) == [frame(answer(1, "initialize")), frame(answer(2, "tools/call"))]
    assert server.ran == ["initialize", "tools/call"]
    # The reader goes away with one answer on the queue: the session ends and the answer is named.
    sink.ends_after = 0
    SESSIONS[session]["sse"].queue.put(answer(3))
    stream.join(5)
    assert not stream.is_alive()
    assert SESSIONS == {}
    logged = capsys.readouterr().err
    assert "1 answers unsent" in logged
    assert "request ids [3]\n" in logged


def test_the_ids_of_unsent_answers_are_logged_without_a_credential_a_client_put_in_one(server: Server, capsys: pytest.CaptureFixture) -> None:
    sink = Sink(ends_after=10)
    stream, session = server.open_stream(sink)
    sink.ends_after = 0
    SESSIONS[session]["sse"].queue.put(answer(MARKED_ID))
    stream.join(5)
    assert not stream.is_alive()
    logged = capsys.readouterr().err
    assert "1 answers unsent" in logged
    assert WORD not in logged
    assert "request ids ['<redacted:bearer>']\n" in logged


def test_the_post_is_answered_before_the_tool_has_finished(server: Server) -> None:
    sink = Sink(ends_after=10)
    _, session = server.open_stream(sink)
    before = len(sink.wrote)
    server.gate.clear()
    assert server.post(session, {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}) == (202, None)
    assert server.ran == []
    assert len(sink.wrote) == before
    server.gate.set()
    sink.has(frame(answer(1, "tools/call")))
    assert len(sink.wrote) == before + 1


@pytest.mark.parametrize(("session", "body", "told"), [
    ("no-such-session", {"jsonrpc": "2.0", "id": 5, "method": "tools/call"}, (404, -32001, 5)),
    ("", {"jsonrpc": "2.0", "id": 5, "method": "tools/call"}, (404, -32001, 5)),
    ("made-by-initialize", {"jsonrpc": "2.0", "id": 5, "method": "tools/call"}, (404, -32001, 5)),
    ("no-such-session", b"{not json", (400, -32700, None)),
])
def test_a_post_that_has_no_stream_to_answer_on_is_refused_and_nothing_runs(server: Server, session: str, body: Any, told: tuple) -> None:
    SESSIONS["made-by-initialize"] = {"created": 0, "queue": []}
    status, refused = server.post(session, body)
    assert told == (status, refused["error"]["code"], refused["id"])
    assert (server.ran, server.started.call_count) == ([], 0)


def test_a_stream_that_owes_its_backlog_refuses_the_next_request(server: Server) -> None:
    stream = tsse.ThreadStream()
    stream.owed = BACKLOG
    SESSIONS["full"] = {"created": 0, "sse": stream}
    status, refused = server.post("full", {"jsonrpc": "2.0", "id": 8, "method": "tools/call"})
    assert (status, refused["error"]["code"], refused["id"]) == (503, -32000, 8)
    assert (server.ran, server.started.call_count) == ([], 0)
    assert stream.owed == BACKLOG


def test_an_answer_goes_on_the_stream_of_the_session_it_was_posted_for(server: Server) -> None:
    first, second = Sink(ends_after=10), Sink(ends_after=10)
    sessions = [server.open_stream(first)[1], server.open_stream(second)[1]]
    assert sessions[0] != sessions[1]
    assert server.post(sessions[1], {"jsonrpc": "2.0", "id": 1, "method": "ping"}) == (202, None)
    second.has(frame(answer(1, "ping")))
    assert server.post(sessions[0], {"jsonrpc": "2.0", "id": 2, "method": "ping"}) == (202, None)
    first.has(frame(answer(2, "ping")))
    assert (frames(first), frames(second)) == ([frame(answer(2, "ping"))], [frame(answer(1, "ping"))])


def test_a_post_to_a_stream_that_has_closed_is_refused_and_nothing_runs(server: Server) -> None:
    stream = tsse.ThreadStream()
    stream.close()
    SESSIONS["closed"] = {"created": 0, "sse": stream}
    status, refused = server.post("closed", {"jsonrpc": "2.0", "id": 4, "method": "tools/call"})
    assert (status, refused["error"]["code"], refused["id"]) == (404, -32001, 4)
    assert (server.ran, server.started.call_count, stream.owed) == ([], 0, 0)


def test_a_post_whose_id_is_not_a_json_rpc_id_is_refused_and_nothing_runs(server: Server) -> None:
    stream = tsse.ThreadStream()
    SESSIONS["open"] = {"created": 0, "sse": stream}
    status, refused = server.post("open", {"jsonrpc": "2.0", "id": {"a": 1}, "method": "tools/call"})
    assert (status, refused["error"]["code"], refused["id"]) == (400, -32600, None)
    assert (server.ran, server.started.call_count, stream.owed) == ([], 0, 0)


def test_a_refusal_is_sent_when_the_id_it_sends_back_is_half_a_surrogate_pair(server: Server) -> None:
    status, refused = server.post("no-such-session", b'{"jsonrpc":"2.0","id":"\\ud800","method":"tools/call"}')
    assert (status, refused["error"]["code"], refused["id"]) == (404, -32001, "\ud800")


def test_text_that_is_utf8_is_still_sent_as_utf8(server: Server) -> None:
    out = io.BytesIO()
    server.handler("/x", out)._json({"text": "привет"})
    assert out.getvalue().endswith('{"text": "привет"}'.encode())


def test_a_request_no_thread_could_be_started_for_is_refused_and_gives_its_place_back(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    stream = tsse.ThreadStream()
    SESSIONS["open"] = {"created": 0, "sse": stream}
    monkeypatch.setattr(threading.Thread, "start", mock.Mock(side_effect=RuntimeError("can't start new thread")))
    status, refused = server.post("open", {"jsonrpc": "2.0", "id": 9, "method": "tools/call"})
    assert (status, refused["error"]["code"], refused["id"]) == (503, -32000, 9)
    assert refused["error"]["message"] == "the server could not start a thread for this request: send it again"
    assert (server.ran, stream.owed) == ([], 0)


def test_a_request_runs_in_a_daemon_thread_that_a_thread_dump_names() -> None:
    stream = tsse.ThreadStream()
    assert stream.reserve()
    worker = tsse.run_apart(stream, lambda msg: answer(msg["id"]), {"id": 1, "method": "ping"}, mock.Mock())
    assert worker is not None
    worker.join(5)
    # A daemon: a tool that never returns must not keep the server from exiting.
    assert (worker.daemon, worker.name) == (True, "mcp-sse-request")
    assert stream.queue.get_nowait() == answer(1)


def test_a_get_of_a_path_the_server_does_not_have_is_404(server: Server) -> None:
    out = io.BytesIO()
    server.handler("/no-such-path", out).do_GET()
    assert out.getvalue().split()[1] == b"404"


def test_a_stream_is_kept_under_its_session_with_the_time_it_was_made(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(standalone_http, "now_ms", lambda: 1234)
    _, session = server.open_stream(Sink(ends_after=10))
    assert list(SESSIONS) == [session]
    assert (set(SESSIONS[session]), SESSIONS[session]["created"]) == ({"created", "sse"}, 1234)


class Shut:
    """The `wfile` of a connection whose reader has left: every write fails."""

    def write(self, data: bytes) -> None:
        """Fail, as a closed socket does."""
        raise BrokenPipeError(f"the reader went away before {len(data)} bytes")

    def flush(self) -> None:
        """Nothing was taken, so nothing is sent."""


def streams_made(monkeypatch: pytest.MonkeyPatch) -> list[tsse.ThreadStream]:
    """Every stream the handler makes from now on."""
    made: list[tsse.ThreadStream] = []

    def make() -> tsse.ThreadStream:
        made.append(tsse.ThreadStream())
        return made[-1]
    monkeypatch.setattr(standalone_http, "ThreadStream", make)
    return made


@pytest.mark.parametrize("wfile", [Shut(), Wire(Sink(ends_after=0))], ids=["the headers", "the first event"])
def test_a_stream_whose_reader_left_before_it_was_set_up_leaves_no_session(server: Server, monkeypatch: pytest.MonkeyPatch, wfile: Any) -> None:
    made = streams_made(monkeypatch)
    server.handler("/sse", wfile).do_GET()
    assert SESSIONS == {}
    assert [stream.open for stream in made] == [False]
