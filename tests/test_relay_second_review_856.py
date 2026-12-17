"""What the second full review of #856 found (CodeRabbit, on c8f5f8b6).

Each test is one finding: the document against what the wire sends when an
agent declines, a channel list that offered what lookup refuses, a saved
request that lost a value the caller sent, a stream that failed on a string
the plain answer carries, a question left queued by a handler that stopped
early, and two things `prune` and the status got wrong about leftovers.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time

import pytest

from arena.public.openapi_gateway import gateway_path_items
from arena.relay import channels, exchange, lifecycle, openai_format as fmt, openai_handlers as gateway, store
from tests.test_relay_gateway_refusals_856 import _run
from tests.test_relay_openai_http_730 import CHAT, RESPONSES, _agent, _Ctx, _Reply, _sse

ANDY = ("channels", "andy")
DATA_URL = "data:image/png;base64,QQ=="


# --- an agent's refusal has no Retry-After, and the document does not require one ---


@pytest.mark.parametrize(("declined", "status"), [("busy", 503), ({"message": "slow down", "status": 429}, 429)])
def test_a_declined_request_is_an_answer_the_document_describes(tmp_path, declined, status):
    async def scenario(client, _ctx):
        agent = asyncio.create_task(_agent(client, "andy", json.dumps({"error": declined}), _Reply("json")))
        resp = await client.post("/openai/v1/chat/completions", json=CHAT)
        await agent
        return resp.status, dict(resp.headers), await resp.json()

    got, headers, body = _run(tmp_path, scenario)
    assert got == status and body["error"]["code"] == "agent_declined"
    assert "Retry-After" not in headers and headers["x-should-retry"] == "false"
    documented = gateway_path_items()["/openai/v1/chat/completions"]["post"]["responses"][str(status)]
    assert documented["headers"]["Retry-After"]["required"] is False


# --- the channel list offers only what a request can use --------------------------


def test_a_channels_directory_that_is_a_link_lists_no_channels(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "bot").mkdir(parents=True)
    root = tmp_path / "relay"
    root.mkdir()
    try:
        (root / channels.CHANNELS_DIR).symlink_to(elsewhere, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"cannot create a symlink here: {exc}")
    with pytest.raises(ValueError):
        channels.channel_root(root, "bot")
    assert channels.list_channels(root) == [], "a channel every request is refused on is not offered"


def test_a_child_that_lookup_calls_a_link_is_not_listed(tmp_path, monkeypatch):
    """A junction is a directory that `is_symlink` does not see; the list asks the same question lookup asks."""
    for name in ("real", "junction"):
        (tmp_path / channels.CHANNELS_DIR / name).mkdir(parents=True)
    monkeypatch.setattr(channels, "_is_link", lambda path: path.name == "junction")
    assert channels.list_channels(tmp_path) == ["real"]
    with pytest.raises(ValueError):
        channels.channel_root(tmp_path, "junction")


# --- the saved request keeps every value that was not a saved image ----------------


OTHER_URL = "data:image/png;base64,Qg=="


def _marker(url):
    return f"[inline image, {len(url)} characters, saved as a file]"


def _save(_raw, ext):
    return f"image.{ext}"


def test_only_the_images_that_were_saved_lose_their_bytes_in_the_saved_request():
    schema = {"type": "object", "properties": {"icon": {"type": "string", "const": DATA_URL}}}
    body = {
        "model": "andy",
        "metadata": {"avatar": DATA_URL},
        "tools": [{"type": "function", "function": {"name": "set_icon", "parameters": schema}}],
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": DATA_URL},
                    {"type": "image_url", "image_url": {"url": DATA_URL, "detail": "low"}},
                    {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                ],
                # Shaped like an image part, in a field the renderer does not read: nothing was saved from it.
                "metadata": {"type": "image_url", "image_url": DATA_URL},
            },
            {"role": "tool", "tool_call_id": "c1", "content": DATA_URL},
        ],
        # A chat request is rendered from `messages`; this is not looked at, so nothing was saved from it.
        "input": [{"role": "user", "content": [{"type": "input_image", "image_url": OTHER_URL}]}],
    }
    before = json.dumps(body)
    rendered = fmt.render_chat(body, save_image=_save)
    assert rendered.images == ("image.png",), "one image was saved, and one marker below stands for it"
    saved = fmt.strip_image_data(body, rendered.kind)

    assert json.dumps(body) == before, "the request itself is not changed"
    assert saved["tools"] == body["tools"], "a data URL in a tool schema is a value, not an image"
    assert saved["metadata"] == body["metadata"]
    parts = saved["messages"][0]["content"]
    assert parts[0] == {"type": "text", "text": DATA_URL}
    assert parts[1] == {"type": "image_url", "image_url": {"url": _marker(DATA_URL), "detail": "low"}}
    assert parts[2] == body["messages"][0]["content"][2]
    assert saved["messages"][0]["metadata"] == body["messages"][0]["metadata"]
    assert saved["messages"][1] == body["messages"][1]
    assert saved["input"] == body["input"]
    assert fmt.strip_image_data([DATA_URL], rendered.kind) == [DATA_URL], "not an object: as it came"
    assert fmt.strip_image_data(body, "some.other.wire") == body, "a wire nobody rendered saved nothing"


def test_a_responses_request_loses_the_bytes_of_its_input_images():
    body = {
        "model": "andy",
        "input": [{"role": "user", "content": [{"type": "input_image", "image_url": DATA_URL}]}],
        "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": OTHER_URL}}]}],
    }
    rendered = fmt.render_responses(body, save_image=_save)
    assert rendered.images == ("image.png",)
    saved = fmt.strip_image_data(body, rendered.kind)
    assert saved["input"][0]["content"] == [{"type": "input_image", "image_url": _marker(DATA_URL)}]
    assert saved["messages"] == body["messages"], "a Responses request is rendered from `input`"


def test_an_input_item_that_is_not_rendered_keeps_what_it_holds():
    """A reasoning item is omitted from the prompt whole; a tool output is read from `output`, not `content`."""
    image = {"type": "input_image", "image_url": DATA_URL}
    body = {
        "model": "andy",
        "input": [
            "plain text",
            {"type": "reasoning", "content": [image]},
            {"type": "function_call_output", "call_id": "c1", "output": [image], "content": [image]},
        ],
    }
    rendered = fmt.render_responses(body, save_image=_save)
    assert rendered.images == ("image.png",)
    saved = fmt.strip_image_data(body, rendered.kind)
    assert saved["input"][:2] == body["input"][:2]
    assert saved["input"][2]["output"] == [{"type": "input_image", "image_url": _marker(DATA_URL)}]
    assert saved["input"][2]["content"] == [image]


@pytest.mark.parametrize("image_url", [{"detail": "low"}, {}, None, 7, "https://example.com/a.png"])
def test_an_image_part_without_inline_bytes_is_saved_as_it_came(image_url):
    """Nothing is added to a part either: no `url` key that the caller did not send."""
    body = {
        "messages": [
            {"role": "user", "content": [{"type": "image_url", "image_url": image_url}, {"type": "input_image"}]}
        ]
    }
    assert fmt.strip_image_data(body, fmt.KIND_CHAT) == body


def test_a_data_url_one_level_deeper_than_the_renderer_reads_is_not_called_saved():
    """The renderer takes `image_url` or `image_url.url`. An object under `url` is not an image it saved."""
    nested = {"type": "image_url", "image_url": {"url": {"url": DATA_URL}}}
    body = {"model": "andy", "messages": [{"role": "user", "content": [nested]}]}
    saved_files = []
    rendered = fmt.render_chat(body, save_image=lambda raw, ext: saved_files.append(ext) or "x")
    assert saved_files == []
    assert fmt.strip_image_data(body, rendered.kind) == body


def test_a_part_that_was_not_rendered_as_an_image_keeps_its_bytes():
    """The marker says "saved as a file". A part without an image type is omitted from the prompt and saves nothing."""
    untyped = {"image_url": {"url": DATA_URL}}
    body = {"model": "andy", "messages": [{"role": "user", "content": [untyped]}]}
    saved_files = []
    rendered = fmt.render_chat(body, save_image=lambda raw, ext: saved_files.append(ext) or "x")
    assert saved_files == [] and "omitted" in "".join(rendered.sections)
    assert fmt.strip_image_data(body, rendered.kind)["messages"][0]["content"] == [untyped]


# --- a string UTF-8 cannot carry does not fail the stream --------------------------


@pytest.mark.parametrize(
    ("path", "request_body"),
    [("/openai/v1/chat/completions", {**CHAT, "stream": True}), ("/openai/v1/responses", RESPONSES)],
)
def test_a_lone_surrogate_in_an_accepted_reply_reaches_a_streaming_caller(tmp_path, path, request_body):
    reply = '{"content": "a\\ud800b"}'  # ASCII on the wire; the JSON string holds a lone surrogate

    async def scenario(client, _ctx):
        lane = channels.slug_channel(request_body["model"])
        agent = asyncio.create_task(_agent(client, lane, reply, _Reply("json")))
        resp = await client.post(path, json=request_body)
        text = (await resp.read()).decode("utf-8")
        await agent
        return resp.status, text

    status, text = _run(tmp_path, scenario)
    assert status == 200
    assert "bridge_error" not in text and "response.failed" not in text
    assert "a\\ud800b" in text, "sent as the escape the answer without a stream uses"
    assert any("a\ud800b" in json.dumps(event, ensure_ascii=False) for event in _sse(text) if event != "[DONE]")


def test_text_utf8_can_carry_is_still_sent_as_itself():
    assert gateway._sse_data({"delta": "привет"}) == 'data: {"delta": "привет"}\n\n'.encode()
    assert gateway._sse_data("[DONE]") == b"data: [DONE]\n\n"


# --- a question is taken back from the moment it is queued -------------------------


@pytest.mark.parametrize("failing", ["has_listener", "prune"])
def test_a_failure_between_queueing_and_waiting_takes_the_question_back(tmp_path, monkeypatch, failing):
    def boom(*_args, **_kwargs):
        raise RuntimeError("the disk fell over")

    if failing == "has_listener":
        monkeypatch.setattr(exchange, "has_listener", boom)
    else:

        async def failing_prune(self, root):
            raise RuntimeError("the disk fell over")

        monkeypatch.setattr(gateway._Gateway, "_maybe_prune", failing_prune)

    async def scenario(client, _ctx):
        resp = await client.post("/openai/v1/chat/completions", json=CHAT)
        return resp.status, await resp.json()

    status, answer = _run(tmp_path, scenario)
    assert status == 500 and answer["error"]["code"] == "bridge_error"
    root = tmp_path.joinpath(*ANDY)
    assert not list((root / "inbox").glob("*.json")), "the question was left for an agent to answer nobody"
    assert store.claim_next(root) is None


def test_a_handler_cancelled_while_its_question_is_being_queued_takes_it_back(tmp_path, monkeypatch):
    """The worker is not stopped by the cancellation: it queues the question after the handler is gone."""
    entered, release = threading.Event(), threading.Event()
    real_queue = gateway._queue

    def slow_queue(intake, data):
        entered.set()
        assert release.wait(10)
        return real_queue(intake, data)

    monkeypatch.setattr(gateway, "_queue", slow_queue)
    root = tmp_path.joinpath(*ANDY)

    async def main():
        served = gateway._Gateway(_Ctx(tmp_path))
        waiting = asyncio.create_task(served._queued(gateway._Intake(root, "andy", gateway._ChatWire()), dict(CHAT)))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert not list((root / "inbox").glob("*.json")), "nothing is queued yet"
        release.set()
        for _ in range(500):
            if list((root / "claimed").glob("*.lock")):
                break
            await asyncio.sleep(0.01)

    asyncio.run(main())
    assert not list((root / "inbox").glob("*.json")), "the late question was withdrawn"
    assert [path.read_bytes() for path in (root / "claimed").glob("*.lock")] == [store.WITHDRAWN_MARK]
    assert store.claim_next(root) is None


def test_a_question_that_was_queued_in_time_is_returned_to_its_handler(tmp_path):
    root = tmp_path.joinpath(*ANDY)

    async def main():
        served = gateway._Gateway(_Ctx(tmp_path))
        return await served._queued(gateway._Intake(root, "andy", gateway._ChatWire()), dict(CHAT))

    job = asyncio.run(main())
    assert store.claim_next(root).id == job.message_id


# --- a message its sender took back is not waiting for an agent --------------------


def test_a_withdrawn_message_whose_file_stayed_is_not_counted_or_listed_as_queued(tmp_path, monkeypatch):
    kept = store.send_message(tmp_path, "still wanted")
    gone = store.send_message(tmp_path, "taken back")
    monkeypatch.setattr(exchange, "_remove_queued", lambda path, pause: None)  # the delete fails
    assert exchange.withdraw(tmp_path, gone.id, pause=None) is True
    assert len(list((tmp_path / "inbox").glob("*.json"))) == 2, "the file is still there"

    assert store.inbox_depth(tmp_path) == 1
    assert [m["id"] for m in store.list_messages(tmp_path) if m["state"] == "inbox"] == [kept.id]
    snapshot = lifecycle.relay_snapshot(tmp_path)
    assert snapshot["queued_depth"] == 1
    assert gone.id not in json.dumps(snapshot)
    assert store.claim_next(tmp_path).id == kept.id


def test_a_message_behind_an_unmarked_lock_is_still_counted(tmp_path):
    """An empty lock is a claim in progress: that message is on its way to an agent."""
    msg = store.send_message(tmp_path, "being claimed")
    name = next((tmp_path / "inbox").glob("*.json")).name
    lock = store.claim_lock_path(tmp_path, name)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_bytes(b"")
    assert store.inbox_depth(tmp_path) == 1
    assert [m["id"] for m in store.list_messages(tmp_path) if m["state"] == "inbox"] == [msg.id]


# --- a reply tombstone goes only together with its reply ---------------------------


def _consumed_reply_whose_file_stayed(root, monkeypatch):
    msg = store.send_message(root, "question")
    assert store.claim_next(root).id == msg.id
    store.post_reply(root, msg.id, "answer")
    real_unlink = os.unlink
    with monkeypatch.context() as patched:
        patched.setattr(store.os, "unlink", lambda path, *a, **k: (_ for _ in ()).throw(PermissionError(13, "in use")))
        assert [r.body for r in store.read_replies(root, in_reply_to=msg.id)] == ["answer"]
    assert os.unlink is real_unlink
    reply = next((root / "replies").glob("*.json"))
    tombstone = root / "claimed" / (reply.name + store.REPLY_LOCK_SUFFIX)
    assert tombstone.exists()
    return msg, reply, tombstone


def _aged(root):
    old = time.time() - 3600
    for path in (root / "claimed").glob("*"):
        os.utime(path, (old, old))


def test_prune_removes_a_delivered_reply_together_with_its_tombstone(tmp_path, monkeypatch):
    msg, reply, tombstone = _consumed_reply_whose_file_stayed(tmp_path, monkeypatch)
    assert store.read_replies(tmp_path, in_reply_to=msg.id) == [], "the tombstone keeps it from a second reader"
    _aged(tmp_path)
    store.prune(tmp_path, older_than_seconds=60, keep_recent=0)
    assert not tombstone.exists() and not reply.exists()
    assert store.read_replies(tmp_path, in_reply_to=msg.id) == [], "the answer is not delivered a second time"


def test_a_reader_that_loaded_a_reply_before_prune_removed_it_does_not_deliver_it(tmp_path, monkeypatch):
    """The reply is read, then its tombstone is taken; `prune` can clear both between those two steps."""
    msg, reply, tombstone = _consumed_reply_whose_file_stayed(tmp_path, monkeypatch)
    _aged(tmp_path)
    real_take_lock = store.take_lock

    def prune_then_take(lock):
        # The reader has the bytes in hand here. A gateway request on the same channel sweeps now.
        store.prune(tmp_path, older_than_seconds=60, keep_recent=0)
        assert not reply.exists() and not tombstone.exists()
        return real_take_lock(lock)

    monkeypatch.setattr(store, "take_lock", prune_then_take)
    assert store.read_replies(tmp_path, in_reply_to=msg.id) == [], "the answer was delivered a week ago"


def test_a_reply_whose_file_cannot_be_deleted_is_still_delivered_once(tmp_path, monkeypatch):
    """The check above looks at the file before the delete is tried, so a failing delete changes nothing."""
    msg, reply, _tombstone = _consumed_reply_whose_file_stayed(tmp_path, monkeypatch)
    assert reply.exists()
    assert store.read_replies(tmp_path, in_reply_to=msg.id) == []


def test_prune_keeps_the_tombstone_of_a_reply_it_cannot_remove(tmp_path, monkeypatch):
    msg, reply, tombstone = _consumed_reply_whose_file_stayed(tmp_path, monkeypatch)
    _aged(tmp_path)
    real_unlink = type(reply).unlink

    def unlink(self, missing_ok=False):
        if self == reply:
            raise PermissionError(13, "in use")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(type(reply), "unlink", unlink)
    result = store.prune(tmp_path, older_than_seconds=60, keep_recent=0)
    assert result["failed"] >= 1
    assert tombstone.exists() and reply.exists()
    assert store.read_replies(tmp_path, in_reply_to=msg.id) == []
