"""The relay MCP tools take a channel, and `relay.reply` takes a format (#855).

Found on a running bridge on 2026-12-18: a program waited on
`/openai/v1/chat/completions` with `model: "agent"`, a session called
`relay.check {"wait": 10}`, and the program got `503 agent_unavailable`. The
tools read the operator mailbox and nothing else, so a session that has only
MCP could not answer a gateway request at all. `relay.check {"channel": "x"}`
was accepted, the argument was ignored, and the answer came from the
operator mailbox.
"""

from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from arena.mcp import tool_relay as R
from arena.relay import channels, openai_handlers as gateway, store


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "relay"


@pytest.fixture
def ctx(root: Path) -> types.SimpleNamespace:
    return types.SimpleNamespace(relay_root=lambda: root)


def _call(ctx, name: str, **arguments) -> dict:
    result = R.handle_relay_tool(name, arguments, ctx=ctx)
    assert result is not None
    return result


def _text(result: dict) -> str:
    return result["content"][0]["text"]


def _queue(root: Path, channel: str, body: str) -> store.RelayMessage:
    return store.send_message(channels.channel_root(root, channel), body, store.Envelope(sender="operator"))


def _usual(tool: str) -> dict:
    """Arguments the tool has, with values that would pass on an existing message."""
    values = {"body": "b", "in_reply_to": "0" * 12, "message_id": "0" * 12}
    return {key: value for key, value in values.items() if key in R._accepted_arguments(tool)}


def _claimed_id(text: str) -> str:
    return text.split("(id ", 1)[1].split(",", 1)[0]


# --------------------------------------------------------------------
# A channel is a separate mailbox for every tool.
# --------------------------------------------------------------------


def test_check_takes_from_the_named_channel_and_leaves_the_operator_mailbox_alone(ctx, root):
    _queue(root, "", "for the operator's session")
    _queue(root, "bot", "for the bot's session")
    text = _text(_call(ctx, "relay.check", channel="bot"))
    assert "for the bot's session" in text
    assert "for the operator's session" not in text
    assert store.inbox_depth(root) == 1
    assert not store.inbox_depth(channels.channel_root(root, "bot"))


def test_check_without_a_channel_does_not_see_a_channel(ctx, root):
    _queue(root, "bot", "for the bot's session")
    assert _text(_call(ctx, "relay.check")) == "No operator messages waiting."
    assert store.inbox_depth(channels.channel_root(root, "bot")) == 1


@pytest.mark.parametrize("value", [0, False, 7, ["bot"], {"name": "bot"}])
def test_a_channel_that_is_not_a_string_is_refused_and_claims_nothing(ctx, root, value):
    _queue(root, "", "for the operator")
    result = _call(ctx, "relay.check", channel=value)
    assert result.get("isError") is True
    assert _text(result) == f"ERROR: channel must be a string, not {type(value).__name__}"
    assert store.inbox_depth(root) == 1


def test_unfinished_work_on_a_channel_is_pointed_at_with_the_channel(ctx, root):
    _queue(root, "bot", "long job")
    _call(ctx, "relay.check", channel="bot")
    text = _text(_call(ctx, "relay.check", channel="bot"))
    assert 'call relay.status(channel="bot"), then relay.resume(channel="bot") after' in text
    _queue(root, "", "operator job")
    _call(ctx, "relay.check")
    assert "call relay.status, then relay.resume after" in _text(_call(ctx, "relay.check"))


def test_nothing_to_resume_on_a_channel_points_at_its_status(ctx, root):
    assert 'Call relay.status(channel="bot") before' in _text(_call(ctx, "relay.resume", channel="bot"))
    assert "Call relay.status before" in _text(_call(ctx, "relay.resume"))


def test_the_six_relay_tools_are_the_ones_listed():
    assert sorted(R.RELAY_TOOL_NAMES) == [
        "relay.busy",
        "relay.check",
        "relay.reply",
        "relay.resume",
        "relay.send",
        "relay.status",
    ]


