"""`fs.write` writes the bytes it was given and refuses a call it cannot carry out (#679, #680)."""
# #679: the file was opened in text mode, so on Windows every LF became CRLF and
# the answer counted characters and called them bytes. #680: a misspelt payload
# argument (`data` for `content`, `content_base64` for `base64`) was read as an
# empty payload, the file was truncated and the answer was `wrote 0 bytes`.
#
# Every case runs through the real handlers: the MCP one for both tools, the
# standalone one for `fs.write`, the only one of the two it has.
from __future__ import annotations

import base64
import hashlib
import pathlib
import types
from typing import Any, Callable, NamedTuple

import pytest

from arena.mcp import fs_write, standalone_tools
from arena.mcp.tool_fs import handle_fs_tool
from arena.mcp.tool_registry import MCP_TOOLS

Call = Callable[[str, dict[str, Any]], dict[str, Any]]


def _text(answer: dict[str, Any]) -> str:
    return answer["content"][0]["text"]


def _mcp(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    answer = handle_fs_tool(tool, args, ctx=types.SimpleNamespace(under_root=lambda path, root: True))
    assert answer is not None
    return answer


@pytest.fixture(name="call", params=["mcp", "standalone"])
def _call(request, monkeypatch) -> Call:
    """`fs.write` through either dispatcher; the standalone jail is not what is tested here."""
    if request.param == "mcp":
        return _mcp
    monkeypatch.setattr(standalone_tools, "_jail", str)
    return standalone_tools.call_tool


@pytest.mark.parametrize("content", ["one\ntwo\n", "one\r\ntwo\r\n", "one\rtwo", "\n\n\r\n", "привет\nмир\n"])
def test_the_file_holds_the_utf8_of_the_content_and_nothing_else(call, tmp_path, content):
    target = tmp_path / "copy.txt"
    answer = call("fs.write", {"path": str(target), "content": content})
    assert not answer.get("isError"), _text(answer)
    assert target.read_bytes() == content.encode("utf-8")


def test_the_file_is_opened_for_bytes_so_no_platform_translates_newlines(monkeypatch, tmp_path):
    """On Linux text mode changes nothing, so the mode itself is what this host can check."""
    modes = []

    def recording_open(path, mode):
        modes.append(mode)
        return pathlib.Path(path).open(mode)

    monkeypatch.setattr(fs_write, "open", recording_open, raising=False)
    fs_write.store(tmp_path / "copy.txt", b"one\ntwo\n")
    assert modes == ["wb"]
    assert (tmp_path / "copy.txt").read_bytes() == b"one\ntwo\n"


def test_the_answer_gives_the_size_on_disk_and_the_sha256(call, tmp_path):
    target = tmp_path / "copy.txt"
    content = "привет\n"
    data = content.encode("utf-8")
    assert (len(content), len(data)) == (7, 13)
    text = _text(call("fs.write", {"path": str(target), "content": content}))
    assert text.startswith("wrote 13 bytes to "), text
    assert text.endswith(f"copy.txt (sha256 {hashlib.sha256(data).hexdigest()})"), text


def test_an_empty_content_that_was_asked_for_is_written(call, tmp_path):
    target = tmp_path / "copy.txt"
    target.write_bytes(b"old")
    text = _text(call("fs.write", {"path": str(target), "content": ""}))
    assert text.startswith("wrote 0 bytes to "), text
    assert target.read_bytes() == b""


def test_the_directories_on_the_way_are_created(call, tmp_path):
    target = tmp_path / "a" / "b" / "copy.txt"
    answer = call("fs.write", {"path": str(target), "content": "x"})
    assert not answer.get("isError"), _text(answer)
    assert target.read_bytes() == b"x"


class Wrong(NamedTuple):
    """A call the tool cannot carry out, and the words its refusal must contain."""

    args: dict[str, Any]
    says: str


WRONG_TEXT = [
    Wrong({"data": "x"}, "unknown argument 'data'"),
    Wrong({"content": "x", "encoding": "utf-8"}, "unknown argument 'encoding'"),
    Wrong({"base64": "eA=="}, "unknown argument 'base64'"),
    Wrong({}, "missing 'content' argument"),
    Wrong({"content": None}, "argument 'content' must be a string"),
    Wrong({"content": 5}, "argument 'content' must be a string"),
    Wrong({"content": ["x"]}, "argument 'content' must be a string"),
    Wrong({"content": "\ud800"}, "'content' is not valid Unicode"),
]
WRONG_BASE64 = [
    Wrong({"content_base64": "eA=="}, "unknown argument 'content_base64'"),
    Wrong({"content": "x"}, "unknown argument 'content'"),
    Wrong({}, "missing 'base64' argument"),
    Wrong({"base64": None}, "argument 'base64' must be a string"),
    Wrong({"base64": "a"}, "invalid base64"),
    # Not base64 at all: the lenient decoder made no bytes of it and the file was emptied.
    Wrong({"base64": "!!!!"}, "invalid base64"),
    # Outside ASCII: b64decode answers with a plain ValueError, which used to escape the handler.
    Wrong({"base64": "\u00e9"}, "invalid base64"),
    # URL-safe base64: "-" and "_" were dropped and the bytes after them shifted.
    Wrong({"base64": "AAEC-_QF"}, "invalid base64"),
]


def _says(wrong: Wrong) -> str:
    # The words of the decoder differ between Python versions, so the four
    # base64 cases share one expectation and are told apart by their payload.
    return f"{wrong.says} {wrong.args['base64']!a}" if wrong.says == "invalid base64" else wrong.says


def _refused(answer: dict[str, Any], wrong: Wrong) -> None:
    text = _text(answer)
    assert answer.get("isError") is True, text
    assert text.startswith("ERROR: "), text
    assert wrong.says in text, text
    assert "nothing was written" in text, text


@pytest.mark.parametrize("wrong", WRONG_TEXT, ids=_says)
def test_a_wrong_call_to_fs_write_is_refused_and_the_file_keeps_its_content(call, tmp_path, wrong):
    target = tmp_path / "kept.txt"
    target.write_bytes(b"keep me")
    _refused(call("fs.write", {"path": str(target), **wrong.args}), wrong)
    assert target.read_bytes() == b"keep me"


@pytest.mark.parametrize("wrong", WRONG_TEXT, ids=_says)
def test_a_wrong_call_to_fs_write_creates_neither_file_nor_directory(call, tmp_path, wrong):
    target = tmp_path / "new" / "kept.txt"
    _refused(call("fs.write", {"path": str(target), **wrong.args}), wrong)
    assert not (tmp_path / "new").exists()


@pytest.mark.parametrize("wrong", WRONG_BASE64, ids=_says)
def test_a_wrong_call_to_fs_write_base64_is_refused_and_the_file_keeps_its_content(tmp_path, wrong):
    target = tmp_path / "kept.bin"
    target.write_bytes(b"keep me")
    _refused(_mcp("fs.write_base64", {"path": str(target), **wrong.args}), wrong)
    assert target.read_bytes() == b"keep me"
    _refused(_mcp("fs.write_base64", {"path": str(tmp_path / "new" / "kept.bin"), **wrong.args}), wrong)
    assert not (tmp_path / "new").exists()


def test_the_standalone_refusal_comes_through_its_error_boundary(monkeypatch, tmp_path):
    monkeypatch.setattr(standalone_tools, "_jail", str)
    answer = standalone_tools.call_tool("fs.write", {"path": str(tmp_path / "x"), "data": "x"})
    assert answer["isError"] is True
    takes = "fs.write takes 'path' and 'content'; nothing was written"
    assert _text(answer) == f"ERROR: WriteRefused: unknown argument 'data': {takes}"


def test_the_refusal_says_what_the_tool_does_take(tmp_path):
    text = _text(_mcp("fs.write", {"path": str(tmp_path / "x"), "data": "x"}))
    assert text == "ERROR: unknown argument 'data': fs.write takes 'path' and 'content'; nothing was written"
    text = _text(_mcp("fs.write_base64", {"path": str(tmp_path / "x"), "content_base64": "eA=="}))
    takes = "fs.write_base64 takes 'path' and 'base64'; nothing was written"
    assert text == f"ERROR: unknown argument 'content_base64': {takes}"


@pytest.mark.parametrize("encoded", [
    base64.b64encode(bytes(range(256))).decode(), "AAEC\nAwQF\n", "AAEC\r\nAwQF\r\n", "  AAEC\tAwQF ", ""])
def test_fs_write_base64_writes_the_decoded_bytes_and_reports_them(tmp_path, encoded):
    target = tmp_path / "copy.bin"
    data = base64.b64decode(encoded)
    text = _text(_mcp("fs.write_base64", {"path": str(target), "base64": encoded}))
    assert target.read_bytes() == data
    assert text.startswith(f"wrote {len(data)} bytes to "), text
    assert text.endswith(f"(sha256 {hashlib.sha256(data).hexdigest()})"), text


@pytest.mark.parametrize("tool", ["fs.write", "fs.write_base64"])
def test_the_arguments_checked_are_the_ones_the_schema_publishes(tool):
    """The check has its own list of names; this is what keeps it equal to the schema."""
    schema = next(t for t in MCP_TOOLS if t["name"] == tool)["inputSchema"]
    payload = fs_write._PAYLOAD[tool]
    assert set(schema["properties"]) == {"path", payload}
    assert sorted(schema["required"]) == sorted(["path", payload])
    assert schema["additionalProperties"] is False
    assert schema["properties"][payload] == {"type": "string"}
