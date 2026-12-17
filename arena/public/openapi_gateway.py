"""OpenAPI entries for the OpenAI-compatible relay gateway (#730).

These four routes follow OpenAI's request and response shapes, not the
bridge's own envelope, so they are described separately and briefly: the
authoritative contract is the OpenAI API reference.
"""

from __future__ import annotations

_TAG = "OpenAI gateway"
_UNAUTHORIZED_WHY = "Missing or invalid bridge token"
_ERROR = {
    "type": "object",
    "properties": {
        "ok": {"type": "boolean", "enum": [False]},
        "error": {
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "type": {"type": "string"},
                "param": {"type": "string", "nullable": True},
                "code": {"type": "string", "nullable": True},
            },
            "required": ["message", "type"],
        },
    },
    "required": ["error"],
}

# A body of the wrong shape is the one refusal that also says what arrived.
# The five words are `_JSON_TYPE_NAMES` in arena/handler_errors.py -- the
# gateway refuses with `json_object_body`, so it can name exactly what that
# helper can name. tests/test_json_object_body_contract_259.py compares the
# two and fails on drift, the same way it does for the bridge's own 400s.
#
# Not required: the same 400 answers a body that is not JSON at all, and
# there is no type to name in that case.
_RECEIVED = {
    "type": "string",
    "enum": ["null", "boolean", "number", "string", "array"],
    "description": (
        "The JSON type of the body that arrived. Absent when the body did "
        "not parse as JSON at all, since then there is no type to name."
    ),
}

_BODY_ERROR = {
    "type": "object",
    "properties": {**_ERROR["properties"], "received": _RECEIVED},
    "required": ["error"],
}


def _json_content(schema: dict) -> dict:
    return {"application/json": {"schema": schema}}


def _json_response(description: str, schema: dict) -> dict:
    return {"description": description, "content": _json_content(schema)}


def _error(description: str) -> dict:
    return _json_response(description, _ERROR)


def _body_error(description: str) -> dict:
    """The 400 of an operation that reads a JSON object body.

    The gateway's envelope stays OpenAI's own -- an SDK reads
    ``error.message`` and nothing else -- so this cannot reuse the bridge's
    `_JSON_BODY_ERROR_ENVELOPE`, whose ``error`` is a string. The one fact it
    shares with that envelope is the list of types a refusal can name.
    """
    return _json_response(description, _BODY_ERROR)


def _body(properties: dict, required: list[str]) -> dict:
    schema = {"type": "object", "properties": properties, "required": required, "additionalProperties": True}
    return {"required": True, "content": _json_content(schema)}


# The gateway answers 503 for a reason #260 does not cover: nothing is
# missing from the machine, installing anything fixes nothing, and the
# bridge cannot wake a session -- there is simply no live agent polling the
# channel. Two contract tests read this list instead of a copy of it: the
# document/behaviour equality in tests/test_tool_unavailable_contract_260.py
# and the per-operation 503 allow-list in tests/test_api_fuzz_gate_258.py.
NO_SESSION_OPERATIONS: tuple[tuple[str, str], ...] = (
    ("post", "/openai/v1/chat/completions"),
    ("post", "/openai/v1/responses"),
)


_RETRY_AFTER = {
    "Retry-After": {
        "description": "Seconds to wait before retrying.",
        "required": True,
        "schema": {"type": "string"},
    }
}


def _rate_limited() -> dict:
    """The 429 of every gateway route: too many failed authentications from one address.

    Declared here, with the gateway's envelope, because the pass that adds a
    429 to every authenticated operation (`_attach_authentication_responses`
    in `openapi.py`) adds the bridge's envelope, whose ``error`` is a string.
    The gateway answers with an ``error`` object, so that entry described a
    response these routes never send (#856). That pass never overwrites an
    entry an operation already has.
    """
    return {
        **_error("Ten failed authentication attempts from one address in sixty seconds; code rate_limit_exceeded."),
        "headers": _RETRY_AFTER,
    }


_RETRY_AFTER_UNLESS_DECLINED = {
    "Retry-After": {
        "description": (
            "Seconds to wait before retrying. Set when the bridge refuses the request; "
            "absent when the agent declined it (code agent_declined), which comes with x-should-retry: false."
        ),
        "required": False,
        "schema": {"type": "string"},
    }
}


