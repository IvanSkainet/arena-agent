"""OpenAI wire formats for the relay gateway (#730). Pure functions only.

Two directions:

* a Chat Completions or Responses request becomes a transcript an agent
    can read in one look, with images written out as files;
* an ``Answer`` becomes the JSON or the stream events each API promises.

Kept free of I/O (image bytes go through a callback) so every branch is
testable without a server, and free of any client's quirks: this follows
the published API shapes, not what one program happens to send.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from arena.handler_errors import JsonBodyError
from arena.relay.answers import Answer, ToolCall

KIND_CHAT = "openai.chat"
KIND_RESPONSES = "openai.responses"
OWNED_BY = "arena-relay"
ZERO_USAGE_CHAT = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
ZERO_USAGE_RESPONSES = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}

_DATA_URL_RE = re.compile(r"^data:(image/[a-z0-9.+-]+);base64,(.*)$", re.IGNORECASE | re.DOTALL)
_BASE64_SPACE_RE = re.compile(r"[ \t\r\n]+")
_IMAGE_EXT = {"image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
_TEXT_PART_TYPES = ("text", "input_text", "output_text")
_IMAGE_PART_TYPES = ("image_url", "input_image")

SaveImage = Callable[[bytes, str], str]


@dataclass(frozen=True)
class Stamp:
    """The identity every body of one request carries: model, request id, and creation time."""

    model: str
    request_id: str
    created: int


@dataclass(frozen=True)
class Refusal:
    """The HTTP status and the error fields a refused request reports."""

    status: int = 400
    code: str | None = "invalid_request_error"
    param: str | None = None
    received: str | None = None


class RequestError(ValueError):
    """A request the gateway refuses, with the HTTP status to refuse it with.

    `received` carries the JSON type the body had when the refusal is about
    the body's shape (#259). It is a word out of the five the shared helper
    knows, never the value: the value is caller-supplied text with no
    business being reflected out of an error envelope.
    """

    def __init__(self, message: str, refusal: Refusal = Refusal()) -> None:
        """Keep the message and the refusal's status and error fields."""
        super().__init__(message)
        self.status = refusal.status
        self.code = refusal.code
        self.param = refusal.param
        self.received = refusal.received


@dataclass(frozen=True)
class Rendered:
    """A request as the agent will see it."""

    kind: str
    model: str
    stream: bool
    sections: tuple[str, ...]
    tools: tuple[str, ...] = field(default_factory=tuple)
    images: tuple[str, ...] = field(default_factory=tuple)
    include_usage: bool = False


def error_payload(
    message: str, *, kind: str = "invalid_request_error", refusal: Refusal | None = None
) -> dict[str, Any]:
    """The error envelope every OpenAI SDK knows how to read.

    ``ok: false`` rides along for the bridge's own clients, which test that
    field on every response; OpenAI SDKs ignore keys they do not know.
    ``received`` joins the same way when the refusal is about the shape of
    the body: it names one of five JSON types, so it is not caller text.
    """
    refusal = refusal or Refusal(code=None)
    payload: dict[str, Any] = {
        "ok": False,
        "error": {"message": message, "type": kind, "param": refusal.param, "code": refusal.code},
    }
    if refusal.received is not None:
        payload["received"] = refusal.received
    return payload


# --------------------------------------------------------------------- input

URL_SHOWN = 500


@dataclass
class _Files:
    """Where one request's images are written, and the request field a refusal names."""

    save: SaveImage
    param: str
    paths: list[str] = field(default_factory=list)

    def refuse(self, message: str) -> RequestError:
        """A 400 that points at the field this request keeps its content in."""
        return RequestError(message, Refusal(param=self.param))


def _shown_url(text: str) -> str:
    """A URL as the transcript shows it: whole when short, cut with the cut stated when long.

    A cut that is not marked reads as the whole address, and an address
    that lost its tail (a signature, a query) is a different address. The
    uncut text stays in the saved request.
    """
    hidden = len(text) - URL_SHOWN
    if hidden <= 0:
        return text
    return f"{text[:URL_SHOWN]}... ({hidden} more characters, in the full request)"


def _image_bytes(data: str, files: _Files) -> bytes:
    """Decode the base64 of a ``data:`` image, strictly.

    Line breaks and spaces are dropped first, because wrapped base64 is
    common and whitespace is not data. Everything else has to be the
    alphabet: without ``validate=True`` the decoder skips what it does not
    know, so ``data:image/png;base64,!!!!`` decoded to nothing and was
    saved as an empty picture the agent was then told to look at (#856).
    """
    try:
        raw = base64.b64decode(_BASE64_SPACE_RE.sub("", data), validate=True)
    except ValueError as exc:
        raise files.refuse(f"image data is not valid base64: {exc}") from exc
    if not raw:
        raise files.refuse("image data is empty")
    return raw


