"""#753: the stream of the SSE transport of the bridge: what it writes, what it keeps, what it refuses."""
# No socket is opened here: the stream writes into a list. No timer runs either:
# the keepalive interval passes when a test says so, and a test that waits for
# the stream waits to be told of the write.
from __future__ import annotations

import asyncio
import gc
import json
from typing import Any
from unittest import mock

import pytest

from arena.mcp import sse_transport as sse
from tests._sse_753 import Sink, answer, closed_stream, pieces, said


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
    assert told == {"jsonrpc": "2.0", "id": 5, "error": {"code": -32603, "message": "the answer could not be written as JSON: TypeError"}}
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
    assert said(log) == "MCP SSE: the answer to request id 31 ('tools/call') was not delivered: the stream had closed"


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
    assert refused["error"]["message"] == "Invalid Request: an id is a string of at most 256 characters, a number or null"
    assert stream.owed == 0


@pytest.mark.parametrize("msg", [{"id": "x" * sse.ID_MAX}, {"id": 0}, {"id": 1.5}, {"id": None}, {}])
def test_a_string_up_to_the_limit_a_number_null_and_no_id_at_all_are_taken(msg: dict[str, Any]) -> None:
    stream = sse.SseStream()
    assert sse.sse_refusal({"method": "ping", **msg}, stream) == (0, None)
    assert stream.owed == 1
    assert sse.ID_MAX == 256


NOT_ONE_OBJECT = "Invalid Request: one JSON-RPC object per POST"
NO_STREAM = "no open SSE stream for this session_id: open GET /sse and post to the path it names"


@pytest.mark.parametrize(("msg", "stream", "told"), [
    ([{"id": 1}], sse.SseStream, (400, -32600, None, NOT_ONE_OBJECT)),
    ("text", sse.SseStream, (400, -32600, None, NOT_ONE_OBJECT)),
    ({"id": 9, "method": "ping"}, lambda: None, (404, -32001, 9, NO_STREAM)),
    ({"id": 9, "method": "ping"}, closed_stream, (404, -32001, 9, NO_STREAM)),
])
def test_a_message_that_cannot_be_answered_is_refused_and_takes_no_place(msg: Any, stream: Any, told: tuple) -> None:
    target = stream()
    status, refused = sse.sse_refusal(msg, target)
    # The words are what the caller is left with: they say what to do next.
    assert told == (status, refused["error"]["code"], refused["id"], refused["error"]["message"])
    assert target is None or target.owed == 0


def test_a_request_is_named_in_a_log_line_by_its_id_and_its_method() -> None:
    assert sse.named({"id": 5, "method": "tools/call"}) == "id 5 ('tools/call')"


def test_a_stream_that_owes_its_backlog_refuses_the_next_request_and_takes_one_again_after_a_write() -> None:
    stream = sse.SseStream()
    for _ in range(sse.BACKLOG):
        assert sse.sse_refusal({"id": 1, "method": "ping"}, stream) == (0, None)
    status, refused = sse.sse_refusal({"id": 2, "method": "ping"}, stream)
    assert (status, refused["error"]["code"], refused["id"]) == (503, -32000, 2)
    assert refused["error"]["message"] == "the stream owes 64 answers it has not been able to write: read it, then send again"
    # The number the README names.
    assert stream.owed == sse.BACKLOG == 64
    stream.release()
    assert sse.sse_refusal({"id": 3, "method": "ping"}, stream) == (0, None)
    assert stream.owed == sse.BACKLOG
