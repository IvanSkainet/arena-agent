"""The OpenAPI document describes the answers the gateway routes send (#856)."""

from __future__ import annotations

import types

import pytest
from aiohttp import web

from tests.test_relay_openai_http_730 import _run


def _spec():
    from arena.public.openapi import build_openapi_spec

    return build_openapi_spec(types.SimpleNamespace(version="test", hostname=lambda: "h", bridge_port=lambda: 8888))


GATEWAY_OPERATIONS = (
    ("get", "/openai/v1/models"),
    ("post", "/openai/v1/chat/completions"),
    ("post", "/openai/v1/responses"),
    ("post", "/openai/v1/embeddings"),
)
EXCHANGES = GATEWAY_OPERATIONS[1:3]


def _error_schema(response):
    return response["content"]["application/json"]["schema"]["properties"]["error"]


@pytest.mark.parametrize(("method", "path"), GATEWAY_OPERATIONS)
def test_every_gateway_429_is_documented_with_the_gateway_envelope_and_retry_after(method, path):
    """The pass that adds a 429 everywhere adds the bridge's envelope, whose `error` is a string."""
    response = _spec()["paths"][path][method]["responses"]["429"]
    assert _error_schema(response)["type"] == "object"
    assert set(_error_schema(response)["properties"]) == {"message", "type", "param", "code"}
    # On the two exchange routes an agent may answer 429 itself, without the header.
    assert response["headers"]["Retry-After"]["required"] is ((method, path) not in EXCHANGES)
    assert "rate_limit_exceeded" in response["description"]


@pytest.mark.parametrize(("method", "path"), [*EXCHANGES, GATEWAY_OPERATIONS[0]])
def test_the_gateway_500_is_documented_with_the_gateway_envelope(method, path):
    response = _spec()["paths"][path][method]["responses"]["500"]
    assert _error_schema(response)["type"] == "object"
    assert "bridge_error" in response["description"]


@pytest.mark.parametrize(("method", "path"), EXCHANGES)
def test_the_exchange_document_names_both_413s_and_the_retry_after_of_the_503(method, path):
    responses = _spec()["paths"][path][method]["responses"]
    assert "request_too_large" in responses["413"]["description"]
    assert "context_length_exceeded" in responses["413"]["description"]
    assert "Retry-After is set" in responses["503"]["description"]
    for status in ("429", "503"):
        # The agent's own refusal has this status and no Retry-After (see the second-review tests).
        assert responses[status]["headers"]["Retry-After"]["required"] is False
        assert "agent_declined" in responses[status]["description"]
    assert sorted(responses) == ["200", "400", "401", "413", "429", "500", "503", "504"]


def test_a_documented_gateway_error_is_never_the_bridge_envelope():
    """Every error these four routes document has `error` as an object, whatever pass added it."""
    spec = _spec()
    documented = [
        (method, path, status, response)
        for method, path in GATEWAY_OPERATIONS
        for status, response in spec["paths"][path][method]["responses"].items()
        if not status.startswith("2")
    ]
    strings = [
        (method, path, status)
        for method, path, status, response in documented
        if _error_schema(response).get("type") != "object"
    ]
    # Embeddings never reaches the gateway's own 500: what is left there is the
    # bridge-wide entry for an exception no handler caught.
    assert strings == [("post", "/openai/v1/embeddings", "500")]
    assert len(documented) > len(GATEWAY_OPERATIONS) * 3


def test_the_429_the_gateway_sends_is_the_429_it_documents(tmp_path):
    async def scenario(client, ctx):
        ctx.deny = web.json_response({"ok": False, "error": "locked out"}, status=429, headers={"Retry-After": "42"})
        answers = []
        for method, path in GATEWAY_OPERATIONS:
            resp = await client.request(method.upper(), path, json={} if method == "post" else None)
            answers.append((resp.status, resp.headers.get("Retry-After"), await resp.json()))
        return answers

    for status, retry_after, body in _run(tmp_path, scenario):
        assert (status, retry_after) == (429, "42")
        assert body["error"]["code"] == "rate_limit_exceeded"
        assert body["error"]["type"] == "rate_limit_error"
        assert isinstance(body["error"]["message"], str)


def test_the_builder_still_lists_every_tag_and_does_not_share_them_between_documents():
    first, second = _spec(), _spec()
    assert [tag["name"] for tag in first["tags"]][:3] == ["Bridge", "System", "Exec"]
    assert len(first["tags"]) == 12
    first["tags"][0]["name"] = "changed"
    first["paths"]["/health"]["get"]["summary"] = "changed"
    assert second["tags"][0]["name"] == "Bridge"
    assert _spec()["paths"]["/health"]["get"]["summary"] == "Health check"