def _image_ref(url: Any, files: _Files) -> str:
    text = str(url or "")
    match = _DATA_URL_RE.match(text)
    if match is None:
        return f"[image url: {_shown_url(text)}]"
    mime = match.group(1).lower()
    path = files.save(_image_bytes(match.group(2), files), _IMAGE_EXT.get(mime, "bin"))
    files.paths.append(path)
    return f"[image: {path}]"


def _part_text(part: Any, files: _Files) -> str:
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        # A number, a list or null in a content list is not a part of any
        # kind. It used to become an empty line, so the caller's input was
        # dropped and nothing said so (#856).
        raise files.refuse("each content part must be a string or an object")
    kind = str(part.get("type") or "")
    if kind in _TEXT_PART_TYPES:
        return str(part.get("text") or "")
    if kind in _IMAGE_PART_TYPES:
        ref = part.get("image_url")
        url = ref.get("url") if isinstance(ref, dict) else ref
        return _image_ref(url, files)
    return f"[{kind or 'unknown'} part omitted]"


def _content_text(content: Any, files: _Files) -> str:
    if content is None:
        return ""
    if isinstance(content, list):
        return "\n".join(_part_text(part, files) for part in content)
    return _part_text(content, files) if isinstance(content, dict) else str(content)


def _call_line(call_id: Any, name: Any, arguments: Any) -> str:
    args = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
    return f"[tool_call {call_id or '?'}] {name or '?'} {args or '{}'}"


def _tool_call_line(call: Any, files: _Files) -> str:
    """One earlier tool call of an assistant message, as a transcript line.

    A call of a kind that carries no ``function`` (a custom tool, for one)
    is named and marked as omitted. A ``function`` that is present and is
    not an object is the caller's mistake and is refused: reading its
    fields raised ``AttributeError`` and left as a 500 (#856).
    """
    if not isinstance(call, dict):
        raise files.refuse("each tool call must be an object")
    func = call.get("function")
    if func is None:
        return f"[tool_call {call.get('id') or '?'}] [{call.get('type') or 'unknown'} call omitted]"
    if not isinstance(func, dict):
        raise files.refuse("a tool call's 'function' must be an object")
    return _call_line(call.get("id"), func.get("name"), func.get("arguments"))


def _tool_call_lines(calls: Any, files: _Files) -> list[str]:
    if calls is None:
        return []
    if not isinstance(calls, list):
        raise files.refuse("'tool_calls' must be a list")
    return [_tool_call_line(call, files) for call in calls]


def _chat_section(msg: Any, files: _Files) -> str:
    if not isinstance(msg, dict):
        raise files.refuse("each message must be an object")
    role = str(msg.get("role") or "user")
    head = f"## {role}"
    if msg.get("tool_call_id"):
        head += f" {msg['tool_call_id']}"
    lines = [head]
    text = _content_text(msg.get("content"), files)
    if text:
        lines.append(text)
    lines.extend(_tool_call_lines(msg.get("tool_calls"), files))
    return "\n".join(lines)


def _tool_names(tools: Any) -> tuple[str, ...]:
    names = []
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict):
            continue
        # An explicit local, then a guard: `tool.get("function")` is typed
        # `Any | None`, so the ternary left Pyright unable to rule None out
        # of `func.get` (reportOptionalMemberAccess in the #856 CI run).
        func = tool.get("function")
        if not isinstance(func, dict):
            func = tool
        names.append(str(func.get("name") or tool.get("type") or "?"))
    return tuple(names)


def _require_object(data: Any) -> dict[str, Any]:
    """Refuse a body that is JSON but not an object, naming its type (#259).

    The sentence and the type word come from ``JsonBodyError``, the helper
    every other endpoint uses: a second hand-written message would be a
    second fact, and the document's enum is compared against that helper's
    table by tests/test_json_object_body_contract_259.py.
    """
    if not isinstance(data, dict):
        refusal = JsonBodyError(data)
        raise RequestError(str(refusal), Refusal(code="invalid_json", received=refusal.received))
    return data


def render_chat(data: Any, save_image: SaveImage) -> Rendered:
    """Chat Completions request -> transcript sections."""
    body = _require_object(data)
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise RequestError("'messages' must be a non-empty list", Refusal(param="messages"))
    files = _Files(save_image, "messages")
    sections = tuple(_chat_section(msg, files) for msg in messages)
    options = body.get("stream_options")
    return Rendered(
        kind=KIND_CHAT,
        model=str(body.get("model") or ""),
        stream=body.get("stream") is True,
        sections=sections,
        tools=_tool_names(body.get("tools")),
        images=tuple(files.paths),
        include_usage=isinstance(options, dict) and options.get("include_usage") is True,
    )


