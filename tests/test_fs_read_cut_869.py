"""`fs.read` says when the file is longer than what it returned (#869)."""

from __future__ import annotations

import os
import threading
import types

import pytest

from arena.mcp import fs_read, standalone_tools
from arena.mcp.tool_fs import handle_fs_tool
from arena.mcp.tool_registry import MCP_TOOLS

LIMIT = fs_read.DEFAULT_MAX_BYTES


def _bridge(args):
    return handle_fs_tool("fs.read", args, ctx=types.SimpleNamespace(under_root=lambda a, b: True))


def _standalone(args):
    return standalone_tools.call_tool("fs.read", args)


@pytest.fixture(params=[_bridge, _standalone], ids=["bridge", "standalone"])
def read(request, tmp_path, monkeypatch):
    """`fs.read` of either dispatcher, with the standalone jail opened on the test directory."""
    monkeypatch.setattr(standalone_tools, "_jail", lambda path: os.path.realpath(path))
    return request.param


def _texts(answer):
    assert not answer.get("isError"), answer
    assert all(item["type"] == "text" for item in answer["content"])
    return [item["text"] for item in answer["content"]]


def test_a_file_within_the_limit_is_its_text_and_nothing_else(read, tmp_path):
    target = tmp_path / "small.txt"
    target.write_bytes("строка\nline\n".encode())
    assert _texts(read({"path": str(target)})) == ["строка\nline\n"]


def test_a_file_of_exactly_the_limit_is_whole(read, tmp_path):
    target = tmp_path / "exact.txt"
    target.write_bytes(b"a" * LIMIT)
    assert _texts(read({"path": str(target)})) == ["a" * LIMIT]


def test_the_file_of_the_report_is_said_to_be_cut_and_by_how_much(read, tmp_path):
    """216 436 bytes came back as 200 000 with no word about the rest."""
    body = ('{"text": "' + "x" * 216_424 + '"}').encode()
    assert len(body) == 216_436
    target = tmp_path / "request.json"
    target.write_bytes(body)

    text, notice = _texts(read({"path": str(target)}))
    assert text == body[:LIMIT].decode()
    for number in ("200000", "216436", "16436"):
        assert number in notice, notice
    assert "max_bytes=216436" in notice

    assert _texts(read({"path": str(target), "max_bytes": 216_436})) == [body.decode()]


def test_a_character_the_limit_cut_in_two_is_left_out_and_counted_as_missing(read, tmp_path):
    body = ("я" * 50).encode()  # two bytes each
    target = tmp_path / "cyrillic.txt"
    target.write_bytes(body)

    text, notice = _texts(read({"path": str(target), "max_bytes": 31}))
    assert text == "я" * 15, "no U+FFFD for half a character"
    assert "first 30 of 100 bytes" in notice and "70 bytes are missing" in notice
    assert text.encode() + body[30:] == body, "what is shown and what is said to be missing make the file"


def test_bytes_that_are_no_text_are_still_shown_as_replaced(read, tmp_path):
    body = b"caf\xe9 au lait, na\xffve"
    target = tmp_path / "latin1.txt"
    target.write_bytes(body)
    assert _texts(read({"path": str(target)})) == ["caf\ufffd au lait, na\ufffdve"]
    # 0xFF begins no character: it is replaced where it stands, at the cut too.
    upto = body.index(b"\xff") + 1
    text, notice = _texts(read({"path": str(target), "max_bytes": upto}))
    assert text == "caf\ufffd au lait, na\ufffd" and f"first {upto} of {len(body)} bytes" in notice
    # 0xE9 could begin one that the cut divided: it is left to the next read.
    text, notice = _texts(read({"path": str(target), "max_bytes": 4}))
    assert text == "caf" and f"first 3 of {len(body)} bytes" in notice


def test_a_null_limit_is_the_default_one(read, tmp_path):
    target = tmp_path / "long.txt"
    target.write_bytes(b"b" * (LIMIT + 5))
    text, notice = _texts(read({"path": str(target), "max_bytes": None}))
    assert len(text) == LIMIT and "5 bytes are missing" in notice


def test_a_limit_of_nothing_says_that_everything_is_missing(read, tmp_path):
    target = tmp_path / "some.txt"
    target.write_bytes(b"abc")
    text, notice = _texts(read({"path": str(target), "max_bytes": 0}))
    assert text == "" and "first 0 of 3 bytes" in notice
    assert _texts(read({"path": str(tmp_path / "some.txt"), "max_bytes": 3})) == ["abc"]