@pytest.mark.parametrize("tool", sorted(R.RELAY_TOOL_NAMES))
def test_every_relay_tool_has_a_handler(ctx, root, tool):
    assert R.handle_relay_tool(tool, {"not_an_argument": 1}, ctx=ctx) is not None


def test_a_name_that_is_not_a_relay_tool_is_left_to_the_next_handler(ctx, root):
    assert R.handle_relay_tool("relay.nothing", {}, ctx=ctx) is None


def test_an_empty_channel_is_named_in_the_answer(ctx, root):
    assert _text(_call(ctx, "relay.check", channel="bot")) == 'No messages waiting on channel "bot".'
    assert _text(_call(ctx, "relay.check")) == "No operator messages waiting."


def test_the_calls_a_result_suggests_carry_the_channel(ctx, root):
    message = _queue(root, "bot", "question")
    text = _text(_call(ctx, "relay.check", channel="bot"))
    assert f'relay.busy(message_id="{message.id}", session_id="...", channel="bot")' in text
    assert f'relay.reply(in_reply_to="{message.id}", body="...", channel="bot")' in text


def test_the_calls_a_result_suggests_stay_as_they_were_for_the_operator_mailbox(ctx, root):
    message = _queue(root, "", "question")
    text = _text(_call(ctx, "relay.check"))
    assert f'relay.busy(message_id="{message.id}", session_id="..."). ' in text
    assert f'relay.reply(in_reply_to="{message.id}", body="...").' in text
    assert "channel" not in text


def test_check_on_a_channel_is_what_makes_the_gateway_see_a_listener(ctx, root):
    lane = channels.channel_root(root, "bot")
    assert store.agent_poll_age(lane) is None
    _call(ctx, "relay.check", channel="bot")
    age = store.agent_poll_age(lane)
    assert age is not None
    assert age < store.POLL_FRESH_S
    assert store.agent_poll_age(root) is None


def test_busy_resume_and_status_work_on_the_channel(ctx, root):
    message = _queue(root, "bot", "long job")
    _call(ctx, "relay.check", channel="bot")
    wrong = _call(ctx, "relay.busy", message_id=message.id, session_id="s1")
    assert wrong.get("isError") is True
    busy = _call(ctx, "relay.busy", message_id=message.id, session_id="s1", channel="bot")
    assert not busy.get("isError"), _text(busy)
    on_channel = json.loads(_text(_call(ctx, "relay.status", channel="bot")))
    at_root = json.loads(_text(_call(ctx, "relay.status")))
    assert on_channel["busy_depth"] == 1
    assert not at_root["busy_depth"]
    resumed = _text(_call(ctx, "relay.resume", channel="bot"))
    assert "long job" in resumed
    assert 'channel="bot")' in resumed
    assert "No unfinished" in _text(_call(ctx, "relay.resume"))


def test_status_names_the_channels_from_either_mailbox(ctx, root):
    _queue(root, "bot", "x")
    _queue(root, "watcher", "y")
    for arguments in ({}, {"channel": "bot"}):
        snapshot = json.loads(_text(_call(ctx, "relay.status", **arguments)))
        assert snapshot["channels"] == ["bot", "watcher"]


def test_status_of_a_channel_nobody_used_does_not_create_it(ctx, root):
    snapshot = json.loads(_text(_call(ctx, "relay.status", channel="typo")))
    assert not snapshot["queued_depth"]
    assert snapshot["channels"] == []
    assert not (root / channels.CHANNELS_DIR / "typo").exists()


# The tools that work on a mailbox a program can be waiting on. `relay.send`
# is not one: nothing on a gateway channel reads a message nobody asked for.
CHANNEL_TOOLS = sorted(R.RELAY_TOOL_NAMES - {"relay.send"})


