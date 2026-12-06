"""#753: a request posted to the SSE transport of the bridge is answered on the stream."""
# It was run and the answer was dropped: `GET /sse` wrote `event: endpoint` and
# keepalives, `POST /messages` answered 202 and kept nothing. No socket is opened
# here: the stream writes into a list, and the handlers get mocked requests.
# No timer runs either: the keepalive interval passes when a test says so, and a
# test that waits for the stream waits to be told of the write.
from __future__ import annotations

import asyncio
import gc
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from arena.app_keys import APP_MCP_SESSIONS
from arena.handler_context import McpHandlerContext
from arena.mcp import sse_handlers, sse_transport as sse
from arena.mcp.handlers import make_mcp_handlers

ENDS = ConnectionResetError("the reader went away")


class Sink:
    """What a stream wrote; the write after `ends_after` fails, as a closed connection does."""

    def __init__(self, ends_after: int) -> None:
        """Start empty."""
        self.wrote: list[bytes] = []
        self.ends_after = ends_after
        self.grew: asyncio.Event | None = None

    async def write(self, data: bytes) -> None:
        """Keep the bytes, or fail."""
        if len(self.wrote) >= self.ends_after:
            raise ENDS
        self.wrote.append(data)
        if self.grew:
            self.grew.set()

    async def until(self, seen: Any) -> None:
        """Wait to be told of writes until `seen(wrote)` holds. Bounded, so a stream that never writes fails the test."""
        while not seen(self.wrote):
            self.grew = asyncio.Event()
            try:
                await asyncio.wait_for(self.grew.wait(), 5)
            except asyncio.TimeoutError:
                raise AssertionError(f"the stream wrote {self.wrote!r}") from None


def pieces(count: int) -> Any:
    """The stream has written that many pieces."""
    return lambda wrote: len(wrote) >= count


def piece(data: bytes) -> Any:
    """The stream has written this piece."""
    return lambda wrote: data in wrote


class Clock:
    """`asyncio.wait` for the pump with the timer in the test's hands."""
    # Each of the first `quiet` waits that finds no answer ready ends as a keepalive
    # interval that passed. After them a wait lasts until an answer comes.

    def __init__(self, quiet: int) -> None:
        """Start with that many intervals to pass."""
        self.quiet = quiet
        self.asked: list[tuple[Any, float]] = []

    def intervals(self) -> list[float]:
        """The interval of each wait, in order."""
        return [timeout for _, timeout in self.asked]

    def getters(self, waits: int) -> int:
        """How many different getters the first `waits` waits were for."""
        return len({id(task) for task, _ in self.asked[:waits]})

    async def wait(self, tasks: set[Any], timeout: float) -> tuple[set[Any], set[Any]]:
        """What `asyncio.wait` would say, without a timer."""
        (task,) = tasks
        self.asked.append((task, timeout))
        # One turn of the loop: a getter that has an answer to take takes it.
        await asyncio.sleep(0)
        if task.done():
            return {task}, set()
        if self.quiet:
            self.quiet -= 1
            return set(), {task}
        return await asyncio.wait(tasks)


async def settled(problems: list[Any]) -> None:
    """After a pump has ended: it left no task running and abandoned none on the way."""
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert [task for task in asyncio.all_tasks() if task is not asyncio.current_task()] == []
    assert problems == []


def watched() -> list[Any]:
    """What the event loop complains of from now on, a task destroyed while pending among it."""
    problems: list[Any] = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: problems.append(context["message"]))
    return problems


def run_pump(stream: sse.SseStream, sink: Sink) -> None:
    """The pump until its reader goes away. Every interval with no answer ready passes at once."""
    async def scenario() -> None:
        problems = watched()
        with pytest.raises(ConnectionResetError):
            # Bounded: a pump that never writes again must fail the test, not hold it.
            await asyncio.wait_for(sse.pump(stream, sink.write, wait=Clock(quiet=10_000).wait), 5)
        await settled(problems)
    asyncio.run(scenario())