_ITEM_TEXT_FIELDS = {"function_call_output": "output", "message": "content"}


def _item_kind(item: dict[str, Any]) -> str:
    return str(item.get("type") or "message")


def _item_head(kind: str, item: dict[str, Any]) -> str:
    if kind == "function_call_output":
        return f"## tool {item.get('call_id') or '?'}"
    return f"## {item.get('role') or 'user'}"


def _item_section(item: Any, files: _Files) -> str:
    if isinstance(item, str):
        return f"## user\n{item}"
    if not isinstance(item, dict):
        raise files.refuse("each input item must be an object or a string")
    kind = _item_kind(item)
    if kind == "function_call":
        return "## assistant\n" + _call_line(item.get("call_id"), item.get("name"), item.get("arguments"))
    text_field = _ITEM_TEXT_FIELDS.get(kind)
    if text_field is None:
        # Reasoning items land here too. A client resends them with every
        # turn and an agent has no use for them, and still each one leaves a
        # line: an item that vanished from the transcript is input the caller
        # sent and nobody was told was not used (#856).
        return f"## item\n[{kind} item omitted]"
    return _item_head(kind, item) + "\n" + _content_text(item.get(text_field), files)


def _input_items(body: dict[str, Any]) -> list[Any]:
    raw_input = body.get("input")
    if isinstance(raw_input, str):
        raw_input = [raw_input] if raw_input.strip() else []
    if not isinstance(raw_input, list) or not raw_input:
        raise RequestError("'input' must be a non-empty string or list", Refusal(param="input"))
    return raw_input


def render_responses(data: Any, save_image: SaveImage) -> Rendered:
    """Responses API request -> transcript sections."""
    body = _require_object(data)
    raw_input = _input_items(body)
    files = _Files(save_image, "input")
    sections = []
    if body.get("instructions"):
        sections.append(f"## system\n{body['instructions']}")
    sections.extend(_item_section(item, files) for item in raw_input)
    return Rendered(
        kind=KIND_RESPONSES,
        model=str(body.get("model") or ""),
        stream=body.get("stream") is True,
        sections=tuple(sections),
        tools=_tool_names(body.get("tools")),
        images=tuple(files.paths),
    )


def transcript(rendered: Rendered, *, request_path: str = "") -> str:
    """The message body an agent reads. Header lines start with ``#``."""
    head = [f"# {rendered.kind} model={rendered.model or '-'} stream={str(rendered.stream).lower()}"]
    if request_path:
        head.append(f"# full request (tool schemas, parameters): {request_path}")
    if rendered.tools:
        head.append("# tools: " + ", ".join(rendered.tools))
        head.append(
            '# to call tools reply with format=json: {"content": "", "tool_calls": [{"name": "...", "arguments": {}}]}'
        )
    head.append("# a plain reply becomes the assistant message")
    return "\n".join(head) + "\n\n" + "\n\n".join(rendered.sections) + "\n"


def strip_image_data(value: Any, kind: str) -> Any:
    """Copy of a request with the inline images that were saved as files replaced by a marker.

    The saved request is for reading tool schemas and parameters; the
    decoded images already sit next to it as files. ``kind`` is
    ``Rendered.kind``, the wire the request was read as.

    Only what that renderer reads as an image is touched: the image parts
    in the ``content`` of each chat message, or in the text field of each
    Responses input item. Those are the ones that were saved, so the
    marker's "saved as a file" is true wherever it stands. A data URL
    anywhere else is a value the caller sent on purpose - a ``const`` in a
    tool schema, a parameter, an image-shaped object in a field the
    renderer never looks at - and it stays as it is (#856).
    """
    if not isinstance(value, dict):
        return value
    key = _TURNS_KEY.get(kind)
    text_field_of = _TEXT_FIELD_OF.get(kind, _no_text_field)
    return {name: _turns_without_bytes(item, text_field_of) if name == key else item for name, item in value.items()}


def _chat_text_field(_message: dict[str, Any]) -> str:
    return "content"


def _item_text_field(item: dict[str, Any]) -> str | None:
    return _ITEM_TEXT_FIELDS.get(_item_kind(item))


def _no_text_field(_turn: dict[str, Any]) -> None:
    return None


