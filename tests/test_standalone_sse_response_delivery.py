"""Standalone legacy SSE must deliver JSON-RPC replies over the open stream."""
from __future__ import annotations

import json
import threading
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import Request, urlopen

from arena.mcp import standalone_http


def _read_event(stream) -> tuple[str | None, str] | None:
    event: str | None = None
    data: list[str] = []
    while True:
        line = stream.readline()
        if not line:
            return None
        text = line.decode("utf-8").rstrip("\r\n")
        if not text:
            if event is not None or data:
                return event, "\n".join(data)
            continue
        if text.startswith(":"):
            continue
        if text.startswith("event:"):
            event = text.partition(":")[2].strip()
        elif text.startswith("data:"):
            data.append(text.partition(":")[2].lstrip())


def test_standalone_sse_delivers_tool_results_and_closes_session(monkeypatch) -> None:
    def handle_rpc(message: dict) -> dict | None:
        if message.get("method") == "notifications/initialized":
            return None
        return {
            "jsonrpc": "2.0",
            "id": message.get("id"),
            "result": {"method": message.get("method"), "message": "ответ через SSE"},
        }

    monkeypatch.setattr(standalone_http, "handle_rpc", handle_rpc)
    server = ThreadingHTTPServer(("127.0.0.1", 0), standalone_http.H)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    stream = None
    try:
        # Closed by the `finally` below, after the assertions have read it.
        stream = urlopen(f"{base_url}/sse", timeout=5)  # pylint: disable=consider-using-with
        assert stream.status == 200
        endpoint_event = _read_event(stream)
        assert endpoint_event is not None
        assert endpoint_event[0] == "endpoint"
        endpoint = endpoint_event[1]
        session_id = parse_qs(urlsplit(endpoint).query)["session_id"][0]
        post_url = urljoin(base_url, endpoint)

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "exec.echo", "arguments": {}}},
        ]
        for message in requests:
            req = Request(
                post_url,
                data=json.dumps(message).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=5) as posted:
                assert posted.status == 202
                assert posted.read() == b""
            event = _read_event(stream)
            assert event is not None
            assert event[0] == "message"
            response = json.loads(event[1])
            assert response["id"] == message["id"]
            assert response["result"]["method"] == message["method"]
            assert response["result"]["message"] == "ответ через SSE"

        notification = Request(
            post_url,
            data=json.dumps({
                "jsonrpc": "2.0", "method": "notifications/initialized",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(notification, timeout=5) as posted:
            assert posted.status == 202
            assert posted.read() == b""

        next_request = Request(
            post_url,
            data=json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/list"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(next_request, timeout=5) as posted:
            assert posted.status == 202
            assert posted.read() == b""
        next_event = _read_event(stream)
        assert next_event is not None
        assert json.loads(next_event[1])["id"] == 4

        delete = Request(
            f"{base_url}/mcp",
            headers={"Mcp-Session-Id": session_id},
            method="DELETE",
        )
        with urlopen(delete, timeout=5) as response:
            assert response.status == 204
        assert stream.read() == b""
        assert session_id not in standalone_http.SESSIONS
    finally:
        if stream is not None:
            stream.close()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)
