"""Channels as the gateway and the relay endpoints see them (#856).

A name means the same mailbox whichever side says it, a look at a channel
does not create it, and `/openai/v1/models` tells the truth about what exists.
"""

from __future__ import annotations

import asyncio

import pytest

from arena.relay import channels, openai_handlers as gateway, store
from tests.test_relay_gateway_refusals_856 import _tree
from tests.test_relay_openai_http_730 import CHAT, _agent, _run


@pytest.fixture
def no_patience(monkeypatch):
    """Nobody polls in these tests; do not hold the connection for the real grace."""
    monkeypatch.setattr(gateway, "ABSENT_GRACE_S", 0.05)
    monkeypatch.setattr(gateway, "NO_LISTENER_GRACE_S", 0.05)


# --- /models ----------------------------------------------------------------------


def test_models_lists_channels_and_always_the_default(tmp_path):
    async def scenario(client, _ctx):
        empty = await (await client.get("/openai/v1/models")).json()
        store.send_message(tmp_path / "channels" / "zeta", "x")
        store.send_message(tmp_path / "channels" / "alpha", "x")
        filled = await (await client.get("/openai/v1/models")).json()
        return empty, filled

    empty, filled = _run(tmp_path, scenario)
    assert [m["id"] for m in empty["data"]] == ["agent"]
    # `agent` is where a request without a usable model lands, so it is a
    # name that works whatever else exists; it used to be listed only when
    # nothing else was (#856).
    assert [m["id"] for m in filled["data"]] == ["agent", "alpha", "zeta"]


def test_models_says_so_when_the_channels_directory_cannot_be_read(tmp_path):
    (tmp_path / channels.CHANNELS_DIR).write_text("not a directory", encoding="utf-8")

    async def scenario(client, ctx):
        resp = await client.get("/openai/v1/models")
        return resp.status, await resp.json(), ctx.records[-1]

    status, answer, record = _run(tmp_path, scenario)
    assert status == 500
    assert answer["error"]["code"] == "bridge_error"
    assert answer["error"]["type"] == "server_error"
    assert record == {"is_error": True, "count_request": False}


# --- the channel parameter of the relay endpoints ---------------------------------


def test_relay_channel_parameter_on_the_native_endpoints(tmp_path):
    async def scenario(client, _ctx):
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


# --- looking does not create ------------------------------------------------------


def test_asking_for_the_status_of_a_channel_does_not_make_it_exist(tmp_path):
    async def scenario(client, _ctx):
        status = await client.get("/v1/relay/status", params={"channel": "probe"})
        replies = await client.get("/v1/relay/replies", params={"channel": "probe", "in_reply_to": "0" * 12})
        models = await (await client.get("/openai/v1/models")).json()
        return status.status, await status.json(), replies.status, await replies.json(), models

    status, body, replies_status, replies, models = _run(tmp_path, scenario)
    assert status == 200
    assert (body["inbox_depth"], body["queued_depth"], body["reply_depth"]) == (0, 0, 0)
    assert body["agent_polling"] is False
    assert body["channels"] == []
    assert (replies_status, replies["replies"]) == (200, [])
    assert _tree(tmp_path) == [], "a status probe used to leave channels/probe behind, and /models listed it"
    assert [m["id"] for m in models["data"]] == ["agent"]


def test_the_status_of_the_root_mailbox_creates_nothing_either(tmp_path):
    async def scenario(client, _ctx):
        resp = await client.get("/v1/relay/status")
        return resp.status, await resp.json()

    status, body = _run(tmp_path, scenario)
    assert status == 200
    assert body["queued_depth"] == 0
    assert _tree(tmp_path) == []


def test_status_says_so_when_the_channels_directory_cannot_be_read(tmp_path):
    (tmp_path / channels.CHANNELS_DIR).write_text("not a directory", encoding="utf-8")

    async def scenario(client, _ctx):
        resp = await client.get("/v1/relay/status")
        return resp.status, await resp.json()

    status, body = _run(tmp_path, scenario)
    assert status == 500
    assert body["ok"] is False


# --- names ------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["team_", "team-"])
def test_a_model_and_a_channel_with_the_same_valid_name_are_one_mailbox(tmp_path, name):
    """`model: "team_"` used to be folded to `team-<digest>`, away from the agent polling `team_`."""

    async def scenario(client, _ctx):
        agent = asyncio.create_task(_agent(client, name, "here"))
        resp = await client.post("/openai/v1/chat/completions", json={**CHAT, "model": name})
        await agent
        return resp.status, await resp.json()

    status, answer = _run(tmp_path, scenario)
    assert status == 200
    assert answer["choices"][0]["message"]["content"] == "here"
    assert channels.list_channels(tmp_path) == [name]


def test_a_model_named_like_a_windows_device_gets_a_usable_channel(tmp_path):
    channel = channels.slug_channel("con")

    async def scenario(client, _ctx):
        refused = await client.get("/v1/relay/poll", params={"channel": "con", "wait": "0"})
        agent = asyncio.create_task(_agent(client, channel, "here"))
        resp = await client.post("/openai/v1/chat/completions", json={**CHAT, "model": "con"})
        await agent
        return refused.status, await refused.json(), resp.status

    refused, refusal, status = _run(tmp_path, scenario)
    assert refused == 400
    assert "device name on Windows" in refusal["error"]
    assert status == 200
    assert channels.list_channels(tmp_path) == [channel]
    assert not (tmp_path / channels.CHANNELS_DIR / "con").exists()


@pytest.mark.usefixtures("no_patience")
def test_a_request_to_a_channel_whose_directory_is_a_link_is_refused_and_nothing_follows_the_link(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "relay"
    (root / channels.CHANNELS_DIR).mkdir(parents=True)
    try:
        (root / channels.CHANNELS_DIR / "andy").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink here: {exc}")

    async def scenario(client, _ctx):
        gateway_resp = await client.post("/openai/v1/chat/completions", json=CHAT)
        poll = await client.get("/v1/relay/poll", params={"channel": "andy", "wait": "0"})
        send = await client.post("/v1/relay/send", json={"channel": "andy", "body": "note"})
        return gateway_resp.status, await gateway_resp.json(), poll.status, send.status

    gateway_status, answer, poll, send = _run(root, scenario)
    assert gateway_status == 500
    assert "channel 'andy' is refused" in answer["error"]["message"]
    assert (poll, send) == (400, 400)
    assert list(outside.iterdir()) == []


def test_the_default_channel_constant_is_the_fallback_of_the_slug():
    assert channels.DEFAULT_CHANNEL == "agent"
    assert channels.slug_channel("") == channels.DEFAULT_CHANNEL