# Per wire: the request field that holds the turns, and the field of one turn
# that `_content_text` is given. `_chat_section` and `_item_section` read the same.
_TURNS_KEY = {KIND_CHAT: "messages", KIND_RESPONSES: "input"}
_TEXT_FIELD_OF: dict[str, Callable[[dict[str, Any]], str | None]] = {
    KIND_CHAT: _chat_text_field,
    KIND_RESPONSES: _item_text_field,
}


def _turns_without_bytes(turns: Any, text_field_of: Callable[[dict[str, Any]], str | None]) -> Any:
    if not isinstance(turns, list):
        return turns
    return [_turn_without_bytes(turn, text_field_of(turn)) if isinstance(turn, dict) else turn for turn in turns]


def _turn_without_bytes(turn: dict[str, Any], text_field: str | None) -> dict[str, Any]:
    return {name: _content_without_bytes(item) if name == text_field else item for name, item in turn.items()}


def _content_without_bytes(content: Any) -> Any:
    """What `_content_text` reads: a list of parts, or one part."""
    if isinstance(content, list):
        return [_part_without_bytes(part) for part in content]
    return _part_without_bytes(content)


def _part_without_bytes(part: Any) -> Any:
    if not _is_image_part(part):
        return part
    return {name: _image_marker(item) if name == "image_url" else item for name, item in part.items()}


def _is_image_part(part: Any) -> bool:
    """Is this a part the renderer saves as a file? The question `_part_text` asks."""
    return isinstance(part, dict) and str(part.get("type") or "") in _IMAGE_PART_TYPES


def _image_marker(ref: Any) -> Any:
    """The ``image_url`` of an image part with the bytes of a data URL left out.

    `_part_text` takes the URL from the string itself or from one ``url``
    key, and no deeper. An object under ``url`` is not an image it saved.
    """
    if isinstance(ref, dict):
        return {key: _url_marker(item) if key == "url" else item for key, item in ref.items()}
    return _url_marker(ref)


def _url_marker(url: Any) -> Any:
    if isinstance(url, str) and _DATA_URL_RE.match(url):
        return f"[inline image, {len(url)} characters, saved as a file]"
    return url


# -------------------------------------------------------------------- output


def _chat_calls(calls: tuple[ToolCall, ...], *, indexed: bool) -> list[dict[str, Any]]:
    out = []
    for index, call in enumerate(calls):
        entry: dict[str, Any] = {
            "id": call.call_id,
            "type": "function",
            "function": {"name": call.name, "arguments": call.arguments},
        }
        if indexed:
            entry = {"index": index, **entry}
        out.append(entry)
    return out


def _finish_reason(answer: Answer) -> str:
    return "tool_calls" if answer.tool_calls else "stop"


def chat_completion(answer: Answer, stamp: Stamp) -> dict[str, Any]:
    """Non-streaming Chat Completions body."""
    model, request_id, created = stamp.model, stamp.request_id, stamp.created
    message: dict[str, Any] = {"role": "assistant", "content": answer.content or None}
    if answer.tool_calls:
        message["tool_calls"] = _chat_calls(answer.tool_calls, indexed=False)
    return {
        "id": f"chatcmpl-{request_id}",
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": _finish_reason(answer)}],
        "usage": dict(ZERO_USAGE_CHAT),
    }


