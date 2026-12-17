"""What the OpenAI gateway does when a request goes wrong (#856).

Each test is one finding of the review of #856: a request that is refused,
cut off or failed must leave nothing behind, must say what happened in the
shape an OpenAI client reads, and must not send a second response on a
stream that has already started.
"""

from __future__ import annotations

import asyncio
import time
import types

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from arena import web_utils
from arena.relay import channels, exchange, openai_handlers as gateway, store
from tests.test_relay_openai_http_730 import CHAT, RESPONSES, _agent, _app, _Ctx, _Reply, _sse

PIXEL = "/9j/4AAQ"
QUICK = {"X-Relay-Timeout": "1"}


class _CorsCtx(_Ctx):
    """The test context with the bridge's real response factory, CORS headers included."""

    def cors_json_response(self, payload, status=200):
        return web_utils.cors_json_response(payload, status=status)


def _run(tmp_path, scenario, *, ctx_type=_Ctx, client_max_size=None):
    ctx = ctx_type(tmp_path)

    async def main():
        app = _app(ctx)
        if client_max_size is not None:
            app._client_max_size = client_max_size
        async with TestClient(TestServer(app)) as client:
            return await scenario(client, ctx)

    return asyncio.run(main())


@pytest.fixture
def no_patience(monkeypatch):
    """Nobody polls in these tests; do not hold the connection for the real grace."""
    monkeypatch.setattr(gateway, "ABSENT_GRACE_S", 0.05)
    monkeypatch.setattr(gateway, "NO_LISTENER_GRACE_S", 0.05)


def _tree(root):
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


def _nothing_kept(root):
    """No file anywhere under the relay root, and no channel; an empty `channels/` may remain."""
    files = [path for path in root.rglob("*") if path.is_file()]
    return not files and not channels.list_channels(root)


# --- a refused request leaves nothing on disk -----------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"model": "typo", "messages": []},
        {"model": "typo", "messages": [{"role": "user", "content": [5]}]},
        {"model": "typo", "messages": [{"role": "assistant", "tool_calls": [{"function": "bad"}]}]},
    ],
)
def test_a_refused_request_writes_nothing_and_makes_no_channel(tmp_path, body):
    async def scenario(client, _ctx):
        resp = await client.post("/openai/v1/chat/completions", json=body)
        models = await (await client.get("/openai/v1/models")).json()
        return resp.status, await resp.json(), [m["id"] for m in models["data"]]

    status, answer, models = _run(tmp_path, scenario)
    assert status == 400
    assert answer["error"]["type"] == "invalid_request_error"
    assert _tree(tmp_path) == []
    assert models == ["agent"], "a mistake must not turn into a model in the list"


