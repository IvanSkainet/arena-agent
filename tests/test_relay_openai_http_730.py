"""
The OpenAI-compatible gateway over HTTP (#730).

A real aiohttp app with the real handlers and store; the "agent" is a
coroutine that uses the relay endpoints the way a live session would.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from arena.relay import channels, exchange, handlers as relay_handlers, openai_handlers as gateway, store

PIXEL = "/9j/4AAQ"


class _Ctx:
    def __init__(self, root: Path):
        self._root = root
        self.audits: list[dict] = []
        self.records: list[dict] = []
        self.deny: web.Response | None = None
        self.executor = None

    def relay_root(self):
        return self._root

    def require_auth(self, request):
        return self.deny

    def record_request(self, *args, **kwargs):
        self.records.append(kwargs)

    def audit(self, entry):
        self.audits.append(entry)

    def cors_json_response(self, payload, status=200):
        return web.json_response(payload, status=status)


def _app(ctx: _Ctx) -> web.Application:
    app = web.Application()
    openai = gateway.make_openai_handlers(ctx)
    relay = relay_handlers.make_relay_handlers(ctx)
    app.router.add_get("/openai/v1/models", openai.models)
    app.router.add_post("/openai/v1/chat/completions", openai.chat_completions)
    app.router.add_post("/openai/v1/responses", openai.responses)
    app.router.add_post("/openai/v1/embeddings", openai.embeddings)
    app.router.add_get("/v1/relay/poll", relay.relay_poll)
    app.router.add_post("/v1/relay/reply", relay.relay_reply)
    app.router.add_post("/v1/relay/send", relay.relay_send)
    app.router.add_get("/v1/relay/replies", relay.relay_replies)
    app.router.add_get("/v1/relay/status", relay.relay_status)
    return app


@dataclass
class _Reply:
    """How the fake agent answers: the reply format, and a list to record requests in."""

    fmt: str | None = None
    seen: list | None = None


async def _agent(client, channel, body, reply=_Reply()):
    """Poll one request from the channel and answer it."""
    for _ in range(100):
        resp = await client.get("/v1/relay/poll", params={"channel": channel, "wait": "0"})
        message = (await resp.json())["message"]
        if message:
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("no request reached the channel")
    if reply.seen is not None:
        reply.seen.append(message)
    payload = {"channel": channel, "in_reply_to": message["id"], "body": body}
    if reply.fmt:
        payload["format"] = reply.fmt
    resp = await client.post("/v1/relay/reply", json=payload)
    assert resp.status == 200, await resp.text()


def _run(tmp_path, scenario, **patches):
    ctx = _Ctx(tmp_path)

    async def main():
        async with TestClient(TestServer(_app(ctx))) as client:
            return await scenario(client, ctx)

    return asyncio.run(main())


def _sse(text: str) -> list:
    out = []
    for block in text.strip().split("\n\n"):
        data = [line[6:] for line in block.split("\n") if line.startswith("data: ")]
        if data:
            out.append(data[0] if data[0] == "[DONE]" else json.loads(data[0]))
    return out


CHAT = {"model": "Andy", "messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": "привет"}]}


def test_chat_round_trip(tmp_path):
    async def scenario(client, ctx):
        seen = []
        agent = asyncio.create_task(_agent(client, "andy", "Привет!", _Reply(seen=seen)))
        resp = await client.post("/openai/v1/chat/completions", json=CHAT)
        await agent
        return resp.status, await resp.json(), seen[0], ctx

    status, body, message, ctx = _run(tmp_path, scenario)
    assert status == 200
    assert body["object"] == "chat.completion"
    assert body["model"] == "Andy"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "Привет!"}
    assert body["choices"][0]["finish_reason"] == "stop"
    assert message["sender"] == "openai:andy"
    assert message["meta"]["kind"] == "openai.chat"
    assert message["meta"]["channel"] == "andy"
    assert message["meta"]["stream"] is False
    assert message["meta"]["tools"] == [] and message["meta"]["images"] == []
    assert "## system\nbe brief\n\n## user\nпривет" in message["body"]
    saved = json.loads(Path(message["meta"]["request_path"]).read_text(encoding="utf-8"))
    assert saved == CHAT
    assert Path(message["meta"]["request_path"]).parent.parent == tmp_path / "channels" / "andy" / "requests"
    audit = [a for a in ctx.audits if a["type"] == "relay.openai"]
    assert audit == [
        {
            "type": "relay.openai",
            "kind": "openai.chat",
            "channel": "andy",
            "id": message["id"],
            "status": "replied",
            "waited_s": audit[0]["waited_s"],
        }
    ]
    assert ctx.records[0] == {}


def test_image_is_written_next_to_the_request(tmp_path):
    async def scenario(client, ctx):
        seen = []
        agent = asyncio.create_task(_agent(client, "eye", "a tree", _Reply(seen=seen)))
        resp = await client.post(
            "/openai/v1/chat/completions",
            json={
                "model": "eye",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "look"},
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{PIXEL}"}},
                        ],
                    }
                ],
            },
        )
        await agent
        return resp.status, seen[0]

    status, message = _run(tmp_path, scenario)
    assert status == 200
    image = Path(message["meta"]["images"][0])
    assert image.name == "image-1.jpg"
    assert image.read_bytes() == b"\xff\xd8\xff\xe0\x00\x10"
    assert f"[image: {image}]" in message["body"]
    saved = Path(message["meta"]["request_path"]).read_text(encoding="utf-8")
    assert PIXEL not in saved and "inline image" in saved


def test_chat_stream(tmp_path):
    async def scenario(client, ctx):
        agent = asyncio.create_task(_agent(client, "andy", "по частям"))
        resp = await client.post(
            "/openai/v1/chat/completions", json={**CHAT, "stream": True, "stream_options": {"include_usage": True}}
        )
        text = await resp.text()
        await agent
        return resp.status, resp.headers["Content-Type"], text

    status, ctype, text = _run(tmp_path, scenario)
    assert status == 200
    assert ctype.startswith("text/event-stream")
    events = _sse(text)
    assert events[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    assert events[1]["choices"][0]["delta"] == {"content": "по частям"}
    assert events[2]["choices"][0]["finish_reason"] == "stop"
    assert events[3]["usage"]["total_tokens"] == 0
    assert events[-1] == "[DONE]"
    assert len(events) == 5


RESPONSES = {
    "model": "gateway/h",
    "stream": True,
    "instructions": "sys",
    "tools": [{"type": "function", "name": "go_to", "parameters": {}}],
    "input": [{"role": "user", "content": [{"type": "input_text", "text": "obs"}]}],
}
STRUCTURED = json.dumps({"content": "иду", "tool_calls": [{"name": "go_to", "arguments": {"x": 1}, "id": "c1"}]})


def test_responses_stream_with_tool_call(tmp_path):
    async def scenario(client, ctx):
        seen = []
        lane = channels.slug_channel(RESPONSES["model"])
        assert lane != "h", "a qualified model id must not share a mailbox with the bare leaf"
        agent = asyncio.create_task(_agent(client, lane, STRUCTURED, _Reply("json", seen)))
        resp = await client.post("/openai/v1/responses", json=RESPONSES)
        text = await resp.text()
        await agent
        return resp.status, text, seen[0]

    status, text, message = _run(tmp_path, scenario)
    assert status == 200
    assert message["meta"]["kind"] == "openai.responses"
    assert message["meta"]["tools"] == ["go_to"]
    assert "# tools: go_to" in message["body"]
    events = _sse(text)
    assert [e["sequence_number"] for e in events] == list(range(len(events)))
    kinds = [e["type"] for e in events]
    assert kinds[:2] == ["response.created", "response.in_progress"]
    assert kinds[-1] == "response.completed"
    assert "event: response.created\ndata: " in text
    call = next(e for e in events if e["type"] == "response.function_call_arguments.done")
    assert json.loads(call["arguments"]) == {"x": 1}
    output = events[-1]["response"]["output"]
    assert [item["type"] for item in output] == ["message", "function_call"]
    assert output[1]["call_id"] == "c1" and output[1]["name"] == "go_to"


def test_responses_without_stream_returns_the_object(tmp_path):
    async def scenario(client, ctx):
        agent = asyncio.create_task(_agent(client, "h", "text only"))
        resp = await client.post("/openai/v1/responses", json={"model": "h", "input": "hello"})
        await agent
        return resp.status, await resp.json()

    status, body = _run(tmp_path, scenario)
    assert status == 200
    assert body["object"] == "response" and body["status"] == "completed"
    assert body["output"][0]["content"][0]["text"] == "text only"


def test_no_agent_is_503_with_retry_after_and_the_message_is_withdrawn(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "ABSENT_GRACE_S", 0.3)
    monkeypatch.setattr(gateway, "NO_LISTENER_GRACE_S", 0.3)

    async def scenario(client, ctx):
        resp = await client.post("/openai/v1/chat/completions", json=CHAT)
        return resp.status, dict(resp.headers), await resp.json(), ctx

    status, headers, body, ctx = _run(tmp_path, scenario)
    assert status == 503
    assert headers["Retry-After"] == "15"
    assert "x-should-retry" not in headers
    assert body["error"]["code"] == "agent_unavailable"
    assert body["error"]["type"] == "server_error"
    assert "relay channel 'andy'" in body["error"]["message"]
    assert store.inbox_depth(tmp_path / "channels" / "andy") == 0
    assert ctx.audits[-1]["status"] == "agent_unavailable"


# A body that is valid JSON but not an object, and the five words that name
# it. Same list as tests/test_json_object_body_contract_259.py: what is being
# pinned here is that the gateway's OpenAI-shaped 400 carries the field, not
# that the helper produces it.
BAD_BODIES = (("false", "boolean"), ("[]", "array"), ('"x"', "string"), ("null", "null"), ("1", "number"))


@pytest.mark.parametrize(("raw", "word"), BAD_BODIES)
def test_a_body_of_the_wrong_shape_names_its_type_in_the_openai_envelope(tmp_path, raw, word):
    """
    The rule is #259's, the envelope is #730's (#259 on this wire).

    Before this, `POST /openai/v1/chat/completions -d false` answered
    `400 invalid json: Expecting value: line 1 column 1 (char 0)` -- the
    parser's own exception text reflected back, and no type named, while the
    other twenty-odd documented endpoints said exactly what to fix.
    """

    async def scenario(client, ctx):
        resp = await client.post("/openai/v1/chat/completions", data=raw, headers={"Content-Type": "application/json"})
        return resp.status, await resp.json(), ctx

    status, body, ctx = _run(tmp_path, scenario)
    assert status == 400
    assert body["ok"] is False
    assert body["received"] == word
    assert body["error"]["type"] == "invalid_request_error"
    assert body["error"]["code"] == "invalid_json"
    assert word in body["error"]["message"]
    # Nothing reached the queue, so nothing was audited and no channel
    # directory was made for a request that never existed.
    assert ctx.audits == []
    assert not (tmp_path / "channels").exists()


def test_a_body_that_is_not_json_at_all_is_refused_without_inventing_a_type(tmp_path):
    """
    No parse, no type to name: `received` is absent, not a guess at null.

    The document says the same thing by leaving the field out of `required`,
    which is the half of #259 that a client can act on.
    """

    async def scenario(client, ctx):
        resp = await client.post(
            "/openai/v1/responses", data="not json at all", headers={"Content-Type": "application/json"}
        )
        return resp.status, await resp.json()

    status, body = _run(tmp_path, scenario)
    assert status == 400
    assert "received" not in body
    assert body["error"]["message"] == "request body must be valid JSON"
    assert body["error"]["code"] == "invalid_json"


def test_a_channel_nobody_ever_polled_is_not_held_open_for_the_full_grace(tmp_path, monkeypatch):
    """
    Patience is for a race, not for an empty room.

    ABSENT_GRACE_S covers an agent that polls every few seconds and so claims
    the message late. On a channel with no poll at all nothing is going to
    claim it, and the wait is actively harmful: the plain wire cannot send a
    byte before it knows the status, so a client whose read timeout is
    shorter than the grace gets a socket error instead of the 503 that tells
    it to start a session and come back.
    """
    monkeypatch.setattr(gateway, "ABSENT_GRACE_S", 30.0)
    monkeypatch.setattr(gateway, "NO_LISTENER_GRACE_S", 0.2)

    async def scenario(client, ctx):
        resp = await client.post("/openai/v1/chat/completions", json=CHAT)
        return resp.status, ctx.audits[-1]["waited_s"], store.inbox_depth(tmp_path / "channels" / "andy")

    status, waited, depth = _run(tmp_path, scenario)
    assert status == 503
    assert waited < 1.0, f"held the connection {waited}s for a channel with no listener"
    assert depth == 0, "the doomed message was left in the inbox"


def test_a_channel_with_a_listener_still_waits_out_the_grace(tmp_path, monkeypatch):
    """The other half: a fresh heartbeat buys the late claim its time."""
    monkeypatch.setattr(gateway, "ABSENT_GRACE_S", 3.0)
    monkeypatch.setattr(gateway, "NO_LISTENER_GRACE_S", 0.2)

    async def scenario(client, ctx):
        # One idle poll is all a listener is: it says an agent is out there,
        # not that it has claimed anything yet.
        await client.get("/v1/relay/poll", params={"channel": "andy", "wait": "0"})

        async def late_agent():
            await asyncio.sleep(0.6)  # past the short grace, well inside the real one
            await _agent(client, "andy", "late but answered")

        agent = asyncio.create_task(late_agent())
        resp = await client.post("/openai/v1/chat/completions", json=CHAT)
        await agent
        return resp.status, await resp.json()

    status, body = _run(tmp_path, scenario)
    assert status == 200
    assert body["choices"][0]["message"]["content"] == "late but answered"


def test_slow_agent_is_504_and_tells_the_sdk_not_to_retry(tmp_path):
    async def scenario(client, ctx):
        async def claim_only():
            for _ in range(100):
                resp = await client.get("/v1/relay/poll", params={"channel": "andy", "wait": "0"})
                if (await resp.json())["message"]:
                    return
                await asyncio.sleep(0.02)

        agent = asyncio.create_task(claim_only())
        resp = await client.post("/openai/v1/chat/completions", json=CHAT, headers={"X-Relay-Timeout": "1"})
        await agent
        return resp.status, dict(resp.headers), await resp.json()

    status, headers, body = _run(tmp_path, scenario)
    assert status == 504
    assert headers["x-should-retry"] == "false"
    assert "Retry-After" not in headers
    assert body["error"]["code"] == "agent_timeout"
    assert "within 1 s" in body["error"]["message"]


def test_a_short_timeout_on_a_channel_nobody_polls_is_still_a_503(tmp_path):
    """
    The fuzz gate's case, end to end.

    Schemathesis sent `X-Relay-Timeout: 1` with `{"messages": [{}]}` to an
    unpolled channel and got `504 agent_timeout` -- a code the caller is told
    not to retry, for a session that was never there. The 503 with
    `Retry-After` is the answer that helps.
    """

    async def scenario(client, ctx):
        resp = await client.post(
            "/openai/v1/chat/completions", json={"messages": [{}]}, headers={"X-Relay-Timeout": "1"}
        )
        return resp.status, dict(resp.headers), await resp.json(), ctx.audits[-1]["status"]

    status, headers, body, audit = _run(tmp_path, scenario)
    assert status == 503
    assert headers["Retry-After"] == "15"
    assert "x-should-retry" not in headers
    assert body["error"]["code"] == "agent_unavailable"
    assert audit == "agent_unavailable"


def test_stream_failure_is_reported_inside_the_stream(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "ABSENT_GRACE_S", 0.3)
    monkeypatch.setattr(gateway, "NO_LISTENER_GRACE_S", 0.3)

    async def scenario(client, ctx):
        chat = await client.post("/openai/v1/chat/completions", json={**CHAT, "stream": True})
        resp = await client.post("/openai/v1/responses", json=RESPONSES)
        return chat.status, _sse(await chat.text()), resp.status, _sse(await resp.text())

    chat_status, chat_events, resp_status, resp_events = _run(tmp_path, scenario)
    assert chat_status == 200 and resp_status == 200, "headers were sent before the outcome was known"
    assert chat_events[-1]["error"]["code"] == "agent_unavailable"
    assert "[DONE]" not in chat_events
    assert resp_events[-1]["type"] == "response.failed"
    assert resp_events[-1]["response"]["error"]["code"] == "agent_unavailable"
    assert resp_events[-1]["sequence_number"] == 2


def test_agent_may_decline_with_its_own_status(tmp_path):
    async def scenario(client, ctx):
        declined = json.dumps({"error": {"message": "not now", "status": 429}})
        agent = asyncio.create_task(_agent(client, "andy", declined, _Reply("json")))
        resp = await client.post("/openai/v1/chat/completions", json=CHAT)
        await agent
        return resp.status, dict(resp.headers), await resp.json()

    status, headers, body = _run(tmp_path, scenario)
    assert status == 429
    assert headers["x-should-retry"] == "false"
    assert body["error"] == {"message": "not now", "type": "server_error", "param": None, "code": "agent_declined"}


def test_malformed_structured_reply_is_refused_to_the_agent(tmp_path):
    async def scenario(client, ctx):
        msg = store.send_message(tmp_path / "channels" / "andy", "q")
        bad = await client.post(
            "/v1/relay/reply",
            json={"channel": "andy", "in_reply_to": msg.id, "body": '{"tool_calls": [{}]}', "format": "json"},
        )
        unknown = await client.post(
            "/v1/relay/reply", json={"channel": "andy", "in_reply_to": msg.id, "body": "x", "format": "yaml"}
        )
        good = await client.post(
            "/v1/relay/reply",
            json={"channel": "andy", "in_reply_to": msg.id, "body": '{"content": "ok"}', "format": "json"},
        )
        replies = store.read_replies(tmp_path / "channels" / "andy", in_reply_to=msg.id)
        return bad.status, await bad.json(), unknown.status, good.status, replies

    bad_status, bad_body, unknown_status, good_status, replies = _run(tmp_path, scenario)
    assert bad_status == 400 and "non-empty 'name'" in bad_body["error"]
    assert unknown_status == 400
    assert good_status == 200
    assert len(replies) == 1
    assert replies[0].meta == {"format": "json", "in_reply_to": replies[0].meta["in_reply_to"]}


def test_plain_reply_carries_no_format_marker(tmp_path):
    async def scenario(client, ctx):
        msg = store.send_message(tmp_path, "q")
        await client.post("/v1/relay/reply", json={"in_reply_to": msg.id, "body": '{"content": "x"}'})
        return store.read_replies(tmp_path, in_reply_to=msg.id)[0].meta, msg.id

    meta, message_id = _run(tmp_path, scenario)
    assert meta == {"in_reply_to": message_id}


@pytest.mark.parametrize(
    ("path", "payload", "code"),
    [
        ("/openai/v1/chat/completions", {"model": "x"}, "invalid_request_error"),
        ("/openai/v1/responses", {"model": "x"}, "invalid_request_error"),
    ],
)
def test_bad_requests_get_openai_shaped_400(tmp_path, path, payload, code):
    async def scenario(client, ctx):
        resp = await client.post(path, json=payload)
        raw = await client.post(path, data=b"{not json", headers={"Content-Type": "application/json"})
        return resp.status, await resp.json(), raw.status, await raw.json()

    status, body, raw_status, raw_body = _run(tmp_path, scenario)
    assert status == 400 and body["error"]["code"] == code
    assert body["error"]["type"] == "invalid_request_error"
    assert raw_status == 400 and raw_body["error"]["code"] == "invalid_json"
    assert store.inbox_depth(tmp_path / "channels" / "x") == 0


def test_oversized_prompt_is_413_context_length(tmp_path, monkeypatch):
    monkeypatch.setattr(gateway, "MAX_PROMPT_BYTES", 2000)

    async def scenario(client, ctx):
        resp = await client.post(
            "/openai/v1/chat/completions", json={"model": "big", "messages": [{"role": "user", "content": "x" * 3000}]}
        )
        return resp.status, await resp.json()

    status, body = _run(tmp_path, scenario)
    assert status == 413
    assert body["error"]["code"] == "context_length_exceeded"
    assert store.inbox_depth(tmp_path / "channels" / "big") == 0


def test_embeddings_are_refused_honestly(tmp_path):
    async def scenario(client, ctx):
        resp = await client.post("/openai/v1/embeddings", json={"input": "x", "model": "m"})
        return resp.status, dict(resp.headers), await resp.json()

    status, headers, body = _run(tmp_path, scenario)
    assert status == 501
    assert headers["x-should-retry"] == "false"
    assert body["error"]["code"] == "embeddings_unsupported"
    assert "cannot produce vectors" in body["error"]["message"]


def test_models_lists_channels_or_a_default(tmp_path):
    async def scenario(client, ctx):
        empty = await (await client.get("/openai/v1/models")).json()
        store.send_message(tmp_path / "channels" / "zeta", "x")
        store.send_message(tmp_path / "channels" / "alpha", "x")
        filled = await (await client.get("/openai/v1/models")).json()
        return empty, filled

    empty, filled = _run(tmp_path, scenario)
    assert [m["id"] for m in empty["data"]] == ["agent"]
    assert [m["id"] for m in filled["data"]] == ["alpha", "zeta"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/openai/v1/models"),
        ("post", "/openai/v1/chat/completions"),
        ("post", "/openai/v1/responses"),
        ("post", "/openai/v1/embeddings"),
    ],
)
def test_every_endpoint_requires_the_token_and_answers_in_openai_shape(tmp_path, method, path):
    async def scenario(client, ctx):
        ctx.deny = web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        resp = await getattr(client, method)(path, **({"json": CHAT} if method == "post" else {}))
        return resp.status, await resp.json(), ctx.records, list(tmp_path.iterdir())

    status, body, records, files = _run(tmp_path, scenario)
    assert status == 401
    assert body["error"]["type"] == "authentication_error"
    assert body["error"]["code"] == "invalid_api_key"
    assert records == [], "a refused request is not counted as served"
    assert files == [], "nothing is written for an unauthenticated caller"


def test_auth_lockout_keeps_its_status_and_retry_after(tmp_path):
    async def scenario(client, ctx):
        ctx.deny = web.json_response({"ok": False}, status=429, headers={"Retry-After": "60"})
        resp = await client.get("/openai/v1/models")
        return resp.status, resp.headers["Retry-After"], await resp.json()

    status, retry, body = _run(tmp_path, scenario)
    assert (status, retry) == (429, "60")
    assert body["error"]["type"] == "rate_limit_error"
    assert body["error"]["code"] == "rate_limit_exceeded"


def test_model_label_picks_the_channel_and_missing_model_uses_agent(tmp_path):
    async def scenario(client, ctx):
        lane = channels.slug_channel("openai/GPT-5.4-mini")
        assert lane.startswith("gpt-5-4-mini-"), lane
        first = asyncio.create_task(_agent(client, lane, "one"))
        resp_one = await client.post(
            "/openai/v1/chat/completions",
            json={"model": "openai/GPT-5.4-mini", "messages": [{"role": "user", "content": "x"}]},
        )
        await first
        second = asyncio.create_task(_agent(client, "agent", "two"))
        resp_two = await client.post(
            "/openai/v1/chat/completions", json={"messages": [{"role": "user", "content": "x"}]}
        )
        await second
        return (await resp_one.json())["choices"][0]["message"]["content"], (await resp_two.json())["choices"][0][
            "message"
        ]["content"]

    assert _run(tmp_path, scenario) == ("one", "two")


def test_relay_channel_parameter_on_the_native_endpoints(tmp_path):
    async def scenario(client, ctx):
        sent = await client.post("/v1/relay/send", json={"channel": "side", "body": "note"})
        sent_id = (await sent.json())["id"]
        root_poll = await (await client.get("/v1/relay/poll", params={"wait": "0"})).json()
        side_poll = await (await client.get("/v1/relay/poll", params={"wait": "0", "channel": "side"})).json()
        await client.post("/v1/relay/reply", json={"channel": "side", "in_reply_to": sent_id, "body": "ack"})
        root_replies = await (await client.get("/v1/relay/replies", params={"in_reply_to": sent_id})).json()
        side_replies = await (
            await client.get("/v1/relay/replies", params={"in_reply_to": sent_id, "channel": "side"})
        ).json()
        status = await (await client.get("/v1/relay/status", params={"channel": "side"})).json()
        bad = [
            await client.get("/v1/relay/poll", params={"channel": "../x", "wait": "0"}),
            await client.get("/v1/relay/replies", params={"channel": "../x"}),
            await client.get("/v1/relay/status", params={"channel": "a/b"}),
            await client.post("/v1/relay/send", json={"channel": "..", "body": "x"}),
            await client.post("/v1/relay/reply", json={"channel": "A B", "in_reply_to": sent_id, "body": "x"}),
        ]
        return root_poll, side_poll, root_replies, side_replies, status, [r.status for r in bad]

    root_poll, side_poll, root_replies, side_replies, status, bad = _run(tmp_path, scenario)
    assert root_poll["message"] is None
    assert side_poll["message"]["body"] == "note"
    assert root_replies["replies"] == []
    assert [r["body"] for r in side_replies["replies"]] == ["ack"]
    assert status["channels"] == ["side"]
    assert status["agent_polling"] is True
    assert bad == [400, 400, 400, 400, 400]
    assert not (tmp_path.parent / "x").exists()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 300.0),
        ("", 300.0),
        ("abc", 300.0),
        ("nan", 300.0),
        ("0", 1.0),
        ("-5", 1.0),
        ("1", 1.0),
        ("42.5", 42.5),
        ("900", 900.0),
        ("901", 900.0),
        ("1e9", 900.0),
    ],
)
def test_timeout_header_is_clamped(raw, expected):
    assert gateway.clamp_timeout(raw) == expected


def test_constants_that_clients_depend_on():
    assert gateway.TIMEOUT_HEADER == "X-Relay-Timeout"
    assert gateway.NO_RETRY == {"x-should-retry": "false"}
    assert gateway.MAX_PROMPT_BYTES == 1024 * 1024
    assert (gateway.DEFAULT_TIMEOUT_S, gateway.ABSENT_GRACE_S, gateway.KEEPALIVE_S) == (300.0, 20.0, 10.0)
    # Shorter than the 10 s read timeout a plain client brings with
    # it: the streamed wire can keep one alive with comments, the
    # plain wire cannot, because its status is not known yet.
    assert gateway.NO_LISTENER_GRACE_S < gateway.KEEPALIVE_S
    assert exchange.ATTACHMENTS_DIR == "requests"


def test_routes_are_registered_for_the_auth_audit():
    repo = Path(__file__).resolve().parents[1]
    registry = (repo / "arena" / "route_registry" / "registry.py").read_text(encoding="utf-8")
    for name in (
        "handle_v1_openai_models",
        "handle_v1_openai_chat_completions",
        "handle_v1_openai_responses",
        "handle_v1_openai_embeddings",
    ):
        assert name in registry, f"{name} missing from the auth-audited registry"
