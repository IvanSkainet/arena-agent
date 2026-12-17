"""OpenAI wire formats for the relay gateway (#730): pure translation."""

from __future__ import annotations

import base64
import json

import pytest

from arena.relay import openai_format as fmt
from arena.relay.answers import Answer, ToolCall

PIXEL = base64.b64encode(b"\xff\xd8\xff\xe0fake").decode()


class _Saver:
    def __init__(self):
        self.saved = []

    def __call__(self, raw, ext):
        self.saved.append((raw, ext))
        return f"/att/image-{len(self.saved)}.{ext}"


def _no_images(raw, ext):
    raise AssertionError("no image expected")


def test_chat_text_messages_become_sections():
    got = fmt.render_chat(
        {
            "model": "andy",
            "messages": [
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": "hi"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "look", "arguments": '{"a": 1}'}}
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "saw a tree"},
            ],
        },
        _no_images,
    )
    assert got.kind == "openai.chat"
    assert got.model == "andy"
    assert got.stream is False
    assert got.include_usage is False
    assert got.sections == (
        "## system\nbe brief",
        "## user\nhi",
        '## assistant\n[tool_call c1] look {"a": 1}',
        "## tool c1\nsaw a tree",
    )
    assert got.tools == ()
    assert got.images == ()


def test_chat_image_parts_are_saved_and_referenced():
    saver = _Saver()
    got = fmt.render_chat(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "what is this"},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{PIXEL}"}},
                        {"type": "image_url", "image_url": {"url": f"data:IMAGE/PNG;base64,{PIXEL}"}},
                        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                        {"type": "input_audio", "input_audio": {}},
                    ],
                }
            ]
        },
        saver,
    )
    assert saver.saved == [(b"\xff\xd8\xff\xe0fake", "jpg"), (b"\xff\xd8\xff\xe0fake", "png")]
    assert got.images == ("/att/image-1.jpg", "/att/image-2.png")
    assert got.sections == (
        "## user\nwhat is this\n[image: /att/image-1.jpg]\n[image: /att/image-2.png]\n"
        "[image url: https://example.com/a.png]\n[input_audio part omitted]",
    )
    assert got.model == ""


def test_unknown_image_type_gets_a_neutral_extension():
    saver = _Saver()
    fmt.render_chat(
        {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": f"data:image/x-odd;base64,{PIXEL}"}}],
                }
            ]
        },
        saver,
    )
    assert saver.saved[0][1] == "bin"


def test_stream_flags_must_be_literally_true():
    base = {"messages": [{"role": "user", "content": "x"}]}
    assert fmt.render_chat({**base, "stream": True}, _no_images).stream is True
    assert fmt.render_chat({**base, "stream": "true"}, _no_images).stream is False
    assert fmt.render_chat({**base, "stream_options": {"include_usage": True}}, _no_images).include_usage is True
    assert fmt.render_chat({**base, "stream_options": {"include_usage": 1}}, _no_images).include_usage is False
    assert fmt.render_chat({**base, "stream_options": "x"}, _no_images).include_usage is False


def test_tool_names_from_both_api_shapes():
    chat = fmt.render_chat(
        {
            "messages": [{"role": "user", "content": "x"}],
            "tools": [{"type": "function", "function": {"name": "alpha"}}, "junk", {"type": "web_search"}],
        },
        _no_images,
    )
    assert chat.tools == ("alpha", "web_search")
    resp = fmt.render_responses({"input": "x", "tools": [{"type": "function", "name": "beta"}, {}]}, _no_images)
    assert resp.tools == ("beta", "?")