def _chunk(stamp: Stamp, delta: dict[str, Any], finish: str | None) -> dict[str, Any]:
    model, request_id, created = stamp.model, stamp.request_id, stamp.created
    return {
        "id": f"chatcmpl-{request_id}",
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def chat_first_chunk(stamp: Stamp) -> dict[str, Any]:
    """The role chunk; safe to send before the agent has answered."""
    return _chunk(stamp, {"role": "assistant", "content": ""}, None)


def chat_chunks(answer: Answer, stamp: Stamp, *, include_usage: bool = False) -> list[dict[str, Any]]:
    """Chunks that follow the role chunk in a streamed Chat Completion."""
    chunks = []
    if answer.content:
        chunks.append(_chunk(stamp, {"content": answer.content}, None))
    if answer.tool_calls:
        chunks.append(
            _chunk(stamp, {"tool_calls": _chat_calls(answer.tool_calls, indexed=True)}, None)
        )
    chunks.append(_chunk(stamp, {}, _finish_reason(answer)))
    if include_usage:
        usage_chunk = _chunk(stamp, {}, None)
        usage_chunk["choices"] = []
        usage_chunk["usage"] = dict(ZERO_USAGE_CHAT)
        chunks.append(usage_chunk)
    return chunks


def _message_item(answer: Answer, request_id: str, *, done: bool) -> dict[str, Any]:
    content = [{"type": "output_text", "text": answer.content, "annotations": []}] if done else []
    return {
        "id": f"msg_{request_id}",
        "type": "message",
        "role": "assistant",
        "status": "completed" if done else "in_progress",
        "content": content,
    }


def _call_item(call: ToolCall, index: int, request_id: str, *, done: bool) -> dict[str, Any]:
    return {
        "id": f"fc_{request_id}_{index}",
        "type": "function_call",
        "status": "completed" if done else "in_progress",
        "call_id": call.call_id,
        "name": call.name,
        "arguments": call.arguments if done else "",
    }


def response_items(answer: Answer, request_id: str) -> list[dict[str, Any]]:
    """Finished output items of a Responses API result."""
    items = []
    if answer.content:
        items.append(_message_item(answer, request_id, done=True))
    items.extend(_call_item(call, index, request_id, done=True) for index, call in enumerate(answer.tool_calls))
    return items


def response_object(
    stamp: Stamp,
    *,
    status: str,
    output: list[dict[str, Any]] | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A Responses API ``response`` object in the given state."""
    model, request_id, created = stamp.model, stamp.request_id, stamp.created
    body: dict[str, Any] = {
        "id": f"resp_{request_id}",
        "object": "response",
        "created_at": created,
        "status": status,
        "model": model,
        "output": output or [],
        "error": error,
    }
    if status == "completed":
        body["usage"] = dict(ZERO_USAGE_RESPONSES)
    return body


def _message_events(answer: Answer, request_id: str, index: int) -> list[dict[str, Any]]:
    item_id = f"msg_{request_id}"
    part = {"type": "output_text", "text": "", "annotations": []}
    done_part = {**part, "text": answer.content}
    where = {"item_id": item_id, "output_index": index, "content_index": 0}
    return [
        {
            "type": "response.output_item.added",
            "output_index": index,
            "item": _message_item(answer, request_id, done=False),
        },
        {"type": "response.content_part.added", **where, "part": part},
        # `logprobs` is a required array on both text events; a typed client
        # refuses the event without it. There are none to report: no model
        # sampled this text.
        {"type": "response.output_text.delta", **where, "delta": answer.content, "logprobs": []},
        {"type": "response.output_text.done", **where, "text": answer.content, "logprobs": []},
        {"type": "response.content_part.done", **where, "part": done_part},
        {
            "type": "response.output_item.done",
            "output_index": index,
            "item": _message_item(answer, request_id, done=True),
        },
    ]


def _call_events(call: ToolCall, call_index: int, request_id: str, index: int) -> list[dict[str, Any]]:
    item_id = f"fc_{request_id}_{call_index}"
    where = {"item_id": item_id, "output_index": index}
    return [
        {
            "type": "response.output_item.added",
            "output_index": index,
            "item": _call_item(call, call_index, request_id, done=False),
        },
        {"type": "response.function_call_arguments.delta", **where, "delta": call.arguments},
        {"type": "response.function_call_arguments.done", **where, "arguments": call.arguments},
        {
            "type": "response.output_item.done",
            "output_index": index,
            "item": _call_item(call, call_index, request_id, done=True),
        },
    ]


def response_start_events(stamp: Stamp) -> list[dict[str, Any]]:
    """Events that open a streamed response; sent before the agent answers."""
    opening = response_object(stamp, status="in_progress")
    return [{"type": "response.created", "response": opening}, {"type": "response.in_progress", "response": opening}]


def response_finish_events(answer: Answer, stamp: Stamp) -> list[dict[str, Any]]:
    """Events that deliver the agent's answer and close the response."""
    request_id = stamp.request_id
    events: list[dict[str, Any]] = []
    index = 0
    if answer.content:
        events.extend(_message_events(answer, request_id, index))
        index += 1
    for call_index, call in enumerate(answer.tool_calls):
        events.extend(_call_events(call, call_index, request_id, index))
        index += 1
    final = response_object(stamp, status="completed", output=response_items(answer, request_id))
    events.append({"type": "response.completed", "response": final})
    return events


def response_failed_event(message: str, code: str | None, stamp: Stamp) -> dict[str, Any]:
    """The terminal event of a streamed response that could not be answered."""
    failed = response_object(stamp, status="failed", error={"code": code, "message": message})
    return {"type": "response.failed", "response": failed}


def number_events(events: list[dict[str, Any]], start: int = 0) -> list[dict[str, Any]]:
    """Attach the ``sequence_number`` the Responses stream carries."""
    return [{**event, "sequence_number": start + offset} for offset, event in enumerate(events)]


def models_list(names: list[str]) -> dict[str, Any]:
    """Body of ``GET /models``."""
    return {
        "object": "list",
        "data": [{"id": name, "object": "model", "created": 0, "owned_by": OWNED_BY} for name in names],
    }
