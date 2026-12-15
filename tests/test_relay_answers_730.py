"""What an agent's reply may contain (#730)."""

from __future__ import annotations

import json

import pytest

from arena.relay import answers


def test_plain_reply_is_the_content():
    got = answers.parse_reply("hello !stay")
    assert got == answers.Answer(content="hello !stay")
    assert got.tool_calls == ()
    assert got.error_message == ""


def test_text_that_looks_like_json_stays_text_without_the_flag():
    body = json.dumps({"tool_calls": [{"name": "x"}]})
    assert answers.parse_reply(body).content == body
    assert answers.parse_reply(body, "text").content == body
    assert answers.parse_reply(body, None).tool_calls == ()


def test_structured_reply_with_tool_calls():
    body = json.dumps(
        {
            "content": "ok",
            "tool_calls": [
                {"name": " go_to ", "arguments": {"x": 1}, "id": "call_a"},
                {"name": "look", "arguments": '{"y": 2}'},
                {"name": "noargs"},
            ],
        }
    )
    got = answers.parse_reply(body, "json")
    assert got.content == "ok"
    assert [c.name for c in got.tool_calls] == ["go_to", "look", "noargs"]
    assert got.tool_calls[0].call_id == "call_a"
    assert json.loads(got.tool_calls[0].arguments) == {"x": 1}
    assert got.tool_calls[1].arguments == '{"y": 2}'
    assert got.tool_calls[2].arguments == "{}"
    assert got.tool_calls[1].call_id.startswith("call_")
    assert len(got.tool_calls[1].call_id) == 21
    assert got.tool_calls[1].call_id != got.tool_calls[2].call_id


def test_call_id_alias_is_accepted():
    got = answers.parse_structured(json.dumps({"tool_calls": [{"name": "x", "call_id": "c9"}]}))
    assert got.tool_calls[0].call_id == "c9"


def test_non_ascii_arguments_survive():
    got = answers.parse_structured(json.dumps({"tool_calls": [{"name": "say", "arguments": {"t": "привет"}}]}))
    assert "привет" in got.tool_calls[0].arguments


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        ("not json", "valid JSON"),
        ("[1]", "JSON object"),
        ("{}", "needs 'content'"),
        ('{"content": ""}', "needs 'content'"),
        ('{"content": 5}', "'content' must be a string"),
        ('{"tool_calls": {}}', "needs 'content'"),
        ('{"tool_calls": "x"}', "'tool_calls' must be a list"),
        ('{"tool_calls": ["x"]}', "must be an object"),
        ('{"tool_calls": [{}]}', "non-empty 'name'"),
        ('{"tool_calls": [{"name": "  "}]}', "non-empty 'name'"),
        ('{"tool_calls": [{"name": 5}]}', "non-empty 'name'"),
        ('{"tool_calls": [{"name": "x", "arguments": "{bad"}]}', "not valid JSON"),
        ('{"tool_calls": [{"name": "x", "arguments": [1]}]}', "object or a JSON string"),
        ('{"error": 5}', "'error' must be"),
        ('{"error": {"status": 200}}', "400 to 599"),
        ('{"error": {"status": 600}}', "400 to 599"),
        ('{"error": {"status": "503"}}', "400 to 599"),
        ('{"error": {"status": true}}', "400 to 599"),
    ],
)
def test_malformed_structured_replies_are_refused_with_a_reason(body, needle):
    with pytest.raises(ValueError, match=needle):
        answers.parse_structured(body)


@pytest.mark.parametrize(
    ("raw", "message", "status"),
    [
        ("busy", "busy", 503),
        ({"message": "no", "status": 429}, "no", 429),
        ({"status": 400}, "the agent declined the request", 400),
        ({"message": "edge", "status": 599}, "edge", 599),
        ({"message": "default status"}, "default status", 503),
    ],
)
def test_an_agent_may_decline(raw, message, status):
    got = answers.parse_structured(json.dumps({"error": raw}))
    assert (got.error_message, got.error_status) == (message, status)
    assert got.content == ""


def test_broken_json_reply_degrades_to_text_when_read():
    """Validation happens on post; a stored bad reply must not fail the caller."""
    assert answers.parse_reply("{oops", "json") == answers.Answer(content="{oops")


@pytest.mark.parametrize(
    ("raw", "expected"), [(None, "text"), ("", "text"), ("text", "text"), ("JSON", "json"), (" json ", "json")]
)
def test_format_names(raw, expected):
    assert answers.normalize_format(raw) == expected


def test_unknown_format_is_refused():
    with pytest.raises(ValueError, match="format must be one of text, json"):
        answers.normalize_format("yaml")