@pytest.mark.parametrize(
    ("data", "needle", "param", "code"),
    [
        ([], "must be a JSON object", None, "invalid_json"),
        ({}, "'messages' must be a non-empty list", "messages", "invalid_request_error"),
        ({"messages": []}, "'messages' must be a non-empty list", "messages", "invalid_request_error"),
        ({"messages": "hi"}, "'messages' must be a non-empty list", "messages", "invalid_request_error"),
        ({"messages": ["hi"]}, "each message must be an object", "messages", "invalid_request_error"),
        (
            {"messages": [{"role": "user", "content": ["ok", 5]}]},
            "each content part must be a string or an object",
            "messages",
            "invalid_request_error",
        ),
        (
            {"messages": [{"role": "user", "content": [None]}]},
            "each content part must be a string or an object",
            "messages",
            "invalid_request_error",
        ),
        (
            {"messages": [{"role": "assistant", "tool_calls": [{"function": "bad"}]}]},
            "a tool call's 'function' must be an object",
            "messages",
            "invalid_request_error",
        ),
        (
            {"messages": [{"role": "assistant", "tool_calls": [{"function": ["look"]}]}]},
            "a tool call's 'function' must be an object",
            "messages",
            "invalid_request_error",
        ),
        (
            {"messages": [{"role": "assistant", "tool_calls": ["look"]}]},
            "each tool call must be an object",
            "messages",
            "invalid_request_error",
        ),
        (
            {"messages": [{"role": "assistant", "tool_calls": {"function": {"name": "look"}}}]},
            "'tool_calls' must be a list",
            "messages",
            "invalid_request_error",
        ),
        (
            {"messages": [{"role": "assistant", "tool_calls": False}]},
            "'tool_calls' must be a list",
            "messages",
            "invalid_request_error",
        ),
    ],
)
def test_bad_chat_requests_are_refused(data, needle, param, code):
    with pytest.raises(fmt.RequestError, match=needle) as caught:
        fmt.render_chat(data, _no_images)
    assert caught.value.status == 400
    # The body-shape refusal carries the code the HTTP layer uses for it
    # (`invalid_json`, #259); every other refusal keeps the generic one.
    assert caught.value.code == code
    assert caught.value.param == param


def test_responses_request_with_history_and_tools():
    saver = _Saver()
    got = fmt.render_responses(
        {
            "model": "gateway/h",
            "stream": True,
            "instructions": "sys",
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "obs"},
                        {"type": "input_image", "image_url": f"data:image/webp;base64,{PIXEL}"},
                    ],
                },
                {"type": "reasoning", "summary": []},
                {"type": "function_call", "call_id": "c7", "name": "go_to", "arguments": '{"x": 1}'},
                {"type": "function_call_output", "call_id": "c7", "output": "arrived"},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
                {"type": "item_reference", "id": "x"},
                "bare string",
            ],
        },
        saver,
    )
    assert got.kind == "openai.responses"
    assert got.stream is True
    assert got.sections == (
        "## system\nsys",
        "## user\nobs\n[image: /att/image-1.webp]",
        "## item\n[reasoning item omitted]",
        '## assistant\n[tool_call c7] go_to {"x": 1}',
        "## tool c7\narrived",
        "## assistant\ndone",
        "## item\n[item_reference item omitted]",
        "## user\nbare string",
    )
    assert got.images == ("/att/image-1.webp",)


def test_responses_string_input_and_no_instructions():
    got = fmt.render_responses({"input": "just this"}, _no_images)
    assert got.sections == ("## user\njust this",)
    assert got.stream is False


@pytest.mark.parametrize("data", [{}, {"input": []}, {"input": ""}, {"input": 5}])
def test_bad_responses_input_is_refused(data):
    with pytest.raises(fmt.RequestError, match="'input' must be a non-empty string or list") as caught:
        fmt.render_responses(data, _no_images)
    assert caught.value.param == "input"


def test_responses_item_of_wrong_type_is_refused():
    with pytest.raises(fmt.RequestError, match="each input item must be an object or a string"):
        fmt.render_responses({"input": [5]}, _no_images)


def test_broken_base64_is_the_callers_error():
    saver = _Saver()
    request = {
        "messages": [
            {
                "role": "user",
                "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,A"}}],
            }
        ]
    }
    with pytest.raises(fmt.RequestError, match="not valid base64") as caught:
        fmt.render_chat(request, saver)
    assert caught.value.param == "messages"


def test_transcript_header_tells_the_agent_how_to_answer():
    plain = fmt.render_chat({"model": "m", "messages": [{"role": "user", "content": "x"}]}, _no_images)
    text = fmt.transcript(plain, request_path="/att/request.json")
    assert text == (
        "# openai.chat model=m stream=false\n"
        "# full request (tool schemas, parameters): /att/request.json\n"
        "# a plain reply becomes the assistant message\n\n## user\nx\n"
    )
    tooled = fmt.render_responses({"input": "x", "tools": [{"name": "a"}, {"name": "b"}]}, _no_images)
    lines = fmt.transcript(tooled).splitlines()
    assert lines[0] == "# openai.responses model=- stream=false"
    assert lines[1] == "# tools: a, b"
    assert lines[2].startswith('# to call tools reply with format=json: {"content": "", "tool_calls"')
    assert "full request" not in fmt.transcript(tooled)


