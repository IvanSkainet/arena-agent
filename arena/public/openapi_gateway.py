"""OpenAPI entries for the OpenAI-compatible relay gateway (#730).

These four routes follow OpenAI's request and response shapes, not the
bridge's own envelope, so they are described separately and briefly: the
authoritative contract is the OpenAI API reference.
"""

from __future__ import annotations

_TAG = "OpenAI gateway"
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


def _error(description: str) -> dict:
    return {"description": description, "content": {"application/json": {"schema": _ERROR}}}


def _body(properties: dict, required: list[str]) -> dict:
    schema = {"type": "object", "properties": properties, "required": required, "additionalProperties": True}
    return {"required": True, "content": {"application/json": {"schema": schema}}}


def _exchange_responses(success: str) -> dict:
    return {
        "200": {"description": success},
        "400": _error("Malformed request"),
        "401": _error("Missing or invalid bridge token"),
        "413": _error("Prompt larger than the relay accepts (code context_length_exceeded)"),
        "503": _error("No agent session is polling the channel (code agent_unavailable)"),
        "504": _error("The agent did not answer in time (code agent_timeout)"),
    }


_TIMEOUT_HEADER = {
    "name": "X-Relay-Timeout",
    "in": "header",
    "required": False,
    "schema": {"type": "number", "minimum": 1, "maximum": 900, "default": 300},
    "description": "Seconds to wait for the agent's answer.",
}


def gateway_path_items() -> dict:
    """Path items for ``/openai/v1/*``."""
    model = {"type": "string", "description": "Free-form label; selects the relay channel the request is queued on."}
    return {
        "/openai/v1/models": {
            "get": {
                "summary": "List relay channels as OpenAI models",
                "tags": [_TAG],
                "responses": {
                    "200": {"description": "OpenAI model list"},
                    "401": _error("Missing or invalid bridge token"),
                },
            }
        },
        "/openai/v1/chat/completions": {
            "post": {
                "summary": "Chat Completions answered by a live agent session",
                "tags": [_TAG],
                "parameters": [_TIMEOUT_HEADER],
                "requestBody": _body(
                    {
                        "model": model,
                        "messages": {"type": "array", "items": {"type": "object"}},
                        "stream": {"type": "boolean", "default": False},
                    },
                    ["messages"],
                ),
                "responses": _exchange_responses(
                    "chat.completion object, or an SSE stream of chunks when stream is true"
                ),
            }
        },
        "/openai/v1/responses": {
            "post": {
                "summary": "Responses API answered by a live agent session",
                "tags": [_TAG],
                "parameters": [_TIMEOUT_HEADER],
                "requestBody": _body(
                    {
                        "model": model,
                        "input": {},
                        "instructions": {"type": "string"},
                        "stream": {"type": "boolean", "default": False},
                    },
                    ["input"],
                ),
                "responses": _exchange_responses("response object, or an SSE stream of events when stream is true"),
            }
        },
        "/openai/v1/embeddings": {
            "post": {
                "summary": "Always refused: an agent session cannot produce vectors",
                "tags": [_TAG],
                "responses": {
                    "401": _error("Missing or invalid bridge token"),
                    "501": _error("Embeddings are not available (code embeddings_unsupported)"),
                },
            }
        },
    }
