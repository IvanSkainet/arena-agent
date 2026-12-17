"""What the gateway shows the agent, where the review of #856 found it lossy.

Nothing in a request is cut, dropped or decoded loosely without saying so:
a long URL says how much of it is missing, image data is base64 or it is
refused, and an item the transcript cannot show is named instead of skipped.
"""

from __future__ import annotations

import base64

import pytest

from arena.relay import openai_format as fmt
from tests.test_relay_openai_format_730 import _no_images, _Saver


def _user(content):
    return {"messages": [{"role": "user", "content": content}]}


def _data_image(data):
    return [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}]


def test_a_long_image_url_is_cut_with_the_cut_stated():
    url = "https://example.test/" + "a" * 600
    (section,) = fmt.render_chat(_user([{"type": "image_url", "image_url": {"url": url}}]), _no_images).sections
    shown = url[: fmt.URL_SHOWN]
    hidden = len(url) - fmt.URL_SHOWN
    assert section == f"## user\n[image url: {shown}... ({hidden} more characters, in the full request)]"


@pytest.mark.parametrize("length", [1, 499, 500])
def test_an_image_url_that_fits_is_shown_whole_and_unmarked(length):
    url = ("https://example.test/" + "a" * 600)[:length]
    (section,) = fmt.render_chat(_user([{"type": "image_url", "image_url": url}]), _no_images).sections
    assert section == f"## user\n[image url: {url}]"


def test_a_url_one_character_over_is_marked():
    url = "u" * (fmt.URL_SHOWN + 1)
    (section,) = fmt.render_chat(_user([{"type": "image_url", "image_url": url}]), _no_images).sections
    assert section == f"## user\n[image url: {'u' * fmt.URL_SHOWN}... (1 more characters, in the full request)]"


@pytest.mark.parametrize("data", ["!!!!", "AAAA!AAA", "/9j/4AAQ\u00a0", "A", "AAAAA", "=AAA"])
def test_base64_with_anything_but_the_alphabet_is_refused(data):
    """Without strict decoding `!!!!` decoded to nothing and was saved as an empty picture (#856)."""
    saver = _Saver()
    request = _user(_data_image(data))
    with pytest.raises(fmt.RequestError, match="not valid base64") as caught:
        fmt.render_chat(request, saver)
    assert caught.value.status == 400
    assert not saver.saved


@pytest.mark.parametrize("data", ["", "  ", "\n"])
def test_an_image_with_no_bytes_is_refused(data):
    saver = _Saver()
    request = _user(_data_image(data))
    with pytest.raises(fmt.RequestError, match="image data is empty"):
        fmt.render_chat(request, saver)
    assert not saver.saved


def test_wrapped_base64_is_still_the_same_picture():
    """Line breaks and spaces are not data; MIME-style wrapping is common."""
    raw = bytes(range(256)) * 2
    wrapped = base64.encodebytes(raw).decode()
    assert "\n" in wrapped.strip()
    saver = _Saver()
    fmt.render_chat(_user(_data_image(wrapped.replace("\n", " \r\n\t"))), saver)
    assert saver.saved == [(raw, "png")]


def test_a_refusal_in_a_responses_request_names_the_input_field():
    """The same checks, reached through `input`: the refusal points at the field the caller wrote."""
    with pytest.raises(fmt.RequestError, match="each content part must be a string or an object") as caught:
        fmt.render_responses({"input": [{"role": "user", "content": [7]}]}, _no_images)
    assert caught.value.param == "input"
    bad_image = {"type": "input_image", "image_url": "data:image/png;base64,!"}
    saver = _Saver()
    with pytest.raises(fmt.RequestError, match="not valid base64") as caught:
        fmt.render_responses({"input": [{"role": "user", "content": [bad_image]}]}, saver)
    assert caught.value.param == "input"
    with pytest.raises(fmt.RequestError, match="each input item must be an object or a string") as caught:
        fmt.render_responses({"input": [5]}, _no_images)
    assert caught.value.param == "input"


def test_every_reasoning_item_leaves_a_line():
    got = fmt.render_responses(
        {"input": [{"type": "reasoning", "summary": []}, "hi", {"type": "reasoning", "encrypted_content": "x"}]},
        _no_images,
    )
    assert got.sections == (
        "## item\n[reasoning item omitted]",
        "## user\nhi",
        "## item\n[reasoning item omitted]",
    )


def test_a_tool_call_without_a_function_is_named_and_marked():
    """A custom tool call carries no `function`; it is valid history and must not be a 400 or a `?`."""
    calls = [
        {"id": "c1", "type": "custom", "custom": {"name": "run", "input": "ls"}},
        {"id": "c2", "type": "function", "function": {"name": "look", "arguments": "{}"}},
        {"function": None},
    ]
    got = fmt.render_chat({"messages": [{"role": "assistant", "tool_calls": calls}]}, _no_images)
    lines = (
        "## assistant",
        "[tool_call c1] [custom call omitted]",
        "[tool_call c2] look {}",
        "[tool_call ?] [unknown call omitted]",
    )
    assert got.sections == ("\n".join(lines),)


@pytest.mark.parametrize("calls", [None, []])
def test_no_tool_calls_is_written_as_null_or_an_empty_list(calls):
    got = fmt.render_chat({"messages": [{"role": "assistant", "content": "hi", "tool_calls": calls}]}, _no_images)
    assert got.sections == ("## assistant\nhi",)
