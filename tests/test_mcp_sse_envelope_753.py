"""#753: what the SSE transport takes for a request, what it can write as JSON, and whose sessions `DELETE /mcp` ends."""
# No socket is opened and no timer runs here: the functions of the transport are
# called with messages, and the two DELETE handlers are built without a connection.
from __future__ import annotations

import asyncio
import io
import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from arena.app_keys import APP_MCP_SESSIONS
from arena.mcp import sse_transport as sse, standalone_http, standalone_sse as tsse
from arena.mcp.handlers import McpHandlerContext, make_mcp_handlers
from arena.mcp.standalone_common import SESSIONS
from arena.observability.redact import register_literal_secret, unregister_literal_secret
from tests._sse_753 import MARKED_ID, WORD

NOT_A_CALL = "Invalid Request: one JSON-RPC 2.0 object with a method per POST"
NOT_AN_ID = "Invalid Request: an id is a string of at most 256 characters, a finite number or null"
# `json.loads` gives these for `1e400`, `-1e400` and `NaN`.
NOT_FINITE = [float("inf"), float("-inf"), float("nan")]


def strict(data: bytes) -> Any:
    """The JSON of one `event: message`, read as a client that takes no `NaN` and no `Infinity` reads it."""
    head, _, rest = data.partition(b"data: ")
    assert head == b"event: message\n"

    def refuse(name: str) -> Any:
        raise AssertionError(f"{name} is not JSON")
    return json.loads(rest, parse_constant=refuse)