def test_strip_image_data_keeps_everything_but_the_bytes():
    url = f"data:image/png;base64,{PIXEL}"
    part = {"type": "image_url", "image_url": {"url": url}}
    data = {"model": "m", "messages": [{"content": [part, {"text": "keep"}]}], "n": 1}
    out = fmt.strip_image_data(data, fmt.KIND_CHAT)
    assert out["messages"][0]["content"][0]["image_url"]["url"] == (
        f"[inline image, {len(url)} characters, saved as a file]"
    )
    assert out["messages"][0]["content"][1] == {"text": "keep"}
    assert out["model"] == "m"
    assert out["n"] == 1
    assert data["messages"][0]["content"][0]["image_url"]["url"] == url, "the original is not modified"


def test_error_payload_shape():
    assert fmt.error_payload("boom") == {
        "ok": False,
        "error": {"message": "boom", "type": "invalid_request_error", "param": None, "code": None},
    }
    assert fmt.error_payload("x", kind="server_error", refusal=fmt.Refusal(code="c", param="p"))["error"] == {
        "message": "x",
        "type": "server_error",
        "param": "p",
        "code": "c",
    }


CALLS = (ToolCall("c1", "go_to", '{"x": 1}'), ToolCall("c2", "look", "{}"))


def test_chat_completion_text():
    body = fmt.chat_completion(Answer(content="hi"), fmt.Stamp("m", "r1", 7))
    assert body == {
        "id": "chatcmpl-r1",
        "object": "chat.completion",
        "created": 7,
        "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def test_chat_completion_tool_calls_have_null_content():
    body = fmt.chat_completion(Answer(tool_calls=CALLS), fmt.Stamp("m", "r1", 7))
    choice = body["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] is None
    assert choice["message"]["tool_calls"] == [
        {"id": "c1", "type": "function", "function": {"name": "go_to", "arguments": '{"x": 1}'}},
        {"id": "c2", "type": "function", "function": {"name": "look", "arguments": "{}"}},
    ]


def test_chat_stream_chunks():
    first = fmt.chat_first_chunk(fmt.Stamp("m", "r1", 7))
    assert first == {
        "id": "chatcmpl-r1",
        "object": "chat.completion.chunk",
        "created": 7,
        "model": "m",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}],
    }
    chunks = fmt.chat_chunks(
        Answer(content="hi", tool_calls=CALLS), fmt.Stamp("m", "r1", 7), include_usage=True
    )
    assert [c["choices"][0]["delta"] if c["choices"] else None for c in chunks] == [
        {"content": "hi"},
        {
            "tool_calls": [
                {"index": 0, "id": "c1", "type": "function", "function": {"name": "go_to", "arguments": '{"x": 1}'}},
                {"index": 1, "id": "c2", "type": "function", "function": {"name": "look", "arguments": "{}"}},
            ]
        },
        {},
        None,
    ]
    assert chunks[2]["choices"][0]["finish_reason"] == "tool_calls"
    assert chunks[0]["choices"][0]["finish_reason"] is None
    assert chunks[3]["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    assert all(c["object"] == "chat.completion.chunk" and c["id"] == "chatcmpl-r1" for c in chunks)


def test_chat_stream_text_only_without_usage():
    chunks = fmt.chat_chunks(Answer(content="hi"), fmt.Stamp("m", "r1", 7))
    assert len(chunks) == 2
    assert chunks[1]["choices"][0] == {"index": 0, "delta": {}, "finish_reason": "stop"}
    assert "usage" not in chunks[1]


def test_response_object_and_items():
    items = fmt.response_items(Answer(content="hi", tool_calls=CALLS), "r1")
    assert items == [
        {
            "id": "msg_r1",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "hi", "annotations": []}],
        },
        {
            "id": "fc_r1_0",
            "type": "function_call",
            "status": "completed",
            "call_id": "c1",
            "name": "go_to",
            "arguments": '{"x": 1}',
        },
        {
            "id": "fc_r1_1",
            "type": "function_call",
            "status": "completed",
            "call_id": "c2",
            "name": "look",
            "arguments": "{}",
        },
    ]
    assert fmt.response_items(Answer(tool_calls=CALLS[:1]), "r1")[0]["type"] == "function_call"
    done = fmt.response_object(fmt.Stamp("m", "r1", 7), status="completed", output=items)
    assert done["id"] == "resp_r1"
    assert done["object"] == "response"
    assert done["created_at"] == 7
    assert done["status"] == "completed"
    assert done["model"] == "m"
    assert done["output"] == items
    assert done["error"] is None
    assert done["usage"] == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    pending = fmt.response_object(fmt.Stamp("m", "r1", 7), status="in_progress")
    assert pending["output"] == []
    assert "usage" not in pending


