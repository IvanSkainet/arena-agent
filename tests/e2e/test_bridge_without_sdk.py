"""Live: a bridge whose interpreter has no MCP SDK, or another one, starts, serves REST and refuses MCP (#790)."""
# The MCP SDK is an extra. An install that updated itself from a release without it, or that was made with
# ARENA_LITE=1, runs exactly this way, and it must stay reachable so that it can be repaired remotely.
from __future__ import annotations

import pytest

RPC = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


def test_the_bridge_starts_and_health_answers(bridge_without_sdk):
    """Reaching this line means the process came up; `/health` confirms it serves."""
    status, body, _, _ = bridge_without_sdk.get("/health")
    assert status == 200
    assert body["ok"] is True


def test_rest_still_works_with_the_token(bridge_without_sdk):
    """The surface an operator would use to repair the install is there."""
    status, body, _, _ = bridge_without_sdk.get("/v1/version")
    assert status == 200
    assert body["version"]


def test_mcp_post_is_refused_with_503_and_says_what_to_install(bridge_without_sdk):
    """The refusal names the pin and the command, not a traceback."""
    status, body, _, _ = bridge_without_sdk.post_json("/mcp", RPC)
    assert status == 503
    assert body["error"]["code"] == -32000
    assert "MCP over HTTP is off" in body["error"]["message"]
    # The interpreter of the bridge running `scripts/mcp_sdk_conflict.py --install ...`; in Termux, the installer.
    assert body["error"]["data"]["install"]
    assert body["error"]["message"].endswith(body["error"]["data"]["install"])


@pytest.mark.parametrize(("method", "path"), [("GET", "/sse"), ("POST", "/messages?session_id=0"), ("DELETE", "/mcp")])
def test_every_other_mcp_endpoint_is_refused_the_same_way(bridge_without_sdk, method, path):
    """`GET /sse` does not open a stream that can never answer; the other two say the same thing."""
    status, body, _, _ = bridge_without_sdk.request(method, path, body=RPC if method == "POST" else None)
    assert status == 503
    assert body["error"]["data"]["needs"].startswith("mcp==")


def test_mcp_without_the_token_is_still_401(bridge_without_sdk):
    """Auth comes first: an anonymous caller does not learn which packages are installed."""
    client = type(bridge_without_sdk)(bridge_without_sdk.port, None)
    status, _, _, _ = client.post_json("/mcp", RPC)
    assert status == 401


def test_the_refused_bridge_keeps_answering(bridge_without_sdk):
    """After the refusals the process is alive and healthy."""
    bridge_without_sdk.post_json("/mcp", RPC)
    status, _, _, _ = bridge_without_sdk.get("/health")
    assert status == 200


def test_a_bridge_with_an_older_sdk_starts_and_serves_rest(bridge_with_older_sdk):
    """Before the gate this process exited at import: `cannot import name 'ServerRequestContext'`."""
    health, _, _, _ = bridge_with_older_sdk.get("/health")
    version, body, _, _ = bridge_with_older_sdk.get("/v1/version")
    assert (health, version) == (200, 200)
    assert body["version"]


def test_an_older_sdk_is_named_with_its_version_in_the_refusal(bridge_with_older_sdk):
    """The operator is told which SDK is there, not that none is."""
    status, body, _, _ = bridge_with_older_sdk.post_json("/mcp", RPC)
    assert status == 503
    assert "the installed MCP SDK 1.28.1 cannot be used" in body["error"]["message"]
    assert body["error"]["data"]["found"] == "1.28.1"
    assert body["error"]["data"]["reason"].startswith("ImportError")