def answer(rid: Any, text: str = "ok") -> dict[str, Any]:
    """A JSON-RPC result."""
    return {"jsonrpc": "2.0", "id": rid, "result": {"text": text}}


# An id is the caller's text, and a caller can put a credential in it.
SECRET = "ABCDEFGH" * 3
SECRET_ID = "Bearer " + SECRET


def test_an_answer_is_one_message_event_and_frees_its_place() -> None:
    stream = sse.SseStream()
    assert stream.reserve()
    assert stream.reserve()
    stream.queue.put_nowait(answer(1))
    stream.queue.put_nowait(answer(2))
    sink = Sink(ends_after=2)
    run_pump(stream, sink)
    assert sink.wrote == [sse.frame(answer(1)), sse.frame(answer(2))]
    assert sink.wrote[0] == b'event: message\ndata: {"jsonrpc": "2.0", "id": 1, "result": {"text": "ok"}}\n\n'
    assert stream.owed == 0
    assert stream.open is False


@pytest.mark.parametrize("value", ["two\nlines", "\u043f\u0440\u0438\u0432\u0435\u0442", "\ud800", "a\r\n\r\nb"])
def test_a_frame_is_ascii_and_one_data_line_whatever_the_answer_holds(value: str) -> None:
    data = sse.frame(answer(value, value))
    data.decode("ascii")
    assert data.count(b"\n") == 3
    assert data.endswith(b"\n\n")
    assert b"\r" not in data
    assert json.loads(data.split(b"data: ", 1)[1]) == answer(value, value)


def test_a_quiet_stream_gets_keepalives_and_the_answer_after_them_is_not_lost() -> None:
    stream = sse.SseStream()
    stream.reserve()
    stream.reserve()
    sink = Sink(ends_after=3)
    clock = Clock(quiet=2)

    async def scenario() -> None:
        problems = watched()
        pump = asyncio.ensure_future(sse.pump(stream, sink.write, 12.5, clock.wait))
        await sink.until(pieces(2))
        stream.queue.put_nowait(answer(7))
        await sink.until(pieces(3))
        # The reader is gone by the next answer, which stays on the queue.
        stream.queue.put_nowait(answer(8))
        with pytest.raises(ConnectionResetError):
            await asyncio.wait_for(pump, 5)
        gc.collect()
        await settled(problems)
    asyncio.run(scenario())
    assert sink.wrote == [b": keepalive\n\n", b": keepalive\n\n", sse.frame(answer(7))]
    # The interval is the one the pump was given, every time it waits.
    assert set(clock.intervals()) == {12.5}
    # One getter across the keepalives: a getter cancelled at each interval can take an answer with it.
    assert clock.getters(3) == 1
    assert (stream.owed, sse.undelivered(stream)) == (1, [8])


def test_the_interval_of_a_stream_is_fifteen_seconds_unless_it_is_given_another() -> None:
    stream = sse.SseStream()
    clock = Clock(quiet=1)

    async def scenario() -> None:
        with pytest.raises(ConnectionResetError):
            await asyncio.wait_for(sse.pump(stream, Sink(ends_after=0).write, wait=clock.wait), 5)
    asyncio.run(scenario())
    assert clock.intervals() == [15.0]
    assert sse.KEEPALIVE_S == 15.0


@pytest.mark.parametrize("unwritable", [object(), {1, 2}])
def test_an_answer_that_is_not_json_is_written_as_an_error_and_the_stream_goes_on(unwritable: Any) -> None:
    stream = sse.SseStream()
    stream.owed = 2
    stream.queue.put_nowait({"jsonrpc": "2.0", "id": 5, "result": unwritable})
    stream.queue.put_nowait(answer(6))
    sink = Sink(ends_after=2)
    run_pump(stream, sink)
    told = json.loads(sink.wrote[0].decode().removeprefix("event: message\ndata: "))
    assert (told["id"], told["error"]["code"]) == (5, -32603)
    assert "could not be written as JSON: TypeError" in told["error"]["message"]
    assert sink.wrote[1] == sse.frame(answer(6))
    assert stream.owed == 0


