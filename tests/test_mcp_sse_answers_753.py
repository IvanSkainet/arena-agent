"""#753: a request posted to the SSE transport of the bridge is answered on the stream."""
# It was run and the answer was dropped: `GET /sse` wrote `event: endpoint` and
# keepalives, `POST /messages` answered 202 and kept nothing. No socket is opened
# here: the stream writes into a list, and the handlers get mocked requests.
# The stream itself is tested in test_mcp_sse_transport_753.py.
from __future__ import annotations

import asyncio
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
from tests._sse_753 import ENDS, MARKED_ID, WORD, Sink, answer, closed_stream, piece, pieces, said


class Bridge:
    """The two SSE handlers of the bridge over an RPC layer that records where it ran."""

    def __init__(self, executor: ThreadPoolExecutor) -> None:
        """Wire the handlers."""
        self.app = web.Application()
        self.app[APP_MCP_SESSIONS] = {}
        self.ran: list[tuple[str, bool]] = []
        self.gate = threading.Event()
        self.gate.set()
        # What the handlers called: the error log, the request counter, and the executor,
        # which a request that was refused must not have been handed to.
        self.seen = mock.Mock()
        self.seen.submitted = mock.Mock(wraps=executor.submit)
        executor.submit = self.seen.submitted  # type: ignore[method-assign]
        self.denied: web.Response | None = None
        self.unread: Exception | None = None
        self.handlers = make_mcp_handlers(self.context(executor))

    @property
    def log(self) -> mock.Mock:
        """What the error log was given."""
        return self.seen.log

    @property
    def counted(self) -> mock.Mock:
        """What the request counter was given."""
        return self.seen.counted

    def context(self, executor: ThreadPoolExecutor) -> McpHandlerContext:
        """What the handlers are given: this object's answers in place of the bridge's."""
        return McpHandlerContext(
            require_auth=lambda request: self.denied, record_request=self.seen.counted,
            cors_json_response=lambda body, status=200: web.json_response(body, status=status),
            handle_rpc=self.rpc, log_error=self.seen.log, executor=executor)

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
        return (self.ran, self.seen.submitted.call_count, others) == ([], 0, [])

    def open_stream(self, sink: Sink, headers: Exception | None = None, origin: str = "") -> asyncio.Future:
        """`GET /sse` writing into the sink; `headers` is what sending the headers raises, `origin` the page that asks."""
        writer = mock.Mock()
        writer.write = sink.write
        writer.write_headers = mock.AsyncMock(side_effect=headers)
        writer.write_eof = mock.AsyncMock()
        writer.drain = mock.AsyncMock()
        asked = {"Origin": origin} if origin else {}
        return asyncio.ensure_future(self.handlers.sse(make_mocked_request("GET", "/sse", headers=asked, app=self.app, writer=writer)))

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


def streams_made(monkeypatch: pytest.MonkeyPatch) -> list[sse.SseStream]:
    """Every stream the handler makes from now on."""
    made: list[sse.SseStream] = []

    def make() -> sse.SseStream:
        made.append(sse.SseStream())
        return made[-1]
    monkeypatch.setattr(sse_handlers, "SseStream", make)
    return made


def test_requests_posted_to_the_path_the_stream_names_are_answered_on_the_stream() -> None:
    async def scenario(bridge: Bridge) -> None:
        sink = Sink(ends_after=3)
        stream = bridge.open_stream(sink)
        session = await bridge.session(sink)
        assert sink.wrote == [f"event: endpoint\ndata: /messages?session_id={session}\n\n".encode()]
        for rid, method in ((1, "initialize"), (2, "tools/call")):
            posted = await bridge.post(session, {"jsonrpc": "2.0", "id": rid, "method": method})
            assert (posted.status, posted.body, posted.headers["Access-Control-Allow-Origin"]) == (202, None, "*")
            await sink.until(piece(sse.frame(answer(rid, method))))
        assert sink.wrote[1:] == [sse.frame(answer(1, "initialize")), sse.frame(answer(2, "tools/call"))]
        # A tool call must not hold the event loop; the cheap methods stay on it.
        assert bridge.ran == [("initialize", True), ("tools/call", False)]
        bridge.app[APP_MCP_SESSIONS][session]["sse"].queue.put_nowait(answer(3))
        await stream
        assert bridge.app[APP_MCP_SESSIONS] == {}
        assert said(bridge.log) == "MCP SSE: the stream closed with 1 answers unsent, request ids [3]"
    with_bridge(scenario)


STREAM_HEADERS = {
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Mcp-Session-Id, Last-Event-ID, Authorization",
    "Access-Control-Expose-Headers": "Mcp-Session-Id",
}


@pytest.mark.parametrize(("origin", "allowed"), [("https://app.example", "https://app.example"), ("", "*")])
def test_the_stream_is_opened_as_an_event_stream_for_the_page_that_asked(origin: str, allowed: str) -> None:
    async def scenario(bridge: Bridge) -> None:
        # The reader is gone at the first write: the headers are what is asked about here.
        opened = await bridge.open_stream(Sink(ends_after=0), origin=origin)
        assert opened.status == 200
        assert {name: opened.headers[name] for name in STREAM_HEADERS} == STREAM_HEADERS
        assert opened.headers["Access-Control-Allow-Origin"] == allowed
    with_bridge(scenario)


def test_a_stream_is_kept_under_its_session_with_the_time_it_was_made(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sse_handlers, "now_ms", lambda: 1234)
    made = streams_made(monkeypatch)

    async def scenario(bridge: Bridge) -> None:
        sink = Sink(ends_after=9)
        stream = bridge.open_stream(sink)
        session = await bridge.session(sink)
        assert bridge.app[APP_MCP_SESSIONS] == {session: {"created": 1234, "sse": made[0]}}
        stream.cancel()
        await asyncio.gather(stream, return_exceptions=True)
    with_bridge(scenario)


def test_the_ids_of_unsent_answers_are_logged_without_a_credential_a_client_put_in_one() -> None:
    async def scenario(bridge: Bridge) -> None:
        sink = Sink(ends_after=1)
        stream = bridge.open_stream(sink)
        session = await bridge.session(sink)
        bridge.app[APP_MCP_SESSIONS][session]["sse"].queue.put_nowait(answer(MARKED_ID))
        await stream
        assert "1 answers unsent" in said(bridge.log)
        assert WORD not in said(bridge.log)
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
        posted = await bridge.post("no-such-session", b"{not json")
        assert json.loads(posted.body) == {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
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
        opening = bridge.open_stream(Sink(ends_after=9), OSError("no room"))
        with pytest.raises(OSError, match="no room"):
            await opening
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