def test_a_request_refused_after_it_saved_an_image_takes_the_image_back(tmp_path):
    good = {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{PIXEL}"}}
    bad = {"type": "image_url", "image_url": {"url": "data:image/png;base64,!!!!"}}

    async def scenario(client, _ctx):
        resp = await client.post(
            "/openai/v1/chat/completions", json={"model": "cam", "messages": [{"role": "user", "content": [good, bad]}]}
        )
        return resp.status, await resp.json()

    status, answer = _run(tmp_path, scenario)
    assert status == 400
    assert "not valid base64" in answer["error"]["message"]
    assert answer["error"]["param"] == "messages"
    assert _nothing_kept(tmp_path), _tree(tmp_path)


def test_an_oversized_prompt_with_an_image_leaves_no_files(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "MAX_PROMPT_BYTES", 2000)
    parts = [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{PIXEL}"}}, "x" * 3000]

    async def scenario(client, _ctx):
        resp = await client.post(
            "/openai/v1/chat/completions", json={"model": "big", "messages": [{"role": "user", "content": parts}]}
        )
        return resp.status, await resp.json()

    status, answer = _run(tmp_path, scenario)
    assert status == 413
    assert answer["error"]["code"] == "context_length_exceeded"
    assert _nothing_kept(tmp_path), _tree(tmp_path)


@pytest.mark.usefixtures("no_patience")
def test_a_refusal_on_a_channel_that_is_in_use_removes_only_its_own_files(tmp_path):
    bad = {"type": "image_url", "image_url": {"url": "data:image/png;base64,!!!!"}}
    good = {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{PIXEL}"}}

    async def scenario(client, _ctx):
        first = await client.post(
            "/openai/v1/chat/completions",
            json={"model": "cam", "messages": [{"role": "user", "content": [good]}]},
        )
        before = _tree(tmp_path)
        second = await client.post(
            "/openai/v1/chat/completions",
            json={"model": "cam", "messages": [{"role": "user", "content": [good, bad]}]},
        )
        return first.status, second.status, before

    first, second, before = _run(tmp_path, scenario)
    assert (first, second) == (503, 400)
    assert any(name.endswith("image-1.jpg") for name in before), before
    assert _tree(tmp_path) == before, "the first request's folder is still what it was"


# --- the body limit of the bridge is a 413, in OpenAI's envelope -----------------


@pytest.mark.parametrize("path", ["/openai/v1/chat/completions", "/openai/v1/responses"])
def test_a_body_over_the_bridge_limit_is_413_not_a_500(tmp_path, path):
    async def scenario(client, _ctx):
        resp = await client.post(path, json={"model": "m", "messages": [{"role": "user", "content": "x" * 5000}]})
        return resp.status, await resp.json()

    status, answer = _run(tmp_path, scenario, client_max_size=1024)
    assert status == 413
    assert answer["ok"] is False
    assert answer["error"]["type"] == "invalid_request_error"
    assert answer["error"]["code"] == "request_too_large"
    assert "larger than the bridge accepts" in answer["error"]["message"]
    assert _tree(tmp_path) == []


# --- a stream that has started gets its failure inside the stream ----------------


async def _boom(*args, **kwargs):
    raise RuntimeError("the mailbox fell over")


def test_a_failure_after_the_stream_started_is_one_event_not_a_second_response(tmp_path, monkeypatch):
    monkeypatch.setattr(exchange, "await_reply", _boom)

    async def scenario(client, ctx):
        chat = await client.post("/openai/v1/chat/completions", json={**CHAT, "stream": True})
        chat_text = await chat.text()
        resp = await client.post("/openai/v1/responses", json=RESPONSES)
        return chat.status, chat_text, resp.status, await resp.text(), ctx

    chat_status, chat_text, resp_status, resp_text, ctx = _run(tmp_path, scenario)
    assert (chat_status, resp_status) == (200, 200)
    assert "HTTP/1.1" not in chat_text, "no second status line inside the body"
    assert "HTTP/1.1" not in resp_text, "no second status line inside the body"
    chat_events = _sse(chat_text)
    assert chat_events[0]["choices"][0]["delta"]["role"] == "assistant"
    assert chat_events[-1]["error"]["code"] == "bridge_error"
    assert chat_events[-1]["error"]["message"] == "RuntimeError: the mailbox fell over"
    assert len(chat_events) == 2
    resp_events = _sse(resp_text)
    assert resp_events[-1]["type"] == "response.failed"
    assert resp_events[-1]["response"]["error"] == {
        "code": "bridge_error",
        "message": "RuntimeError: the mailbox fell over",
    }
    assert {"is_error": True, "count_request": False} in ctx.records
    for name in ("andy", channels.slug_channel("gateway/h")):
        assert store.inbox_depth(tmp_path / "channels" / name) == 0, "the question was taken back"


def test_a_failure_without_a_stream_is_a_500_and_the_question_is_taken_back(tmp_path, monkeypatch):
    monkeypatch.setattr(exchange, "await_reply", _boom)

    async def scenario(client, _ctx):
        resp = await client.post("/openai/v1/chat/completions", json=CHAT)
        return resp.status, await resp.json()

    status, answer = _run(tmp_path, scenario)
    assert status == 500
    assert answer["error"]["code"] == "bridge_error"
    assert store.inbox_depth(tmp_path / "channels" / "andy") == 0
    assert store.claim_next(tmp_path / "channels" / "andy") is None


def _fail_write_number(monkeypatch, number):
    """Make the Nth write of any streamed response fail the way a closed connection does."""
    real_write = web.StreamResponse.write
    seen = {"writes": 0}

    async def write(self, data):
        seen["writes"] += 1
        if seen["writes"] == number:
            raise ConnectionResetError("Cannot write to closing transport")
        return await real_write(self, data)

    monkeypatch.setattr(web.StreamResponse, "write", write)
    return seen


def test_a_caller_that_leaves_while_the_stream_opens_does_not_leave_its_question_queued(tmp_path, monkeypatch):
    seen = _fail_write_number(monkeypatch, 1)

    async def scenario(client, _ctx):
        resp = await client.post("/openai/v1/chat/completions", json={**CHAT, "stream": True})
        return resp.status, await resp.text()

    status, text = _run(tmp_path, scenario)
    assert seen["writes"] == 1
    assert (status, text) == (200, "")
    root = tmp_path / "channels" / "andy"
    assert store.inbox_depth(root) == 0
    assert store.claim_next(root) is None, "no agent may be handed a question whose caller is gone"


def test_a_caller_that_leaves_during_a_keepalive_does_not_leave_its_question_queued(tmp_path, monkeypatch):
    """The keepalive is written from inside the wait, so its failure skips the wait's own withdrawal."""
    monkeypatch.setattr(gateway, "KEEPALIVE_S", 0.0)
    seen = _fail_write_number(monkeypatch, 2)

    async def scenario(client, _ctx):
        resp = await client.post("/openai/v1/chat/completions", json={**CHAT, "stream": True})
        return resp.status, _sse(await resp.text())

    status, events = _run(tmp_path, scenario)
    assert seen["writes"] == 2
    assert status == 200
    assert len(events) == 1
    assert events[0]["choices"][0]["delta"]["role"] == "assistant"
    root = tmp_path / "channels" / "andy"
    assert store.inbox_depth(root) == 0
    assert store.claim_next(root) is None


def test_a_stream_that_cannot_be_opened_takes_its_question_back(tmp_path, monkeypatch):
    real_prepare = web.StreamResponse.prepare

    async def refuse(self, request):
        if not isinstance(self, web.Response):  # the SSE response; a JSON answer is a web.Response
            raise ConnectionResetError("the peer is gone")
        return await real_prepare(self, request)

    monkeypatch.setattr(web.StreamResponse, "prepare", refuse)

    async def scenario(client, _ctx):
        resp = await client.post("/openai/v1/responses", json=RESPONSES)
        return resp.status, await resp.json()

    pauses = []
    real_withdraw = gateway.exchange.withdraw

    def watched(root, message_id, **kwargs):
        pauses.append(kwargs["pause"])
        return real_withdraw(root, message_id, **kwargs)

    monkeypatch.setattr(gateway.exchange, "withdraw", watched)
    status, answer = _run(tmp_path, scenario)
    # Nothing was sent yet, so this one may still be an ordinary response.
    assert status == 500
    assert answer["error"]["code"] == "bridge_error"
    root = tmp_path / "channels" / channels.slug_channel("gateway/h")
    assert store.inbox_depth(root) == 0
    assert store.claim_next(root) is None
    assert pauses == [None], "taken back on the event loop: one try at the delete, no sleep"


def test_a_question_an_agent_already_holds_is_not_taken_back(tmp_path, monkeypatch):
    """Taking back is for unclaimed messages; a claimed one stays the agent's."""

    async def claim_then_fail(root, message_id, *_rest):
        assert store.claim_next(root).id == message_id
        raise RuntimeError("after the claim")

    monkeypatch.setattr(exchange, "await_reply", claim_then_fail)

    async def scenario(client, _ctx):
        resp = await client.post("/openai/v1/chat/completions", json=CHAT)
        return resp.status

    assert _run(tmp_path, scenario) == 500
    root = tmp_path / "channels" / "andy"
    assert len(list((root / "claimed").glob("*.json"))) == 1


# --- a browser client that may read the JSON answer may read the stream ----------


def test_the_stream_carries_the_cors_headers_of_the_plain_answer(tmp_path):
    async def scenario(client, _ctx):
        stream_agent = asyncio.create_task(_agent(client, "andy", "one"))
        stream = await client.post("/openai/v1/chat/completions", json={**CHAT, "stream": True})
        await stream.text()
        await stream_agent
        plain_agent = asyncio.create_task(_agent(client, "andy", "two"))
        plain = await client.post("/openai/v1/chat/completions", json=CHAT)
        await plain.json()
        await plain_agent
        return dict(stream.headers), dict(plain.headers)

    stream, plain = _run(tmp_path, scenario, ctx_type=_CorsCtx)
    assert stream["Content-Type"].startswith("text/event-stream")
    assert stream["Cache-Control"] == "no-cache"
    for name, value in web_utils.CORS_HEADERS.items():
        assert plain[name] == value
        assert stream[name] == value, f"{name} is on the plain answer and missing from the stream"


@pytest.mark.usefixtures("no_patience")
def test_a_context_without_cors_headers_adds_none_to_the_stream(tmp_path):
    async def scenario(client, _ctx):
        resp = await client.post("/openai/v1/chat/completions", json={**CHAT, "stream": True})
        await resp.text()
        return dict(resp.headers)

    headers = _run(tmp_path, scenario)
    assert not [name for name in headers if name.lower().startswith("access-control-")]


# --- housekeeping reaches every channel -----------------------------------------


@pytest.mark.usefixtures("no_patience")
def test_each_gateway_channel_is_pruned_on_its_own_clock(tmp_path, monkeypatch):
    swept = {"claimed": [], "attachments": []}
    monkeypatch.setattr(store, "prune", lambda root: swept["claimed"].append(root.name))
    monkeypatch.setattr(exchange, "prune_attachments", lambda root: swept["attachments"].append(root.name))

    async def scenario(client, _ctx):
        for model in ("a", "a", "b", "a", "b"):
            resp = await client.post("/openai/v1/chat/completions", json={**CHAT, "model": model}, headers=QUICK)
            assert resp.status == 503

    _run(tmp_path, scenario)
    assert swept == {"claimed": ["a", "b"], "attachments": ["a", "b"]}


@pytest.mark.usefixtures("no_patience")
def test_a_gateway_channel_is_pruned_again_after_its_hour(tmp_path, monkeypatch):
    swept = []
    now = {"t": 1000.0}
    monkeypatch.setattr(store, "prune", lambda root: swept.append(root.name))
    # Only the gateway's own view of the clock: the event loop keeps the real one.
    monkeypatch.setattr(gateway, "time", types.SimpleNamespace(monotonic=lambda: now["t"], time=time.time))

    async def scenario(client, _ctx):
        for step in (0.0, gateway.PRUNE_EVERY_S - 1.0, 1.0):
            now["t"] += step
            await client.post("/openai/v1/chat/completions", json={**CHAT, "model": "a"}, headers=QUICK)

    _run(tmp_path, scenario)
    assert swept == ["a", "a"]


@pytest.mark.usefixtures("no_patience")
def test_a_failing_sweep_does_not_fail_the_request(tmp_path, monkeypatch):
    def broken(root):
        raise OSError("disk says no")

    monkeypatch.setattr(store, "prune", broken)

    async def scenario(client, _ctx):
        resp = await client.post("/openai/v1/chat/completions", json=CHAT, headers=QUICK)
        return resp.status

    assert _run(tmp_path, scenario) == 503


def test_each_operator_channel_is_pruned_on_its_own_clock(tmp_path, monkeypatch):
    swept = []
    monkeypatch.setattr(store, "prune", lambda root: swept.append(root.name))

    async def scenario(client, _ctx):
        for channel in ("a", "a", "b", "", "a", "b", ""):
            payload = {"body": "note", "channel": channel} if channel else {"body": "note"}
            resp = await client.post("/v1/relay/send", json=payload)
            assert resp.status == 200

    _run(tmp_path, scenario)
    assert swept == ["a", "b", tmp_path.name]


# --- an answer may be as long as the question was allowed to be ------------------


def test_a_gateway_answer_over_64k_reaches_the_caller_whole(tmp_path):
    long_answer = "я" * 40_000  # 80 000 bytes of UTF-8, over the 64 KiB an operator reply may have
    seen = []

    async def scenario(client, _ctx):
        agent = asyncio.create_task(_agent(client, "andy", long_answer, _Reply(seen=seen)))
        resp = await client.post("/openai/v1/chat/completions", json=CHAT)
        await agent
        return resp.status, await resp.json()

    status, answer = _run(tmp_path, scenario)
    assert len(long_answer.encode()) > store.MAX_BODY_BYTES
    assert status == 200
    assert answer["choices"][0]["message"]["content"] == long_answer
    assert seen[0]["meta"]["reply_max_bytes"] == gateway.MAX_PROMPT_BYTES


def test_a_gateway_answer_over_the_prompt_limit_is_refused_to_the_agent_with_the_number(tmp_path):
    # The caller is answered as soon as the short reply lands, so its patience only
    # bounds a broken run. One second was too little for a Windows runner to take
    # the 1 MiB body that comes first: the caller got 504 before the reply.
    patient = {"X-Relay-Timeout": "60"}

    async def scenario(client, _ctx):
        asked = asyncio.create_task(client.post("/openai/v1/chat/completions", json=CHAT, headers=patient))
        for _ in range(200):
            message = (await (await client.get("/v1/relay/poll", params={"channel": "andy", "wait": "0"})).json())[
                "message"
            ]
            if message:
                break
            await asyncio.sleep(0.01)
        too_long = await client.post(
            "/v1/relay/reply",
            json={"channel": "andy", "in_reply_to": message["id"], "body": "x" * (gateway.MAX_PROMPT_BYTES + 1)},
        )
        short = {"channel": "andy", "in_reply_to": message["id"], "body": "ok"}
        fits = await client.post("/v1/relay/reply", json=short)
        resp = await asked
        return too_long.status, await too_long.json(), fits.status, resp.status, await resp.json()

    # The bridge takes 50 MiB bodies; the bare test app would stop this one at aiohttp's 1 MiB default.
    too_long, refusal, fits, status, answer = _run(tmp_path, scenario, client_max_size=4 * 1024 * 1024)
    assert too_long == 400
    assert refusal["error"] == f"reply is {gateway.MAX_PROMPT_BYTES + 1} bytes; cap is {gateway.MAX_PROMPT_BYTES}"
    assert (fits, status) == (200, 200)
    assert answer["choices"][0]["message"]["content"] == "ok"


def test_an_operator_message_still_gets_the_64k_reply_cap(tmp_path):
    async def scenario(client, _ctx):
        sent = await (await client.post("/v1/relay/send", json={"body": "note"})).json()
        await client.get("/v1/relay/poll", params={"wait": "0"})
        resp = await client.post(
            "/v1/relay/reply", json={"in_reply_to": sent["id"], "body": "x" * (store.MAX_BODY_BYTES + 1)}
        )
        return resp.status, await resp.json()

    status, answer = _run(tmp_path, scenario)
    assert status == 400
    assert answer["error"] == f"reply is {store.MAX_BODY_BYTES + 1} bytes; cap is {store.MAX_BODY_BYTES}"


# --- what the agent posts is checked while it can still fix it -------------------


@pytest.mark.parametrize("fmt_value", [0, False, True, ["json"], {"a": 1}])
def test_a_reply_format_that_is_not_a_name_is_a_400(tmp_path, fmt_value):
    async def scenario(client, _ctx):
        sent = await (await client.post("/v1/relay/send", json={"body": "note"})).json()
        await client.get("/v1/relay/poll", params={"wait": "0"})
        resp = await client.post("/v1/relay/reply", json={"in_reply_to": sent["id"], "body": "ok", "format": fmt_value})
        replies = await (await client.get("/v1/relay/replies", params={"in_reply_to": sent["id"]})).json()
        return resp.status, await resp.json(), replies["replies"]

    status, answer, replies = _run(tmp_path, scenario)
    assert status == 400
    assert answer["error"] == "format must be one of text, json"
    assert replies == [], "a refused reply is not stored"


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ('"{\\"v\\": NaN}"', "tool call arguments are not valid JSON: NaN is not a JSON value"),
        ('{"v": Infinity}', "a json reply must be valid JSON: Infinity is not a JSON value"),
        ('{"v": -Infinity}', "a json reply must be valid JSON: -Infinity is not a JSON value"),
    ],
)
def test_tool_arguments_with_a_non_finite_number_are_a_400_at_the_reply_route(tmp_path, arguments, reason):
    """The agent is told while it can still fix it; nothing is stored for the caller to choke on."""
    body = '{"tool_calls": [{"name": "f", "arguments": ' + arguments + "}]}"

    async def scenario(client, _ctx):
        sent = await (await client.post("/v1/relay/send", json={"body": "note"})).json()
        await client.get("/v1/relay/poll", params={"wait": "0"})
        resp = await client.post("/v1/relay/reply", json={"in_reply_to": sent["id"], "body": body, "format": "json"})
        replies = await (await client.get("/v1/relay/replies", params={"in_reply_to": sent["id"]})).json()
        return resp.status, await resp.json(), replies["replies"]

    status, answer, replies = _run(tmp_path, scenario)
    assert status == 400
    assert answer["error"] == reason
    assert replies == []


def test_a_json_reply_nested_too_deeply_is_a_400_not_a_500(tmp_path):
    body = '{"content": "ok", "ignored": ' + "[" * 200_000 + "]" * 200_000 + "}"

    async def scenario(client, _ctx):
        question = {"body": "note", "meta": {"reply_max_bytes": 10**9}}
        sent = await (await client.post("/v1/relay/send", json=question)).json()
        await client.get("/v1/relay/poll", params={"wait": "0"})
        resp = await client.post("/v1/relay/reply", json={"in_reply_to": sent["id"], "body": body, "format": "json"})
        return resp.status, await resp.json()

    status, answer = _run(tmp_path, scenario)
    assert status == 400
    assert answer["error"] == "a json reply must be valid JSON: it is nested too deeply"