def test_an_answer_that_holds_itself_is_written_as_an_error() -> None:
    inside: dict[str, Any] = {}
    inside["again"] = inside
    told = json.loads(sse.written({"jsonrpc": "2.0", "id": "r", "result": inside}).decode().partition("data: ")[2])
    assert (told["id"], told["error"]["code"]) == ("r", -32603)
    assert "ValueError" in told["error"]["message"]


def test_answers_a_closed_stream_still_held_are_named() -> None:
    stream = sse.SseStream()
    for rid in (1, 2, 3):
        stream.reserve()
        stream.queue.put_nowait(answer(rid))
    run_pump(stream, Sink(ends_after=1))
    # 2 was taken off the queue when the write failed; it is counted, after 3.
    assert sorted(sse.undelivered(stream)) == [2, 3]
    assert sse.undelivered(stream) == []


def test_an_answer_the_getter_had_taken_goes_back_when_the_pump_is_stopped() -> None:
    async def scenario() -> list[Any]:
        stream = sse.SseStream()
        stream.queue.put_nowait(answer(5))
        taken = asyncio.ensure_future(stream.queue.get())
        await asyncio.sleep(0)
        sse._stop_waiting(stream, taken)
        return sse.undelivered(stream)
    assert asyncio.run(scenario()) == [5]


def test_a_getter_still_waiting_is_cancelled_when_the_pump_is_stopped() -> None:
    async def scenario() -> bool:
        stream = sse.SseStream()
        waiting = asyncio.ensure_future(stream.queue.get())
        await asyncio.sleep(0)
        sse._stop_waiting(stream, waiting)
        sse._stop_waiting(stream, None)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return waiting.cancelled() and stream.queue.empty()
    assert asyncio.run(scenario())


def said(log: mock.Mock) -> str:
    """Everything the error log was given."""
    return " ".join(str(call.args[0]) for call in log.call_args_list)


def on_stream(stream: sse.SseStream, rpc: Any, msg: dict[str, Any]) -> mock.Mock:
    """One accepted request, run; the error log it had."""
    log = mock.Mock()
    assert stream.reserve()
    asyncio.run(sse.answer_on_stream(stream, rpc, msg, log))
    return log


def test_the_answer_of_a_request_goes_on_the_queue_and_keeps_its_place_until_written() -> None:
    stream = sse.SseStream()

    async def rpc(msg: dict[str, Any]) -> dict[str, Any]:
        return answer(msg["id"], msg["method"])
    log = on_stream(stream, rpc, {"id": 4, "method": "tools/list"})
    assert sse.undelivered(stream) == [4]
    assert stream.owed == 1
    log.assert_not_called()


def test_a_request_that_raises_is_answered_with_the_error_on_the_stream() -> None:
    stream = sse.SseStream()

    on_stream(stream, mock.AsyncMock(side_effect=LookupError("no such thing")), {"id": "a", "method": "tools/call"})
    assert stream.queue.get_nowait() == {"jsonrpc": "2.0", "id": "a", "error": {"code": -32603, "message": "LookupError: no such thing"}}


@pytest.mark.parametrize("msg", [
    {"method": "notifications/initialized"},
    # The RPC layer returns nothing for this method with an id as well, and "nothing" is not a frame to write.
    {"id": 5, "method": "notifications/initialized"},
])
def test_a_message_the_rpc_layer_has_no_answer_for_puts_nothing_on_the_stream_and_frees_its_place(msg: dict[str, Any]) -> None:
    stream = sse.SseStream()

    log = on_stream(stream, mock.AsyncMock(return_value=None), msg)
    assert stream.queue.empty()
    assert stream.owed == 0
    log.assert_not_called()


