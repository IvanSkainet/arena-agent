"""#753: a request posted to the SSE transport of the standalone MCP server is answered on the stream."""
# `/messages` ran the request, kept the answer in a variable and answered 202;
# the stream wrote keepalives. No socket is opened here: the handler is built
# without a connection and writes into a list.
from __future__ import annotations

import io
import json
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


def pumping(stream: tsse.ThreadStream, sink: Sink) -> tuple[threading.Thread, list[str]]:
    """The pump in a thread, so that one that never ends fails the test; and how it ended."""
    ended: list[str] = []

    def run() -> None:
        try:
            tsse.pump(stream, sink.write, 0.01)
        except BrokenPipeError:
            ended.append("the reader went away")
    pump = threading.Thread(target=run, daemon=True)
    pump.start()
    return pump, ended


def pumped(stream: tsse.ThreadStream, sink: Sink) -> None:
    """The pump until its reader goes away."""
    pump, ended = pumping(stream, sink)
    pump.join(5)
    assert ended == ["the reader went away"]


def test_an_answer_is_one_message_event_and_frees_its_place() -> None:
    stream = tsse.ThreadStream()
    assert stream.reserve()
    assert stream.reserve()
    stream.queue.put(answer(1))
    stream.queue.put(answer(2))
    sink = Sink(ends_after=2)
    pumped(stream, sink)
    assert sink.wrote == [frame(answer(1)), frame(answer(2))]
    assert (stream.owed, stream.open) == (0, False)


def test_a_quiet_stream_gets_a_keepalive_and_the_answer_after_it() -> None:
    stream = tsse.ThreadStream()
    stream.reserve()
    sink = Sink(ends_after=10_000)
    pump, ended = pumping(stream, sink)
    assert sink.until(1)[0] == b": keepalive\n\n"
    stream.queue.put(answer(7))
    # How many keepalives pass before the answer is the timer's business, not the test's.
    with sink.grew:
        assert sink.grew.wait_for(lambda: frame(answer(7)) in sink.wrote, timeout=5), sink.wrote
    sink.ends_after = 0
    pump.join(5)
    assert ended == ["the reader went away"]
    assert set(sink.wrote) == {b": keepalive\n\n", frame(answer(7))}
    assert sink.wrote.count(frame(answer(7))) == 1
    assert stream.owed == 0


def test_answers_a_closed_stream_still_held_are_named() -> None:
    stream = tsse.ThreadStream()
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


def test_a_notification_puts_nothing_on_the_stream_and_frees_its_place() -> None:
    stream = tsse.ThreadStream()
    assert on_stream(stream, lambda msg: None, {"method": "notifications/initialized"}) == []
    assert stream.queue.empty()
    assert stream.owed == 0


def test_an_answer_that_is_ready_after_the_stream_closed_is_logged_with_its_id() -> None:
    stream = tsse.ThreadStream()
    assert stream.reserve()
    stream.open = False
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
    before = len(sink.wrote)
    for rid, method in ((1, "initialize"), (2, "tools/call")):
        assert server.post(session, {"jsonrpc": "2.0", "id": rid, "method": method}) == (202, None)
        sink.until(before + rid)
    assert frames(sink) == [frame(answer(1, "initialize")), frame(answer(2, "tools/call"))]
    assert server.ran == ["initialize", "tools/call"]
    # The reader goes away with one answer on the queue: the session ends and the answer is named.
    sink.ends_after = 0
    SESSIONS[session]["sse"].queue.put(answer(3))
    stream.join(5)
    assert not stream.is_alive()
    assert SESSIONS == {}
    assert "1 answers unsent" in capsys.readouterr().err


def test_the_post_is_answered_before_the_tool_has_finished(server: Server) -> None:
    sink = Sink(ends_after=10)
    _, session = server.open_stream(sink)
    before = len(sink.wrote)
    server.gate.clear()
    assert server.post(session, {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}) == (202, None)
    assert server.ran == []
    assert len(sink.wrote) == before
    server.gate.set()
    assert sink.until(before + 1)[-1] == frame(answer(1, "tools/call"))


@pytest.mark.parametrize(("session", "body", "told"), [
    ("no-such-session", {"jsonrpc": "2.0", "id": 5, "method": "tools/call"}, (404, -32001, 5)),
    ("", {"jsonrpc": "2.0", "id": 5, "method": "tools/call"}, (404, -32001, 5)),
    ("made-by-initialize", {"jsonrpc": "2.0", "id": 5, "method": "tools/call"}, (404, -32001, 5)),
    ("no-such-session", b"{not json", (400, -32700, None)),
])
def test_a_post_that_has_no_stream_to_answer_on_is_refused_and_nothing_runs(server: Server, session: str, body: Any, told: tuple) -> None:
    SESSIONS["made-by-initialize"] = {"created": 0, "queue": []}
    status, refused = server.post(session, body)
    assert told == (status, refused["error"]["code"], refused.get("id"))
    assert server.ran == []


def test_a_stream_that_owes_its_backlog_refuses_the_next_request(server: Server) -> None:
    stream = tsse.ThreadStream()
    stream.owed = BACKLOG
    SESSIONS["full"] = {"created": 0, "sse": stream}
    status, refused = server.post("full", {"jsonrpc": "2.0", "id": 8, "method": "tools/call"})
    assert (status, refused["error"]["code"], refused["id"]) == (503, -32000, 8)
    assert server.ran == []
    assert stream.owed == BACKLOG


def test_an_answer_goes_on_the_stream_of_the_session_it_was_posted_for(server: Server) -> None:
    first, second = Sink(ends_after=10), Sink(ends_after=10)
    sessions = [server.open_stream(first)[1], server.open_stream(second)[1]]
    assert sessions[0] != sessions[1]
    assert server.post(sessions[1], {"jsonrpc": "2.0", "id": 1, "method": "ping"}) == (202, None)
    second.until(2)
    assert server.post(sessions[0], {"jsonrpc": "2.0", "id": 2, "method": "ping"}) == (202, None)
    first.until(2)
    assert (frames(first), frames(second)) == ([frame(answer(2, "ping"))], [frame(answer(1, "ping"))])