def test_send_has_no_channel_and_queues_nothing_when_given_one(ctx, root):
    result = _call(ctx, "relay.send", body="heads-up", channel="bot")
    assert result.get("isError") is True
    assert _text(result) == "ERROR: relay.send has no argument 'channel'; it takes body"
    assert not store.inbox_depth(root)
    assert not (root / channels.CHANNELS_DIR).exists()


@pytest.mark.parametrize("name", ["../etc", "a/b", "A B", " ", "con", "x" * 200])
@pytest.mark.parametrize("tool", CHANNEL_TOOLS)
def test_a_malformed_channel_is_refused_by_every_tool(ctx, root, tool, name):
    result = _call(ctx, tool, channel=name, **_usual(tool))
    assert result.get("isError") is True
    assert _text(result).startswith("ERROR: ")
    assert "has no argument" not in _text(result)
    assert not root.exists() or not any(root.rglob("*.json"))


# --------------------------------------------------------------------
# An argument the tool does not have is an error, not silence.
# --------------------------------------------------------------------


@pytest.mark.parametrize("tool", sorted(R.RELAY_TOOL_NAMES))
def test_an_unknown_argument_is_refused_and_named(ctx, root, tool):
    _queue(root, "", "must stay queued")
    result = _call(ctx, tool, chanel="bot", **_usual(tool))
    assert result.get("isError") is True
    assert _text(result).startswith(f"ERROR: {tool} has no argument 'chanel'; it takes ")
    assert ("channel" in _text(result)) == (tool in CHANNEL_TOOLS)
    assert store.inbox_depth(root) == 1


def test_every_argument_a_schema_lists_is_accepted(ctx, root):
    for tool in R.RELAY_MCP_TOOLS:
        assert ("channel" in tool["inputSchema"]["properties"]) == (tool["name"] in CHANNEL_TOOLS), tool["name"]
        assert R._accepted_arguments(tool["name"]) == frozenset(tool["inputSchema"]["properties"])
    assert R._accepted_arguments("relay.nothing") == frozenset()


# --------------------------------------------------------------------
# relay.reply: the format.
# --------------------------------------------------------------------


def _answer_on(ctx, root, channel: str, **reply) -> tuple[dict, list[store.RelayMessage]]:
    message = _queue(root, channel, "question")
    _call(ctx, "relay.check", channel=channel)
    result = _call(ctx, "relay.reply", in_reply_to=message.id, channel=channel, **reply)
    return result, store.read_replies(channels.channel_root(root, channel), in_reply_to=message.id)


def test_a_text_reply_is_stored_without_a_format(ctx, root):
    result, replies = _answer_on(ctx, root, "bot", body="plain answer")
    assert not result.get("isError"), _text(result)
    assert [reply.body for reply in replies] == ["plain answer"]
    assert "format" not in replies[0].meta


def test_a_json_reply_is_stored_with_its_format(ctx, root):
    body = json.dumps({"content": "", "tool_calls": [{"name": "go_to", "arguments": {"x": 5}}]})
    result, replies = _answer_on(ctx, root, "bot", body=body, format="json")
    assert not result.get("isError"), _text(result)
    assert replies[0].meta["format"] == "json"
    assert replies[0].body == body


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("not json", "valid JSON"),
        ("[1, 2]", "JSON object"),
        ("{}", "'content', 'tool_calls' or 'error'"),
        ('{"tool_calls": [{"arguments": {}}]}', "non-empty 'name'"),
        ('{"tool_calls": [{"name": "f", "arguments": [1]}]}', "arguments"),
    ],
)
def test_a_malformed_json_reply_is_refused_while_the_agent_can_fix_it(ctx, root, body, reason):
    result, replies = _answer_on(ctx, root, "bot", body=body, format="json")
    assert result.get("isError") is True
    assert reason in _text(result)
    assert not replies


def test_an_unknown_format_is_refused(ctx, root):
    result, replies = _answer_on(ctx, root, "bot", body="x", format="yaml")
    assert result.get("isError") is True
    assert _text(result) == "ERROR: format must be one of text, json"
    assert not replies