def test_an_answer_that_is_ready_after_the_stream_closed_is_logged_with_its_id() -> None:
    stream = sse.SseStream()
    assert stream.reserve()
    stream.open = False
    log = mock.Mock()
    asyncio.run(sse.answer_on_stream(stream, mock.AsyncMock(return_value=answer(31)), {"id": 31, "method": "tools/call"}, log))
    assert stream.queue.empty()
    assert stream.owed == 0
    assert "31" in said(log)
    assert "tools/call" in said(log)
    assert "not delivered" in said(log)


def test_a_notification_is_not_answered_whatever_the_rpc_layer_returned_for_it() -> None:
    stream = sse.SseStream()

    async def rpc(msg: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32601, "message": f"Method not found: {msg['method']}"}}
    assert said(on_stream(stream, rpc, {"jsonrpc": "2.0", "method": "notifications/cancelled"})) == ""
    assert (stream.queue.empty(), stream.owed) == (True, 0)


def test_a_request_whose_id_is_null_is_a_request_and_is_answered() -> None:
    stream = sse.SseStream()

    async def rpc(msg: dict[str, Any]) -> dict[str, Any]:
        return answer(msg["id"])
    on_stream(stream, rpc, {"jsonrpc": "2.0", "id": None, "method": "ping"})
    assert stream.queue.get_nowait() == answer(None)


@pytest.mark.parametrize(("msg", "kept", "gone"), [
    ({"id": "Bearer ABCDEFGHIJKLMNOPQRSTUVWX", "method": "tools/call"}, "<redacted:bearer>", "ABCDEFGHIJKLMNOP"),
    ({"id": 1, "method": "tools/call\nforged line"}, "tools/call\\nforged line", "\n"),
    ({"id": 1, "method": "m" * 500}, "m" * 70, "m" * 90),
])
def test_the_log_line_of_a_lost_answer_is_one_short_line_without_a_credential(msg: dict[str, Any], kept: str, gone: str) -> None:
    stream = closed_stream()
    stream.owed = 1

    async def rpc(msg: dict[str, Any]) -> dict[str, Any]:
        return answer(msg["id"])
    log = mock.Mock()
    asyncio.run(sse.answer_on_stream(stream, rpc, msg, log))
    line = said(log)
    assert "not delivered" in line
    assert kept in line
    assert gone not in line


def test_the_ids_of_answers_a_stream_closed_with_are_logged_without_a_credential() -> None:
    line = sse.said(["Bearer ABCDEFGHIJKLMNOPQRSTUVWX", 3, "x" * 2000])
    assert "<redacted:bearer>" in line
    assert ", 3, " in line
    assert len(line) == 640


def closed_stream() -> sse.SseStream:
    """A stream whose reader is gone."""
    stream = sse.SseStream()
    stream.close()
    return stream


def test_a_closed_stream_takes_no_request_and_no_answer() -> None:
    stream = closed_stream()
    assert stream.open is False
    assert (stream.reserve(), stream.owed) == (False, 0)
    assert (stream.publish(answer(1)), stream.queue.empty()) == (False, True)


@pytest.mark.parametrize("rid", [True, False, [1], {"a": 1}, "x" * (sse.ID_MAX + 1)])
def test_a_message_whose_id_is_not_a_json_rpc_id_is_refused_and_the_id_is_not_sent_back(rid: Any) -> None:
    stream = sse.SseStream()
    status, refused = sse.sse_refusal({"jsonrpc": "2.0", "id": rid, "method": "ping"}, stream)
    assert (status, refused["error"]["code"], refused["id"]) == (400, -32600, None)
    assert str(sse.ID_MAX) in refused["error"]["message"]
    assert stream.owed == 0


@pytest.mark.parametrize("msg", [{"id": "x" * sse.ID_MAX}, {"id": 0}, {"id": 1.5}, {"id": None}, {}])
def test_a_string_up_to_the_limit_a_number_null_and_no_id_at_all_are_taken(msg: dict[str, Any]) -> None:
    stream = sse.SseStream()
    assert sse.sse_refusal({"method": "ping", **msg}, stream) == (0, None)
    assert stream.owed == 1
    assert sse.ID_MAX == 256