@pytest.mark.parametrize("msg", [
    {"id": 1, "method": "tools/call"},
    {"jsonrpc": "1.0", "id": 1, "method": "tools/call"},
    {"jsonrpc": 2.0, "id": 1, "method": "tools/call"},
    {"jsonrpc": "2.0", "id": 1},
    {"jsonrpc": "2.0", "id": 1, "method": 5},
    {"jsonrpc": "2.0", "id": 1, "result": {}},
])
def test_an_object_that_is_not_a_json_rpc_2_0_call_is_refused_with_its_id_and_takes_no_place(msg: dict[str, Any]) -> None:
    stream = sse.SseStream()
    status, refused = sse.sse_refusal(msg, stream)
    assert (status, refused) == (400, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": NOT_A_CALL}})
    assert stream.owed == 0


@pytest.mark.parametrize("msg", [{"jsonrpc": "2.0", "method": "notifications/initialized"}, {"jsonrpc": "2.0", "id": 1, "method": ""}])
def test_a_call_needs_no_id_and_its_method_is_not_judged_at_the_post(msg: dict[str, Any]) -> None:
    stream = sse.SseStream()
    assert sse.sse_refusal(msg, stream) == (0, None)
    assert stream.owed == 1


@pytest.mark.parametrize("rid", NOT_FINITE)
def test_an_id_that_is_not_a_finite_number_is_refused_and_is_not_sent_back(rid: float) -> None:
    stream = sse.SseStream()
    status, refused = sse.sse_refusal({"jsonrpc": "2.0", "id": rid, "method": "ping"}, stream)
    assert (status, refused) == (400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": NOT_AN_ID}})
    assert stream.owed == 0
    assert strict(sse.frame(refused)) == refused


def test_the_id_a_json_body_gives_for_a_number_too_large_for_a_float_is_refused() -> None:
    status, refused = sse.sse_refusal(json.loads('{"jsonrpc": "2.0", "id": 1e400, "method": "ping"}'), sse.SseStream())
    assert (status, refused["id"], refused["error"]["message"]) == (400, None, NOT_AN_ID)


@pytest.mark.parametrize("rid", [10 ** 400, -(10 ** 400), 0, -1.5])
def test_a_whole_number_of_any_size_and_a_finite_fraction_are_ids(rid: Any) -> None:
    # A whole number that no float can hold is still JSON, and it is written back digit for digit.
    stream = sse.SseStream()
    assert sse.sse_refusal({"jsonrpc": "2.0", "id": rid, "method": "ping"}, stream) == (0, None)
    assert strict(sse.frame({"jsonrpc": "2.0", "id": rid, "result": {}}))["id"] == rid


@pytest.mark.parametrize("value", NOT_FINITE)
def test_an_answer_that_holds_a_number_json_has_no_word_for_is_written_as_an_error_with_its_id(value: float) -> None:
    result = {"jsonrpc": "2.0", "id": 7, "result": {"load": [1.5, value]}}
    with pytest.raises(ValueError, match="Out of range float values are not JSON compliant"):
        sse.frame(result)
    assert strict(sse.written(result)) == {
        "jsonrpc": "2.0", "id": 7, "error": {"code": -32603, "message": "the answer could not be written as JSON: ValueError"}}


@pytest.mark.parametrize("made", [sse.SseStream, tsse.ThreadStream])
def test_a_request_the_rpc_layer_took_for_a_notification_is_told_so_on_the_stream(made: Any) -> None:
    stream = made()
    assert stream.reserve()
    log = mock.Mock()
    sse.settle(stream, {"jsonrpc": "2.0", "id": 5, "method": "notifications/initialized"}, None, log)
    assert stream.queue.get_nowait() == {"jsonrpc": "2.0", "id": 5, "error": {
        "code": -32600, "message": "Invalid Request: this method is a notification, it is not answered and takes no id"}}
    # Its place is kept until the answer is written, as for any other answer.
    assert stream.owed == 1
    log.assert_not_called()


@pytest.fixture(name="token")
def registered_token() -> Any:
    """A registered token with a backslash in it: `repr` writes it with two."""
    value = "abcdefghijkl\\mnopqrst"
    assert register_literal_secret(value)
    yield value
    unregister_literal_secret(value)


def test_a_registered_token_with_a_backslash_in_it_is_taken_out_of_the_log_line(token: str) -> None:
    for line in (sse.named({"id": token, "method": token}), sse.said([token, 7])):
        assert "abcdefghijkl" not in line
        assert "mnopqrst" not in line
    assert sse.said([token, 7]).endswith(", 7]")


def test_a_log_line_keeps_a_line_break_on_one_line_and_shows_what_is_not_text_as_it_is() -> None:
    assert sse.named({"id": "a\nb", "method": "m"}) == "id 'a\\nb' ('m')"
    assert sse.said([1, None, 2.5, "a\nb"]) == "[1, None, 2.5, 'a\\nb']"
    assert sse.said([]) == "[]"


def test_what_looks_like_a_token_is_taken_out_of_a_value_that_is_not_text_as_well() -> None:
    assert WORD not in sse.said([[MARKED_ID]])
    assert WORD not in sse.named({"id": {"k": MARKED_ID}, "method": [MARKED_ID]})


def test_delete_forgets_a_session_of_the_streamable_transport_and_leaves_a_stream_alone() -> None:
    stream = object()
    sessions = {"post": {"created": 1}, "stream": {"created": 2, "sse": stream}}
    for session in ("post", "stream", "never-made"):
        sse.forget_session(sessions, session)
    assert sessions == {"stream": {"created": 2, "sse": stream}}


def test_delete_mcp_on_the_bridge_leaves_an_open_stream_in_the_table() -> None:
    async def scenario(executor: ThreadPoolExecutor) -> None:
        app = web.Application()
        app[APP_MCP_SESSIONS] = {"post": {"created": 1}, "stream": {"created": 2, "sse": sse.SseStream()}}
        ctx = McpHandlerContext(
            require_auth=lambda request: None, record_request=mock.Mock(),
            cors_json_response=lambda body, status=200: web.json_response(body, status=status),
            handle_rpc=mock.Mock(), log_error=mock.Mock(), executor=executor)
        delete = make_mcp_handlers(ctx).mcp_delete
        for session in ("post", "stream"):
            answered = await delete(make_mocked_request("DELETE", "/mcp", headers={"Mcp-Session-Id": session}, app=app))
            assert answered.status == 204
        assert list(app[APP_MCP_SESSIONS]) == ["stream"]

    with ThreadPoolExecutor(max_workers=1) as executor:
        asyncio.run(scenario(executor))


def test_delete_mcp_on_the_standalone_server_leaves_an_open_stream_in_the_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(standalone_http.H, "log_message", lambda *a, **k: None)
    SESSIONS.clear()
    SESSIONS.update({"post": {"created": 1, "queue": []}, "stream": {"created": 2, "sse": tsse.ThreadStream()}})
    try:
        for session in ("post", "stream"):
            handler = standalone_http.H.__new__(standalone_http.H)
            handler.path, handler.wfile, handler.headers = "/mcp", io.BytesIO(), {"Mcp-Session-Id": session}
            handler.client_address, handler.request_version = ("127.0.0.1", 0), "HTTP/1.1"
            handler.requestline, handler.command = "DELETE /mcp HTTP/1.1", "DELETE"
            handler.do_DELETE()
            assert handler.wfile.getvalue().startswith(b"HTTP/1.0 204 ")
        assert list(SESSIONS) == ["stream"]
    finally:
        SESSIONS.clear()