def test_responses_stream_events_in_protocol_order():
    start = fmt.response_start_events(fmt.Stamp("m", "r1", 7))
    assert [e["type"] for e in start] == ["response.created", "response.in_progress"]
    assert start[0]["response"]["status"] == "in_progress"
    events = fmt.response_finish_events(Answer(content="hi", tool_calls=CALLS), fmt.Stamp("m", "r1", 7))
    assert [e["type"] for e in events] == [
        "response.output_item.added",
        "response.content_part.added",
        "response.output_text.delta",
        "response.output_text.done",
        "response.content_part.done",
        "response.output_item.done",
        "response.output_item.added",
        "response.function_call_arguments.delta",
        "response.function_call_arguments.done",
        "response.output_item.done",
        "response.output_item.added",
        "response.function_call_arguments.delta",
        "response.function_call_arguments.done",
        "response.output_item.done",
        "response.completed",
    ]
    assert [e.get("output_index") for e in events[:-1]] == [0] * 6 + [1] * 4 + [2] * 4


def test_responses_stream_items_carry_the_protocol_payloads():
    events = fmt.response_finish_events(Answer(content="hi", tool_calls=CALLS), fmt.Stamp("m", "r1", 7))
    assert events[0]["item"] == {
        "id": "msg_r1",
        "type": "message",
        "role": "assistant",
        "status": "in_progress",
        "content": [],
    }
    assert events[1]["part"] == {"type": "output_text", "text": "", "annotations": []}
    assert events[1]["content_index"] == 0
    assert events[1]["item_id"] == "msg_r1"
    assert events[2]["delta"] == "hi"
    assert events[3]["text"] == "hi"
    # Required arrays on both text events; a typed client refuses the event without them (#856).
    assert events[2]["logprobs"] == []
    assert events[3]["logprobs"] == []
    assert events[4]["part"]["text"] == "hi"
    assert events[5]["item"]["status"] == "completed"
    assert events[6]["item"] == {
        "id": "fc_r1_0",
        "type": "function_call",
        "status": "in_progress",
        "call_id": "c1",
        "name": "go_to",
        "arguments": "",
    }
    assert events[7] == {
        "type": "response.function_call_arguments.delta",
        "item_id": "fc_r1_0",
        "output_index": 1,
        "delta": '{"x": 1}',
    }
    assert events[8]["arguments"] == '{"x": 1}'
    assert events[9]["item"]["arguments"] == '{"x": 1}'
    assert events[10]["item"]["id"] == "fc_r1_1"
    final = events[-1]["response"]
    assert final["status"] == "completed"
    assert len(final["output"]) == 3


def test_responses_stream_with_only_tool_calls_starts_at_index_zero():
    events = fmt.response_finish_events(Answer(tool_calls=CALLS[:1]), fmt.Stamp("m", "r1", 7))
    assert [e.get("output_index") for e in events[:-1]] == [0, 0, 0, 0]
    assert len(events) == 5


def test_failed_event_and_numbering():
    failed = fmt.response_failed_event("nobody home", "agent_unavailable", fmt.Stamp("m", "r1", 7))
    assert failed["type"] == "response.failed"
    assert failed["response"]["status"] == "failed"
    assert failed["response"]["error"] == {"code": "agent_unavailable", "message": "nobody home"}
    numbered = fmt.number_events([{"type": "a"}, {"type": "b"}], start=2)
    assert numbered == [{"type": "a", "sequence_number": 2}, {"type": "b", "sequence_number": 3}]
    assert fmt.number_events([{"type": "a"}])[0]["sequence_number"] == 0


def test_models_list():
    assert fmt.models_list(["a"]) == {
        "object": "list",
        "data": [{"id": "a", "object": "model", "created": 0, "owned_by": "arena-relay"}],
    }
    assert fmt.models_list([]) == {"object": "list", "data": []}


def test_everything_emitted_is_json_serialisable():
    answer = Answer(content="привет", tool_calls=CALLS)
    for payload in (
        fmt.chat_completion(answer, fmt.Stamp("m", "r", 1)),
        fmt.chat_chunks(answer, fmt.Stamp("m", "r", 1)),
        fmt.response_finish_events(answer, fmt.Stamp("m", "r", 1)),
    ):
        assert "привет" in json.dumps(payload, ensure_ascii=False)