@pytest.mark.parametrize(("msg", "stream", "told"), [
    ([{"id": 1}], sse.SseStream, (400, -32600, None)),
    ("text", sse.SseStream, (400, -32600, None)),
    ({"id": 9, "method": "ping"}, lambda: None, (404, -32001, 9)),
    ({"id": 9, "method": "ping"}, closed_stream, (404, -32001, 9)),
])
def test_a_message_that_cannot_be_answered_is_refused_and_takes_no_place(msg: Any, stream: Any, told: tuple) -> None:
    target = stream()
    status, refused = sse.sse_refusal(msg, target)
    assert told == (status, refused["error"]["code"], refused["id"])
    assert target is None or target.owed == 0


def test_a_stream_that_owes_its_backlog_refuses_the_next_request_and_takes_one_again_after_a_write() -> None:
    stream = sse.SseStream()
    for _ in range(sse.BACKLOG):
        assert sse.sse_refusal({"id": 1, "method": "ping"}, stream) == (0, None)
    status, refused = sse.sse_refusal({"id": 2, "method": "ping"}, stream)
    assert (status, refused["error"]["code"], refused["id"]) == (503, -32000, 2)
    assert str(sse.BACKLOG) in refused["error"]["message"]
    assert stream.owed == sse.BACKLOG
    stream.release()
    assert sse.sse_refusal({"id": 3, "method": "ping"}, stream) == (0, None)
    assert stream.owed == sse.BACKLOG