@pytest.mark.parametrize("wanted", [-1, -200_000])
def test_a_negative_limit_is_refused_and_does_not_read_the_whole_file(read, tmp_path, wanted):
    """Python reads to the end of the file for `read(-1)`: a limit of none, with nothing to say so."""
    target = tmp_path / "long.txt"
    target.write_bytes(b"c" * (LIMIT + 5))
    answer = read({"path": str(target), "max_bytes": wanted})
    assert answer["isError"] is True
    assert answer["content"] == [{"type": "text", "text": f"ERROR: max_bytes must be 0 or more, got {wanted}"}]


def test_the_schema_of_fs_read_does_not_offer_a_negative_limit():
    (tool,) = [tool for tool in MCP_TOOLS if tool["name"] == "fs.read"]
    assert tool["inputSchema"]["properties"]["max_bytes"] == {"type": "integer", "minimum": 0, "default": 200000}


def test_an_empty_file_is_empty_text(read, tmp_path):
    target = tmp_path / "empty.txt"
    target.write_bytes(b"")
    assert _texts(read({"path": str(target)})) == [""]


def test_a_file_that_reports_no_size_is_still_said_to_be_longer(tmp_path, monkeypatch):
    """`/proc` files and pipes report a size of 0: the notice cannot count, and says so."""
    target = tmp_path / "sizeless.txt"
    target.write_bytes(b"0123456789")
    real = os.fstat
    monkeypatch.setattr(fs_read.os, "fstat", lambda fd: types.SimpleNamespace(st_size=0, st_mode=real(fd).st_mode))

    text, notice = _texts(fs_read.read_answer(str(target), 4))
    assert text == "0123"
    assert "first 4 bytes" in notice and "longer" in notice and "max_bytes=" not in notice
    text, notice = _texts(fs_read.read_answer(str(target), 0))
    assert text == "" and "first 0 bytes" in notice, "a size of 0 is not taken for an empty file"
    assert _texts(fs_read.read_answer(str(target), 10)) == ["0123456789"]
    assert _texts(fs_read.read_answer(str(target), 50)) == ["0123456789"]


def _fed_pipe(path, sent, keep_open):
    """A named pipe with a writer that sends `sent` and then closes, or stays open until told."""
    os.mkfifo(path)
    release = threading.Event()

    def feed():
        with open(path, "wb") as out:
            out.write(sent)
            out.flush()
            if keep_open:
                release.wait(30)

    feeder = threading.Thread(target=feed, daemon=True)
    feeder.start()
    return feeder, release


def _answer_within(seconds, read, args):
    """The answer of `read(args)`, or None when it did not come in time."""
    answers = []
    reader = threading.Thread(target=lambda: answers.append(read(args)), daemon=True)
    reader.start()
    reader.join(seconds)
    return (answers[0] if answers else None), reader


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="a pipe with a path is POSIX")
def test_a_pipe_that_gave_exactly_the_limit_is_answered_while_its_writer_stays_open(read, tmp_path):
    """Looking one byte past the limit waits for the writer; before #869 nothing looked."""
    pipe = tmp_path / "feed"
    feeder, release = _fed_pipe(pipe, b"abcd", keep_open=True)

    answer, reader = _answer_within(10, read, {"path": str(pipe), "max_bytes": 4})
    release.set()
    feeder.join(10)
    reader.join(10)

    assert answer is not None, "fs.read waited for a writer that had sent all that was asked for"
    text, notice = _texts(answer)
    assert text == "abcd"
    assert "first 4 bytes of a pipe or a device" in notice and "not looked" in notice
    assert "longer" not in notice and "max_bytes=" not in notice, "nothing is claimed that was not seen"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="a pipe with a path is POSIX")
def test_a_pipe_that_ended_before_the_limit_is_whole(read, tmp_path):
    pipe = tmp_path / "feed"
    feeder, _release = _fed_pipe(pipe, b"abcd", keep_open=False)
    answer, _reader = _answer_within(10, read, {"path": str(pipe), "max_bytes": 10})
    feeder.join(10)
    assert _texts(answer) == ["abcd"]