def _declinable(why: str) -> dict:
    """A 429 or 503 of an exchange route: the bridge's refusal, or the agent's own.

    An agent may decline a request with a status of its choice, 503 unless
    it names another (``{"error": {"message": ..., "status": 429}}``). That
    answer carries no ``Retry-After``: the agent said no, and waiting does
    not change it. So on the two exchange routes the header is described
    and not required; on the routes no agent answers it stays required (#856).
    """
    return {
        **_error(f"{why}; or the agent declined the request with this status (code agent_declined)."),
        "headers": _RETRY_AFTER_UNLESS_DECLINED,
    }


def _bridge_error() -> dict:
    """The 500 of a gateway route, in the gateway's envelope for the same reason as `_rate_limited`."""
    return _error(
        "The bridge failed while handling the request (code bridge_error). Once a stream has "
        "started the status is already 200, and the same error arrives as the last event instead."
    )


def _exchange_responses(success: str) -> dict:
    return {
        "200": {"description": success},
        "400": _body_error(
            "Malformed request: the body is not a JSON object (the answer names the type received), "
            "or a field of it has the wrong shape (the answer names the field in `param`)"
        ),
        "401": _error(_UNAUTHORIZED_WHY),
        "413": _error(
            "The request is larger than the bridge reads (code request_too_large), "
            "or its prompt is larger than the relay queues (code context_length_exceeded)"
        ),
        "429": _declinable(
            "Ten failed authentication attempts from one address in sixty seconds "
            "(code rate_limit_exceeded, Retry-After is set)"
        ),
        "500": _bridge_error(),
        "503": _declinable("No agent session is polling the channel (code agent_unavailable, Retry-After is set)"),
        "504": _error("The agent did not answer in time (code agent_timeout)"),
    }


_TIMEOUT_HEADER = {
    "name": "X-Relay-Timeout",
    "in": "header",
    "required": False,
    "schema": {"type": "number", "minimum": 1, "maximum": 900, "default": 300},
    "description": "Seconds to wait for the agent's answer.",
}


_MODEL_LABEL = {"type": "string", "description": "Free-form label; selects the relay channel the request is queued on."}


def _operation_item(method: str, summary: str, responses: dict) -> dict:
    """A path item with one operation: the summary, the gateway tag and its answers."""
    return {method: {"summary": summary, "tags": [_TAG], "responses": responses}}


def _models_item() -> dict:
    """Path item for ``/openai/v1/models``."""
    return _operation_item(
        "get",
        "List relay channels as OpenAI models",
        {
            "200": {"description": "OpenAI model list: every channel that exists, and always `agent`"},
            "401": _error(_UNAUTHORIZED_WHY),
            "429": _rate_limited(),
            "500": _bridge_error(),
        },
    )


_STREAM_FLAG = {"type": "boolean", "default": False}


def _request_properties(**extra: dict) -> dict:
    """The body fields every exchange shares (``model`` first, ``stream`` last), with ``extra`` between."""
    return {"model": _MODEL_LABEL, **extra, "stream": _STREAM_FLAG}


def _exchange_item(summary: str, properties: dict, required: list[str], success: str) -> dict:
    """The POST of one exchange endpoint: the same headers and answers for every shape."""
    return {
        "post": {
            "summary": summary,
            "tags": [_TAG],
            "parameters": [_TIMEOUT_HEADER],
            "requestBody": _body(properties, required),
            "responses": _exchange_responses(success),
        }
    }


def _chat_item() -> dict:
    """Path item for ``/openai/v1/chat/completions``."""
    return _exchange_item(
        "Chat Completions answered by a live agent session",
        _request_properties(messages={"type": "array", "items": {"type": "object"}}),
        ["messages"],
        "chat.completion object, or an SSE stream of chunks when stream is true",
    )


def _responses_item() -> dict:
    """Path item for ``/openai/v1/responses``."""
    return _exchange_item(
        "Responses API answered by a live agent session",
        _request_properties(input={}, instructions={"type": "string"}),
        ["input"],
        "response object, or an SSE stream of events when stream is true",
    )


def _embeddings_item() -> dict:
    """Path item for ``/openai/v1/embeddings``."""
    return _operation_item(
        "post",
        "Always refused: an agent session cannot produce vectors",
        {
            "401": _error(_UNAUTHORIZED_WHY),
            "429": _rate_limited(),
            "501": _error("Embeddings are not available (code embeddings_unsupported)"),
        },
    )


def gateway_path_items() -> dict:
    """Path items for ``/openai/v1/*``."""
    return {
        "/openai/v1/models": _models_item(),
        "/openai/v1/chat/completions": _chat_item(),
        "/openai/v1/responses": _responses_item(),
        "/openai/v1/embeddings": _embeddings_item(),
    }