class Bridge:
    """The two SSE handlers of the bridge over an RPC layer that records where it ran."""

    def __init__(self, executor: ThreadPoolExecutor) -> None:
        """Wire the handlers."""
        self.app = web.Application()
        self.app[APP_MCP_SESSIONS] = {}
        self.ran: list[tuple[str, bool]] = []
        self.gate = threading.Event()
        self.gate.set()
        self.log = mock.Mock()
        self.counted = mock.Mock()
        self.denied: web.Response | None = None
        self.unread: Exception | None = None
        # What was handed to the executor: a request that was refused must not be among it.
        executor.submit = mock.Mock(wraps=executor.submit)  # type: ignore[method-assign]
        self.submitted = executor.submit
        self.handlers = make_mcp_handlers(self.context(executor))

    def context(self, executor: ThreadPoolExecutor) -> McpHandlerContext:
        """What the handlers are given: this object's answers in place of the bridge's."""
        return McpHandlerContext(
            require_auth=lambda request: self.denied, record_request=self.counted,
            cors_json_response=lambda body, status=200: web.json_response(body, status=status),
            handle_rpc=self.rpc, log_error=self.log, executor=executor)

    def rpc(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Answer with the method, once the gate is open."""
        self.gate.wait(5)
        self.ran.append((msg.get("method", ""), threading.current_thread() is threading.main_thread()))
        return answer(msg["id"], msg["method"]) if "id" in msg else None

    async def post(self, session: str, body: Any) -> web.Response:
        """One POST to /messages."""
        request = make_mocked_request("POST", f"/messages?session_id={session}", app=self.app)
        request._read_bytes = body if isinstance(body, bytes) else json.dumps(body).encode()
        if self.unread:
            request.json = mock.AsyncMock(side_effect=self.unread)  # type: ignore[method-assign]
        return await self.handlers.sse_messages(request)

    def nothing_was_started(self) -> bool:
        """No request ran, none was handed to the executor, and no task is left that would run one."""
        others = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        return (self.ran, self.submitted.call_count, others) == ([], 0, [])

    def open_stream(self, sink: Sink, headers: Exception | None = None) -> asyncio.Future:
        """`GET /sse` writing into the sink; `headers` is what sending the headers raises."""
        writer = mock.Mock()
        writer.write = sink.write
        writer.write_headers = mock.AsyncMock(side_effect=headers)
        writer.write_eof = mock.AsyncMock()
        writer.drain = mock.AsyncMock()
        return asyncio.ensure_future(self.handlers.sse(make_mocked_request("GET", "/sse", app=self.app, writer=writer)))

    async def session(self, sink: Sink) -> str:
        """The id of the session that stream named in its first event."""
        await sink.until(pieces(1))
        head, _, session = sink.wrote[0].decode().partition("event: endpoint\ndata: /messages?session_id=")
        assert not head, sink.wrote[0]
        assert session.endswith("\n\n"), sink.wrote[0]
        return session.strip()


def with_bridge(scenario: Any) -> Any:
    """Run a scenario against a bridge."""
    async def run() -> Any:
        with ThreadPoolExecutor(max_workers=2) as executor:
            bridge = Bridge(executor)
            try:
                return await scenario(bridge)
            finally:
                bridge.gate.set()
    return asyncio.run(run())


def test_requests_posted_to_the_path_the_stream_names_are_answered_on_the_stream() -> None:
    async def scenario(bridge: Bridge) -> None:
        sink = Sink(ends_after=3)
        stream = bridge.open_stream(sink)
        session = await bridge.session(sink)
        assert sink.wrote == [f"event: endpoint\ndata: /messages?session_id={session}\n\n".encode()]
        for rid, method in ((1, "initialize"), (2, "tools/call")):
            posted = await bridge.post(session, {"jsonrpc": "2.0", "id": rid, "method": method})
            assert (posted.status, posted.body) == (202, None)
            await sink.until(piece(sse.frame(answer(rid, method))))
        assert sink.wrote[1:] == [sse.frame(answer(1, "initialize")), sse.frame(answer(2, "tools/call"))]
        # A tool call must not hold the event loop; the cheap methods stay on it.
        assert bridge.ran == [("initialize", True), ("tools/call", False)]
        bridge.app[APP_MCP_SESSIONS][session]["sse"].queue.put_nowait(answer(3))
        await stream
        assert bridge.app[APP_MCP_SESSIONS] == {}
        assert "1 answers unsent" in said(bridge.log)
        assert "[3]" in said(bridge.log)
    with_bridge(scenario)


def test_the_ids_of_unsent_answers_are_logged_without_a_credential_a_client_put_in_one() -> None:
    async def scenario(bridge: Bridge) -> None:
        sink = Sink(ends_after=1)
        stream = bridge.open_stream(sink)
        session = await bridge.session(sink)
        bridge.app[APP_MCP_SESSIONS][session]["sse"].queue.put_nowait(answer(SECRET_ID))
        await stream
        assert "1 answers unsent" in said(bridge.log)
        assert SECRET not in said(bridge.log)
        assert "<redacted:bearer>" in said(bridge.log)
    with_bridge(scenario)


def test_the_post_is_answered_before_the_tool_has_finished() -> None:
    async def scenario(bridge: Bridge) -> None:
        sink = Sink(ends_after=9)
        stream = bridge.open_stream(sink)
        session = await bridge.session(sink)
        bridge.gate.clear()
        posted = await bridge.post(session, {"jsonrpc": "2.0", "id": 1, "method": "tools/call"})
        assert posted.status == 202
        assert bridge.ran == []
        assert len(sink.wrote) == 1
        bridge.gate.set()
        await sink.until(piece(sse.frame(answer(1, "tools/call"))))
        assert len(sink.wrote) == 2
        stream.cancel()
        await asyncio.gather(stream, return_exceptions=True)
        assert bridge.app[APP_MCP_SESSIONS] == {}
    with_bridge(scenario)


@pytest.mark.parametrize(("session", "body", "told"), [
    ("no-such-session", {"jsonrpc": "2.0", "id": 5, "method": "tools/call"}, (404, -32001, 5)),
    ("", {"jsonrpc": "2.0", "id": 5, "method": "tools/call"}, (404, -32001, 5)),
    ("no-such-session", [1, 2], (400, -32600, None)),
    ("no-such-session", b"{not json", (400, -32700, None)),
])
def test_a_post_that_has_no_stream_to_answer_on_is_refused_and_nothing_runs(session: str, body: Any, told: tuple) -> None:
    async def scenario(bridge: Bridge) -> None:
        bridge.app[APP_MCP_SESSIONS]["made-by-initialize"] = {"created": 0}
        posted = await bridge.post(session, body)
        refused = json.loads(posted.body)
        assert (posted.status, refused["error"]["code"], refused["id"]) == told
        assert bridge.nothing_was_started()
    with_bridge(scenario)


def test_a_body_that_is_not_json_is_counted_among_the_errors_of_the_bridge() -> None:
    async def scenario(bridge: Bridge) -> None:
        await bridge.post("no-such-session", b"{not json")
        # Once as a request, by the token check, and once more as an error of that request.
        assert bridge.counted.call_args_list == [mock.call(), mock.call(is_error=True, count_request=False)]
    with_bridge(scenario)


def test_a_session_of_the_streamable_transport_is_not_a_stream_to_answer_on() -> None:
    async def scenario(bridge: Bridge) -> None:
        bridge.app[APP_MCP_SESSIONS]["made-by-initialize"] = {"created": 0}
        posted = await bridge.post("made-by-initialize", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert posted.status == 404
        assert bridge.nothing_was_started()
    with_bridge(scenario)


def test_an_answer_goes_on_the_stream_of_the_session_it_was_posted_for() -> None:
    async def scenario(bridge: Bridge) -> None:
        first, second = Sink(ends_after=9), Sink(ends_after=9)
        streams = [bridge.open_stream(first), bridge.open_stream(second)]
        sessions = [await bridge.session(first), await bridge.session(second)]
        assert sessions[0] != sessions[1]
        await bridge.post(sessions[1], {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        await second.until(piece(sse.frame(answer(1, "ping"))))
        await bridge.post(sessions[0], {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        await first.until(piece(sse.frame(answer(2, "ping"))))
        assert (first.wrote[1:], second.wrote[1:]) == ([sse.frame(answer(2, "ping"))], [sse.frame(answer(1, "ping"))])
        for stream in streams:
            stream.cancel()
        await asyncio.gather(*streams, return_exceptions=True)
    with_bridge(scenario)


@pytest.mark.parametrize(("owed", "body", "told"), [
    (0, [1, 2], (400, -32600, None)),
    (sse.BACKLOG, {"jsonrpc": "2.0", "id": 6, "method": "tools/call"}, (503, -32000, 6)),
])
def test_a_post_an_open_stream_cannot_take_is_refused_and_nothing_runs(owed: int, body: Any, told: tuple) -> None:
    async def scenario(bridge: Bridge) -> None:
        stream = sse.SseStream()
        stream.owed = owed
        bridge.app[APP_MCP_SESSIONS]["open"] = {"created": 0, "sse": stream}
        posted = await bridge.post("open", body)
        refused = json.loads(posted.body)
        assert (posted.status, refused["error"]["code"], refused["id"]) == told
        assert bridge.nothing_was_started()
        assert stream.owed == owed
        assert stream.queue.empty()
    with_bridge(scenario)


def test_a_post_without_the_token_is_turned_away_before_it_is_read() -> None:
    async def scenario(bridge: Bridge) -> None:
        stream = sse.SseStream()
        bridge.app[APP_MCP_SESSIONS]["open"] = {"created": 0, "sse": stream}
        bridge.denied = web.json_response({"error": "unauthorized"}, status=401)
        posted = await bridge.post("open", {"jsonrpc": "2.0", "id": 1, "method": "tools/call"})
        assert posted.status == 401
        assert bridge.nothing_was_started()
        assert stream.owed == 0
        assert stream.queue.empty()
    with_bridge(scenario)


def test_a_post_to_a_stream_that_has_closed_is_refused_and_nothing_runs() -> None:
    async def scenario(bridge: Bridge) -> None:
        bridge.app[APP_MCP_SESSIONS]["closed"] = {"created": 0, "sse": closed_stream()}
        posted = await bridge.post("closed", {"jsonrpc": "2.0", "id": 4, "method": "tools/call"})
        refused = json.loads(posted.body)
        assert (posted.status, refused["error"]["code"], refused["id"]) == (404, -32001, 4)
        assert bridge.nothing_was_started()
    with_bridge(scenario)


def streams_made(monkeypatch: pytest.MonkeyPatch) -> list[sse.SseStream]:
    """Every stream the handler makes from now on."""
    made: list[sse.SseStream] = []

    def make() -> sse.SseStream:
        made.append(sse.SseStream())
        return made[-1]
    monkeypatch.setattr(sse_handlers, "SseStream", make)
    return made


@pytest.mark.parametrize(("headers", "written"), [(ENDS, 9), (None, 0)])
def test_a_stream_whose_reader_left_before_it_was_set_up_leaves_no_session(monkeypatch: pytest.MonkeyPatch, headers: Any, written: int) -> None:
    made = streams_made(monkeypatch)

    async def scenario(bridge: Bridge) -> None:
        await bridge.open_stream(Sink(ends_after=written), headers)
        assert bridge.app[APP_MCP_SESSIONS] == {}
    with_bridge(scenario)
    assert [stream.open for stream in made] == [False]


def test_a_stream_whose_set_up_fails_otherwise_leaves_no_session_either(monkeypatch: pytest.MonkeyPatch) -> None:
    made = streams_made(monkeypatch)

    async def scenario(bridge: Bridge) -> None:
        with pytest.raises(OSError, match="no room"):
            await bridge.open_stream(Sink(ends_after=9), OSError("no room"))
        assert bridge.app[APP_MCP_SESSIONS] == {}
    with_bridge(scenario)
    assert [stream.open for stream in made] == [False]


def test_a_handler_that_raises_is_answered_500_as_every_handler_behind_the_token_is(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sse_handlers, "sse_refusal", mock.Mock(side_effect=RuntimeError("boom")))

    async def scenario(bridge: Bridge) -> None:
        posted = await bridge.post("any", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert posted.status == 500
        assert "RuntimeError: boom" in posted.body.decode()
    with_bridge(scenario)


def test_a_body_over_the_size_limit_is_aiohttps_413_and_not_a_parse_error() -> None:
    async def scenario(bridge: Bridge) -> None:
        bridge.unread = web.HTTPRequestEntityTooLarge(max_size=1, actual_size=2)
        with pytest.raises(web.HTTPRequestEntityTooLarge):
            await bridge.post("any", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert bridge.nothing_was_started()
    with_bridge(scenario)


def test_a_tool_call_that_outlasts_its_time_is_answered_with_the_timeout_of_post_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    assert sse_handlers.TOOL_CALL_S == 210.0
    # No time at all: the call is still held at the gate when the answer is due.
    monkeypatch.setattr(sse_handlers, "TOOL_CALL_S", 0)

    async def scenario(bridge: Bridge) -> None:
        sink = Sink(ends_after=9)
        stream = bridge.open_stream(sink)
        session = await bridge.session(sink)
        bridge.gate.clear()
        await bridge.post(session, {"jsonrpc": "2.0", "id": 7, "method": "tools/call"})
        await sink.until(pieces(2))
        assert sink.wrote[1] == sse.frame({"jsonrpc": "2.0", "id": 7, "error": {"code": -32000, "message": "MCP tools/call timed out in bridge transport"}})
        assert bridge.app[APP_MCP_SESSIONS][session]["sse"].owed == 0
        stream.cancel()
        await asyncio.gather(stream, return_exceptions=True)
    with_bridge(scenario)
