"""The marks that tests put on the real processes they start (#771)."""
from __future__ import annotations

import json
import os
import subprocess  # nosec B404 -- a real process is the thing under test
import sys
import time

import psutil
import pytest

from arena.process_identity import start_marker
from tests._process_marks import sleeping_pair_source, still_the_marked_process


def _read_marks(marker, proc):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            return json.loads(marker.read_text())
        except (OSError, ValueError):
            assert proc.poll() is None, "the script ended before it wrote its marks"
            time.sleep(.02)
    raise AssertionError("the script did not write its marks")


def _end(pid):
    try:
        process = psutil.Process(pid)
        process.kill()
        process.wait(timeout=10)
    except psutil.NoSuchProcess:
        pass


@pytest.fixture(name="pair")
def _pair(tmp_path):
    marker = tmp_path / "marks.json"
    script = tmp_path / "pair.py"
    script.write_text(sleeping_pair_source(marker))
    # nosemgrep: dangerous-subprocess-use-audit -- the interpreter running the tests and a script written above
    proc = subprocess.Popen([sys.executable, str(script)], stdin=subprocess.DEVNULL)  # nosec B603 -- fixed argv
    marks = []
    try:
        marks = _read_marks(marker, proc)
        yield proc, marks
    finally:
        for pid, mark in marks:
            if still_the_marked_process(pid, mark):
                _end(pid)
        proc.kill()
        proc.wait(timeout=10)


def test_the_script_marks_itself_and_its_child(pair):
    proc, marks = pair
    assert len(marks) == 2
    assert marks[0][0] == proc.pid
    assert marks[1][0] != proc.pid
    for pid, mark in marks:
        assert isinstance(mark, str)
        assert still_the_marked_process(pid, mark)


def test_a_process_that_ended_is_not_the_marked_one(pair):
    proc, marks = pair
    pid, mark = marks[0]
    proc.kill()
    proc.wait(timeout=10)
    assert not still_the_marked_process(pid, mark)


def test_a_number_without_a_mark_is_not_taken_for_the_process():
    assert not still_the_marked_process(os.getpid(), None)


def test_the_mark_of_another_start_is_not_this_process():
    mine = start_marker(os.getpid())
    assert isinstance(mine, str)
    assert still_the_marked_process(os.getpid(), mine)
    kind, _, value = mine.rpartition(":")
    another = f"{kind}:{float(value) + 1000}" if kind == "created" else f"{kind}:{int(value) + 1000}"
    assert not still_the_marked_process(os.getpid(), another)