def test_the_format_works_on_the_operator_mailbox_too(ctx, root):
    result, replies = _answer_on(ctx, root, "", body='{"content": "ok"}', format="json")
    assert not result.get("isError"), _text(result)
    assert replies[0].meta["format"] == "json"


def test_the_reply_schema_offers_the_two_formats():
    reply = next(tool for tool in R.RELAY_MCP_TOOLS if tool["name"] == "relay.reply")
    assert reply["inputSchema"]["properties"]["format"]["enum"] == ["text", "json"]
    assert "format" not in reply["inputSchema"]["required"]


# --------------------------------------------------------------------
# The whole way: a program on the gateway, a session that has only MCP.
# --------------------------------------------------------------------


class _Bridge:
    def __init__(self, root: Path):
        self._root = root
        self.executor = None

    def relay_root(self) -> Path:
        return self._root

    def require_auth(self, request):
        return None

    def record_request(self, *args, **kwargs) -> None:
        return None

    def audit(self, entry) -> None:
        return None

    def cors_json_response(self, payload, status=200):
        return web.json_response(payload, status=status)


async def _session(ctx, channel: str, **reply) -> str:
    """A session with MCP tools only: take the next request on the channel and answer it."""
    for _ in range(200):
        text = _text(await asyncio.to_thread(_call, ctx, "relay.check", channel=channel))
        if text.startswith("Claimed message"):
            break
        await asyncio.sleep(0.02)
    else:
        raise AssertionError("no request reached the channel")
    answered = await asyncio.to_thread(
        lambda: _call(ctx, "relay.reply", in_reply_to=_claimed_id(text), channel=channel, **reply)
    )
    assert not answered.get("isError"), _text(answered)
    return text


def _exchange(root: Path, ctx, request: dict, **reply) -> tuple[int, dict, str]:
    async def main():
        app = web.Application()
        app.router.add_post("/openai/v1/chat/completions", gateway.make_openai_handlers(_Bridge(root)).chat_completions)
        async with TestClient(TestServer(app)) as client:
            # The session is listening before the program asks, as on a real bridge.
            await asyncio.to_thread(_call, ctx, "relay.check", channel=request["model"])
            session = asyncio.create_task(_session(ctx, request["model"], **reply))
            response = await client.post("/openai/v1/chat/completions", json=request)
            return response.status, await response.json(), await session

    return asyncio.run(main())


def test_a_session_with_only_mcp_answers_a_gateway_request(root, ctx):
    request = {"model": "bot", "messages": [{"role": "user", "content": "say pong"}]}
    status, body, seen = _exchange(root, ctx, request, body="pong")
    assert status == 200, body
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "pong"}
    assert "say pong" in seen


def test_a_session_with_only_mcp_makes_a_tool_call(root, ctx):
    request = {
        "model": "bot",
        "messages": [{"role": "user", "content": "walk"}],
        "tools": [{"type": "function", "function": {"name": "go_to", "parameters": {"type": "object"}}}],
    }
    reply = json.dumps({"tool_calls": [{"name": "go_to", "arguments": {"x": 5}}]})
    status, body, _ = _exchange(root, ctx, request, body=reply, format="json")
    assert status == 200, body
    choice = body["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["tool_calls"][0]["function"] == {"name": "go_to", "arguments": '{"x": 5}'}


def test_without_the_format_the_same_reply_is_plain_text(root, ctx):
    request = {"model": "bot", "messages": [{"role": "user", "content": "walk"}]}
    reply = json.dumps({"tool_calls": [{"name": "go_to", "arguments": {"x": 5}}]})
    status, body, _ = _exchange(root, ctx, request, body=reply)
    assert status == 200, body
    assert body["choices"][0]["message"]["content"] == reply
    assert body["choices"][0]["finish_reason"] == "stop"
